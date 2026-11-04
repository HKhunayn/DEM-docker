"""DATA-PLATFORM: vector sets (borders, OSM basemap, imported files) -
providers, download/import jobs, list, delete, hand-off to the engine.
See docs/vector-contract.md.

Mounted at "" and "/fetch" (the fetch page uses relative urls).
"""
from __future__ import annotations

import json
import os
import re
import uuid
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from starlette.requests import ClientDisconnect

from . import catalog, cleanup, config, handoff, jobs, vectors

router = APIRouter()

NAME_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$"
_FILENAME_SAFE = re.compile(r"[^A-Za-z0-9._-]+")
MAX_FIELD_BYTES = 64 * 1024


# ---- inputs -------------------------------------------------------------------

class VectorJobInput(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    provider: str
    bbox: tuple[float, float, float, float]
    minzoom: int | None = Field(default=None, ge=0, le=15)
    maxzoom: int | None = Field(default=None, ge=0, le=15)
    levels: list[int] | None = None

    @field_validator("provider")
    @classmethod
    def _provider(cls, value: str) -> str:
        if value not in ("borders", "protomaps"):
            raise ValueError("provider must be 'borders' or 'protomaps' (files: POST /api/vectors/import)")
        return value

    @field_validator("bbox")
    @classmethod
    def _bbox(cls, value):
        w, s, e, n = value
        if not all(v == v and abs(v) != float("inf") for v in value):
            raise ValueError("bbox values must be finite numbers")
        if not (-180.0 <= w < e <= 180.0 and -90.0 <= s < n <= 90.0):
            raise ValueError("bbox must satisfy -180<=west<east<=180 and -90<=south<north<=90")
        return value

    @field_validator("levels")
    @classmethod
    def _levels(cls, value):
        if value is None:
            return value
        if not value or any(v not in (0, 1, 2) for v in value):
            raise ValueError("levels must be a non-empty subset of [0, 1, 2]")
        return sorted(set(value))

    @model_validator(mode="after")
    def _check(self) -> "VectorJobInput":
        info = vectors.PROVIDERS[self.provider]
        if self.minzoom is None:
            self.minzoom = 0
        if self.maxzoom is None:
            self.maxzoom = int(info["defaultMaxzoom"])
        if self.minzoom > self.maxzoom:
            raise ValueError("minzoom must be <= maxzoom")
        if self.maxzoom > int(info["maxzoom"]):
            raise ValueError(f"{self.provider} goes up to z{info['maxzoom']}")
        if self.provider == "protomaps":
            w, s, e, n = self.bbox
            m = vectors.MERCATOR_MAX_LAT
            s, n = max(-m, s), min(m, n)
            if s >= n:
                raise ValueError("bbox is outside the Web-Mercator latitude range (±85.05°)")
            self.bbox = (w, s, e, n)
            tiles = vectors.count_tiles(list(self.bbox), self.minzoom, self.maxzoom)
            if tiles > vectors.MAX_BASEMAP_TILES:
                raise ValueError(f"{tiles:,} tiles z{self.minzoom}-{self.maxzoom} requested; the limit is "
                                 f"{vectors.MAX_BASEMAP_TILES:,} per basemap extract - select a smaller area "
                                 f"or a lower max zoom")
        if self.provider == "borders" and self.levels is None:
            self.levels = [0, 1, 2]
        if self.provider != "borders":
            self.levels = None
        return self


class ImportPathInput(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    path: str = Field(min_length=1, max_length=4096)
    maxzoom: int | None = Field(default=None, ge=0, le=15)


def _errors(exc: ValidationError) -> str:
    return "; ".join(f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg')}" for e in exc.errors())


def _start(**kwargs: Any) -> dict[str, Any]:
    try:
        return jobs.start_vector_job(**kwargs)
    except (jobs.JobRunningError, vectors.NameConflict, catalog.NameConflictError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# ---- providers ------------------------------------------------------------------

@router.get("/api/vectors/providers")
def vector_providers() -> dict[str, Any]:
    out = []
    for pid, info in vectors.PROVIDERS.items():
        available, reason = vectors.provider_status(pid)
        entry: dict[str, Any] = {"id": pid, "kind": info["kind"], "label": info["label"], "license": info["license"],
                                 "attribution": info["attribution"], "defaultMaxzoom": info["defaultMaxzoom"],
                                 "maxzoom": info["maxzoom"], "available": available, "reason": reason}
        if pid == "borders":
            entry["levels"] = list(info["levels"])
        elif pid == "protomaps":
            key = vectors.protomaps_build() if available else None
            entry["build"] = key[:8] if key else None
            entry["maxTiles"] = vectors.MAX_BASEMAP_TILES
            if available and not key:
                entry["reason"] = f"Protomaps build list unreachable ({vectors._PM_CACHE.get('error') or 'no answer'})"
        else:
            formats = vectors.import_formats() if available else []
            entry["formats"] = formats
            entry["extensions"] = sorted({e for f in formats for e in f["extensions"]})
            entry["maxBytes"] = config.ingest_max_bytes()
        out.append(entry)
    return {"providers": out}


# ---- download jobs ----------------------------------------------------------------

@router.post("/api/vectors/jobs", status_code=202)
def start_vector_download(body: VectorJobInput) -> dict[str, Any]:
    return _start(name=body.name, provider=body.provider, bbox=list(body.bbox), minzoom=body.minzoom,
                  maxzoom=body.maxzoom, levels=body.levels)


# ---- import ---------------------------------------------------------------------

def _check_extension(filename: str) -> str:
    ext = vectors.file_extension(filename)
    allowed = vectors.import_extensions()
    if not allowed:
        raise HTTPException(status_code=400, detail="import is not available: GDAL (ogr2ogr) is not installed")
    if ext not in allowed:
        raise HTTPException(status_code=400, detail=f"unsupported file type {ext or '(none)'!r}; accepted: "
                                                    f"{', '.join(sorted(allowed))}")
    return ext


def _upload_target(filename: str) -> Path:
    root = config.ingest_root()
    root.mkdir(parents=True, exist_ok=True)
    safe = _FILENAME_SAFE.sub("_", os.path.basename(filename))[-80:] or "upload"
    return root / f".vector-upload-{uuid.uuid4().hex[:12]}-{safe}"


def _precheck(name: str | None) -> None:
    if name is not None and not vectors.valid_name(name):
        raise HTTPException(status_code=422, detail="name must match " + NAME_PATTERN)
    current = jobs.current_job(tail=0)
    if current and current.get("state") in jobs.ACTIVE_STATES:
        raise HTTPException(status_code=409, detail=f"a job is already running ({current.get('name')}, "
                                                    f"step {current.get('step')}) - wait or cancel it first")
    ok, reason = vectors.provider_status("import")
    if not ok:
        raise HTTPException(status_code=400, detail=f"import is not available: {reason}")


def _parse_maxzoom(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        z = int(str(value))
    except ValueError:
        raise HTTPException(status_code=422, detail="maxzoom must be a whole number 0..15") from None
    if not 0 <= z <= 15:
        raise HTTPException(status_code=422, detail="maxzoom must be 0..15")
    return z


async def _stream_raw(request: Request, target: Path, limit: int) -> int:
    size = 0
    with open(target, "wb") as fh:
        async for chunk in request.stream():
            size += len(chunk)
            if size > limit:
                raise HTTPException(status_code=413, detail=f"file too large (limit {limit:,} bytes, GIS_INGEST_MAX_BYTES)")
            fh.write(chunk)
    return size


async def _stream_multipart(request: Request, limit: int) -> tuple[Path, str, int, dict]:
    """Stream a multipart upload: the file part straight to data/incoming,
    small fields (name, maxzoom) into memory."""
    try:
        from python_multipart.multipart import MultipartParser, parse_options_header
    except ImportError:  # pragma: no cover - depends on the image
        try:
            from multipart.multipart import MultipartParser, parse_options_header  # type: ignore
        except ImportError:
            raise HTTPException(status_code=415, detail="multipart uploads need python-multipart (rebuild the image); "
                                                        "send the file as the raw request body with "
                                                        "?name=<set>&filename=<file> instead") from None
    _ctype, params = parse_options_header(request.headers.get("content-type", ""))
    boundary = params.get(b"boundary")
    if not boundary:
        raise HTTPException(status_code=400, detail="multipart body without boundary")
    st: dict[str, Any] = {"headers": {}, "hname": b"", "hval": b"", "field": None, "buf": bytearray(),
                          "fh": None, "target": None, "filename": None, "size": 0, "fields": {}}

    def on_part_begin() -> None:
        st.update(headers={}, hname=b"", hval=b"", field=None, buf=bytearray())

    def on_header_field(data: bytes, start: int, end: int) -> None:
        st["hname"] += data[start:end]

    def on_header_value(data: bytes, start: int, end: int) -> None:
        st["hval"] += data[start:end]

    def on_header_end() -> None:
        st["headers"][st["hname"].decode("latin-1").lower()] = st["hval"]
        st["hname"], st["hval"] = b"", b""

    def on_headers_finished() -> None:
        _disp, p = parse_options_header(st["headers"].get("content-disposition", b""))
        st["field"] = (p.get(b"name") or b"").decode("utf-8", "replace")
        filename = p.get(b"filename")
        if filename is not None:
            if st["target"] is not None:
                raise HTTPException(status_code=400, detail="only one file per import")
            fname = os.path.basename(filename.decode("utf-8", "replace").replace("\\", "/"))
            _check_extension(fname)
            st["filename"] = fname
            st["target"] = _upload_target(fname)
            st["fh"] = open(st["target"], "wb")

    def on_part_data(data: bytes, start: int, end: int) -> None:
        if st["fh"] is not None:
            st["size"] += end - start
            if st["size"] > limit:
                raise HTTPException(status_code=413, detail=f"file too large (limit {limit:,} bytes, GIS_INGEST_MAX_BYTES)")
            st["fh"].write(data[start:end])
        else:
            st["buf"] += data[start:end]
            if len(st["buf"]) > MAX_FIELD_BYTES:
                raise HTTPException(status_code=400, detail="form field too large")

    def on_part_end() -> None:
        if st["fh"] is not None:
            st["fh"].close()
            st["fh"] = None
        elif st["field"]:
            st["fields"][st["field"]] = bytes(st["buf"]).decode("utf-8", "replace").strip()

    parser = MultipartParser(boundary, {
        "on_part_begin": on_part_begin, "on_header_field": on_header_field, "on_header_value": on_header_value,
        "on_header_end": on_header_end, "on_headers_finished": on_headers_finished, "on_part_data": on_part_data,
        "on_part_end": on_part_end,
    })
    try:
        async for chunk in request.stream():
            parser.write(chunk)
        parser.finalize()
    except BaseException:
        if st["fh"] is not None:
            st["fh"].close()
        if st["target"] is not None:
            Path(st["target"]).unlink(missing_ok=True)
        raise
    if st["target"] is None:
        raise HTTPException(status_code=400, detail="no file in the upload (form field 'file')")
    return st["target"], st["filename"], st["size"], st["fields"]


@router.post("/api/vectors/import", status_code=202)
async def import_vector(request: Request, name: str | None = None, filename: str | None = None,
                        maxzoom: str | None = None) -> dict[str, Any]:
    """Import a vector file into a set:
    - JSON ``{name, path, maxzoom?}``: a file already in the allow-listed
      incoming dir (same rules as /api/ingest);
    - multipart (``file``, ``name``, ``maxzoom``) or the raw file as the body
      with ``?name=&filename=&maxzoom=``: streamed to data/incoming (max
      GIS_INGEST_MAX_BYTES), converted, then deleted (the set keeps source.gpkg).
    """
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            body = ImportPathInput.model_validate(json.loads(await request.body() or b"null"))
        except ValueError as exc:
            detail = _errors(exc) if isinstance(exc, ValidationError) else "invalid JSON body"
            raise HTTPException(status_code=422, detail=detail) from None
        try:
            src = catalog.resolve_ingest_source(body.path)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc))
        except FileNotFoundError:
            raise HTTPException(status_code=404, detail=f"file not found in the incoming directory: {body.path}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        _check_extension(src.name)
        return _start(name=body.name, provider="import", maxzoom=body.maxzoom, source=str(src),
                      filename=src.name, upload=False)

    _precheck(name)
    limit = config.ingest_max_bytes()
    try:
        declared = int(request.headers.get("content-length") or 0)
    except ValueError:
        declared = 0
    if declared > limit + (MAX_FIELD_BYTES if ctype == "multipart/form-data" else 0):
        raise HTTPException(status_code=413, detail=f"file too large ({declared:,} bytes, limit {limit:,} - "
                                                    f"GIS_INGEST_MAX_BYTES)")
    target: Path | None = None
    try:
        if ctype == "multipart/form-data":
            target, fname, size, fields = await _stream_multipart(request, limit)
            name = name or fields.get("name")
            maxzoom = maxzoom if maxzoom not in (None, "") else fields.get("maxzoom")
        else:
            if not filename:
                raise HTTPException(status_code=422, detail="raw upload needs ?filename=<original file name>")
            fname = os.path.basename(filename.replace("\\", "/"))
            _check_extension(fname)
            if not name:
                raise HTTPException(status_code=422, detail="raw upload needs ?name=<set name>")
            target = _upload_target(fname)
            size = await _stream_raw(request, target, limit)
        if not name or not vectors.valid_name(name):
            raise HTTPException(status_code=422, detail="name must match " + NAME_PATTERN)
        if size == 0:
            raise HTTPException(status_code=400, detail="the uploaded file is empty")
        z = _parse_maxzoom(maxzoom)
        snap = _start(name=name, provider="import", maxzoom=z, source=str(target), filename=fname, upload=True)
        target = None   # the job owns (and deletes) the uploaded file now
        return snap
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="upload interrupted (client disconnected)") from None
    finally:
        if target is not None:
            Path(target).unlink(missing_ok=True)


# ---- list ---------------------------------------------------------------------------

def _engine_status() -> tuple[dict[str, Any] | None, dict[str, Any]]:
    try:
        status, payload = handoff.request("GET", "/api/vector/status", timeout=min(config.engine_timeout_s(), 4.0))
    except handoff.EngineUnavailable as exc:
        return None, {"running": False, "message": "engine not running - sets are built when it starts",
                      "error": str(exc)}
    if status != 200 or not isinstance(payload, dict):
        detail = payload.get("detail") if isinstance(payload, dict) else None
        return None, {"running": True, "error": f"engine answered HTTP {status}: {detail or 'no detail'}",
                      "message": "engine running, but its vector status failed"
                                 + (" (an older engine without vector support? rebuild it)" if status == 404 else "")}
    return payload, {"running": True, "message": "engine running", "current": payload.get("current"),
                     "queue": payload.get("queue") or []}


def _urls(pub: str, name: str) -> dict[str, str]:
    return {"tilejson": f"{pub}/tiles/vector-sets/{name}.json",
            "style": f"{pub}/tiles/vector-sets/{name}/style.json",
            "arcgis": f"{pub}/arcgis/rest/services/{name}/VectorTileServer"}


@router.get("/api/vectors")
def list_vectors(request: Request) -> JSONResponse:
    from .fetch_api import engine_public_url
    pub = engine_public_url(request)
    payload, engine = _engine_status()
    builds = (payload or {}).get("sets") or {}
    current = (payload or {}).get("current") or None
    queue = list((payload or {}).get("queue") or [])
    sets = []
    for meta in vectors.list_sets():
        name = meta["name"]
        if payload is not None:
            build = builds.get(name) if isinstance(builds.get(name), dict) else None
            live = True
        else:
            build = vectors.read_build(name)     # the engine's last word on the shared volume
            live = False
        eng: dict[str, Any] | None = None
        cur = current if isinstance(current, dict) and current.get("name") == name else None
        if build or cur or name in queue:
            eng = {**(build or {}), "live": live, "queued": name in queue,
                   "position": queue.index(name) + 1 if name in queue else None, "current": cur}
            sig = vectors.source_signature(meta)
            eng["upToDate"] = bool(build and build.get("state") == "done" and sig
                                   and build.get("sourceSignature") == sig)
        meta.pop("previousSource", None)
        sets.append({**meta, "engine": eng, "urls": _urls(pub, name), "job": jobs.vector_job_for(name)})
    from .main import _finite
    response = JSONResponse(_finite({"sets": sets, "engine": engine, "trash": cleanup.trash_status()}))
    response.headers["Cache-Control"] = "no-store"
    return response


# ---- rebuild / delete -----------------------------------------------------------------

def _meta_or_404(name: str) -> dict[str, Any]:
    meta = vectors.read_meta(name) if vectors.valid_name(name) else None
    if not meta:
        raise HTTPException(status_code=404, detail=f"no vector set '{name}'")
    return meta


@router.post("/api/vectors/{name}/build")
def rebuild_vector(name: str) -> dict[str, Any]:
    """Hand the set to the engine again (it rebuilds the tiles)."""
    meta = _meta_or_404(name)
    if jobs.vector_set_busy(name):
        raise HTTPException(status_code=409, detail=f"'{name}' is still downloading - wait for it to finish")
    if meta.get("state") != "downloaded" or vectors.source_path(meta) is None:
        raise HTTPException(status_code=409, detail=f"'{name}' has no complete source data (state "
                                                    f"{meta.get('state')}) - download it again first")
    result = vectors.handoff(name)
    if result["state"] == "error":
        raise HTTPException(status_code=502, detail=result["message"])
    return result


@router.delete("/api/vectors/{name}")
def delete_vector(name: str) -> dict[str, Any]:
    """Delete a set: the engine's tiles (engine down -> moved to the trash
    here), then the source dir. Disk space is freed in the background."""
    if not vectors.valid_name(name):
        raise HTTPException(status_code=404, detail=f"no vector set '{name}'")
    sdir, tdir = vectors.set_dir(name), vectors.tiles_dir(name)
    if not sdir.exists() and not tdir.exists():
        raise HTTPException(status_code=404, detail=f"no vector set '{name}'")
    if jobs.vector_set_busy(name):
        raise HTTPException(status_code=409, detail=f"'{name}' is downloading - cancel that job first")
    try:
        status, payload = handoff.request("DELETE", f"/api/vector/{handoff.quote(name)}", timeout=30)
    except handoff.EngineUnavailable:
        status, payload = None, None
    if status is not None and status >= 400 and status != 404:
        detail = payload.get("detail") if isinstance(payload, dict) else None
        raise HTTPException(status_code=status, detail=detail or f"engine answered HTTP {status}")
    tiles_moved = False
    if status is None or status == 404 or tdir.exists():
        # engine down (nothing can be building) or it does not know the set
        tiles_moved = cleanup.move_to_trash(tdir, f"vector-tiles-{name}")
    source_moved = cleanup.move_to_trash(sdir, f"vector-{name}")
    jobs.clear_finished(name, kind="vector")
    cleanup.purge_async()
    engine_note = ("engine not running - tiles removed by the data-platform" if status is None
                   else "engine removed its tiles")
    parts = [f"{name} deleted"]
    if source_moved:
        parts.append("source data removed")
    if tiles_moved or (status is not None and status < 400):
        parts.append("tiles removed")
    return {"deleted": True, "name": name, "engine": engine_note,
            "message": "; ".join(parts) + f" ({engine_note}). Disk space is freed in the background."}
