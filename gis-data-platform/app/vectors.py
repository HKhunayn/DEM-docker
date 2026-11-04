"""Vector sets on the shared volume (both roles): names, paths, metadata.

data/vector/<name>/vector.json   written by the DATA-PLATFORM (source + state)
data/vector/<name>/source.gpkg | source.pmtiles
data/tiles/vector/<name>/        written by the ENGINE (z/x/y.pbf gzip + build.json)

The data-platform's providers (borders / Protomaps basemap / import) live
below the core section; the engine only uses the core.
See docs/vector-contract.md.
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from .config import DATA_ROOT, TILE_ROOT

VECTOR_ROOT = DATA_ROOT / "vector"          # sources + vector.json (data-platform)
VECTOR_TILES_ROOT = TILE_ROOT / "vector"    # built tiles + build.json (engine)
NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
KINDS = ("borders", "basemap", "import")


# ---- core (both roles) -------------------------------------------------------

def valid_name(name: str) -> bool:
    return bool(NAME_RE.match(str(name or "")))


def set_dir(name: str) -> Path:
    if not valid_name(name):
        raise ValueError(f"invalid vector set name {name!r}")
    return VECTOR_ROOT / name


def tiles_dir(name: str) -> Path:
    if not valid_name(name):
        raise ValueError(f"invalid vector set name {name!r}")
    return VECTOR_TILES_ROOT / name


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """tmp + os.replace, world-readable (nginx/other container read it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


def read_meta(name: str) -> dict[str, Any] | None:
    """vector.json of a set (None when missing/unreadable/invalid name)."""
    if not valid_name(name):
        return None
    return _read_json(set_dir(name) / "vector.json")


def write_meta(name: str, meta: dict[str, Any]) -> dict[str, Any]:
    meta = dict(meta)
    meta["name"] = name
    meta["updated"] = now_iso()
    meta.setdefault("created", meta["updated"])
    write_json_atomic(set_dir(name) / "vector.json", meta)
    return meta


def update_meta(name: str, **fields: Any) -> dict[str, Any] | None:
    meta = read_meta(name)
    if meta is None:
        return None
    meta.update(fields)
    return write_meta(name, meta)


def list_sets() -> list[dict[str, Any]]:
    """Every vector.json on the volume, sorted by name."""
    out = []
    try:
        entries = sorted(VECTOR_ROOT.iterdir())
    except OSError:
        return []
    for d in entries:
        if d.is_dir() and valid_name(d.name):
            meta = _read_json(d / "vector.json")
            if meta is not None:
                meta["name"] = d.name
                out.append(meta)
    return out


def source_path(meta: dict[str, Any]) -> Path | None:
    """The set's source file (source.gpkg / source.pmtiles) if present."""
    src = str(meta.get("source") or "")
    if src not in ("source.gpkg", "source.pmtiles") or not valid_name(meta.get("name", "")):
        return None
    path = set_dir(meta["name"]) / src
    return path if path.is_file() else None


def source_signature(meta: dict[str, Any]) -> str | None:
    """`<size>-<mtime_ns>` of the source file: the engine rebuilds when it changes."""
    path = source_path(meta)
    if path is None:
        return None
    st = path.stat()
    return f"{st.st_size}-{st.st_mtime_ns}"


def read_build(name: str) -> dict[str, Any] | None:
    """build.json written by the engine (None when never built)."""
    if not valid_name(name):
        return None
    return _read_json(tiles_dir(name) / "build.json")


# ---- data-platform providers (borders / protomaps / import) ------------------
# (implemented by the data-platform; the engine never calls these)

import csv  # noqa: E402
import logging  # noqa: E402
import shutil  # noqa: E402
import signal  # noqa: E402
import sqlite3  # noqa: E402
import subprocess  # noqa: E402
import threading  # noqa: E402
import urllib.error  # noqa: E402
import urllib.request  # noqa: E402
import zipfile  # noqa: E402
from typing import Callable  # noqa: E402

from .config import SOURCE_ROOT  # noqa: E402

_log = logging.getLogger(__name__)

LogFn = Callable[[str], None]
ProgressFn = Callable[[dict], None]

MERCATOR_MAX_LAT = 85.0511287798
USER_AGENT = "Mozilla/5.0 (compatible; gis-data-platform vector sets)"
ENGINE_OFFLINE_VECTOR = "engine offline - it builds the set when it starts"

PROVIDERS: dict[str, dict[str, Any]] = {
    "borders": {
        "kind": "borders",
        "label": "Borders — geoBoundaries + Natural Earth",
        "license": "CC BY 4.0 (geoBoundaries) + public domain (Natural Earth)",
        "attribution": "geoBoundaries (CC BY 4.0) · Natural Earth",
        "defaultMaxzoom": 13, "maxzoom": 15, "levels": [0, 1, 2],
    },
    "protomaps": {
        "kind": "basemap",
        "label": "OSM basemap — Protomaps daily build",
        "license": "ODbL",
        "attribution": "© OpenStreetMap contributors · Protomaps",
        "defaultMaxzoom": 15, "maxzoom": 15,
    },
    "import": {
        "kind": "import",
        "label": "Import your own file",
        "license": "your data",
        "attribution": "",
        "defaultMaxzoom": 14, "maxzoom": 15,
    },
}
LEVEL_MINZOOM = {0: 0, 1: 3, 2: 6}

NE_DIR = SOURCE_ROOT / "naturalearth"
GB_DIR = SOURCE_ROOT / "geoboundaries"
NE_BASE = "https://naciscdn.org/naturalearth/10m/cultural/"
NE_LAYERS = {"countries": "ne_10m_admin_0_countries", "states": "ne_10m_admin_1_states_provinces"}
GB_API = "https://www.geoboundaries.org/api/current/gbOpen/{iso}/ADM{level}/"
PM_BUILDS = "https://build-metadata.protomaps.dev/builds.json"
PM_BASE = "https://build.protomaps.com/"
PM_KEY_RE = re.compile(r"^\d{8}\.pmtiles$")

# Above this many countries a borders job uses Natural Earth only (no
# per-country geoBoundaries downloads; admin2 is skipped).
MAX_GB_COUNTRIES = int(os.environ.get("VECTOR_MAX_GB_COUNTRIES", "40"))
# Protomaps extract guard: tiles of the requested pyramid (z..maxzoom).
MAX_BASEMAP_TILES = int(os.environ.get("VECTOR_MAX_BASEMAP_TILES", "6000000"))

# Accepted import formats: (GDAL driver, id, label, file extensions)
IMPORT_FORMATS = (
    ("GPKG", "gpkg", "GeoPackage", (".gpkg",)),
    ("ESRI Shapefile", "shapefile", "Shapefile (.zip with .shp/.dbf/.shx/.prj)", (".zip",)),
    ("GeoJSON", "geojson", "GeoJSON", (".geojson", ".json")),
    ("GeoJSONSeq", "geojsonseq", "GeoJSON sequence", (".geojsonl", ".geojsons", ".ndjson")),
    ("KML", "kml", "KML", (".kml",)),
    ("LIBKML", "kmz", "KMZ", (".kmz",)),
    ("FlatGeobuf", "fgb", "FlatGeobuf", (".fgb",)),
    ("Parquet", "geoparquet", "GeoParquet", (".parquet", ".geoparquet")),
    ("CSV", "csv", "CSV (WKT or lon/lat columns)", (".csv",)),
)
CSV_OPEN_OPTIONS = ["-oo", "X_POSSIBLE_NAMES=lon,longitude,lng,long,x", "-oo", "Y_POSSIBLE_NAMES=lat,latitude,y",
                    "-oo", "GEOM_POSSIBLE_NAMES=wkt,geometry,geom,the_geom,shape", "-oo", "KEEP_GEOM_COLUMNS=NO"]
_RESERVED_PREFIXES = ("gpkg_", "rtree_", "sqlite_")


class VectorError(Exception):
    """A provider step failed (message is shown to the user)."""


class Cancelled(VectorError):
    """The job's stop event was set."""


class NameConflict(VectorError):
    """A vector set of another kind already uses this name."""


# ---- tools ---------------------------------------------------------------------

def tool(name: str) -> str | None:
    """Path of a CLI tool (ogr2ogr, ogrinfo, pmtiles) or None."""
    return shutil.which(name)


def provider_status(provider: str) -> tuple[bool, str]:
    if provider not in PROVIDERS:
        return False, "unknown provider"
    needed = ("pmtiles",) if provider == "protomaps" else ("ogr2ogr", "ogrinfo")
    missing = [t for t in needed if not tool(t)]
    if missing:
        return False, f"{', '.join(missing)} not installed in this image (rebuild the data-platform image)"
    return True, ""


_FORMATS_CACHE: dict[str, Any] = {"t": 0.0, "drivers": None}
_FORMAT_RE = re.compile(r"^\s+(.+?)\s+-([a-z,]+)-\s+\(([^)]*)\):")


def gdal_vector_drivers() -> set[str]:
    """Short names of the GDAL vector drivers (`ogrinfo --formats`), cached."""
    if _FORMATS_CACHE["drivers"] is not None and time.monotonic() - _FORMATS_CACHE["t"] < 600:
        return _FORMATS_CACHE["drivers"]
    drivers: set[str] = set()
    exe = tool("ogrinfo")
    if exe:
        try:
            out = subprocess.run([exe, "--formats"], capture_output=True, text=True, timeout=30).stdout
            for line in out.splitlines():
                m = _FORMAT_RE.match(line)
                if m and "vector" in m.group(2).split(","):
                    drivers.add(m.group(1).strip())
        except (OSError, subprocess.SubprocessError):
            _log.exception("ogrinfo --formats failed")
    _FORMATS_CACHE.update(t=time.monotonic(), drivers=drivers)
    return drivers


def import_formats() -> list[dict[str, Any]]:
    """The accepted import formats this image's GDAL can read."""
    drivers = gdal_vector_drivers()
    out = []
    for driver, fid, label, exts in IMPORT_FORMATS:
        ok = driver in drivers or (fid == "kmz" and "KML" in drivers)
        if ok:
            out.append({"id": fid, "label": label, "driver": driver, "extensions": list(exts)})
    return out


def import_extensions() -> set[str]:
    return {ext for f in import_formats() for ext in f["extensions"]}


def file_extension(filename: str) -> str:
    return os.path.splitext(str(filename or "").lower())[1]


# ---- subprocess + downloads ------------------------------------------------------

_PCT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s?%")


def _kill(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
        proc.wait(timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            proc.wait(timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


def run_tool(cmd: list[str], log: LogFn, stop: threading.Event | None = None,
             on_line: Callable[[str], None] | None = None, quiet: bool = False,
             timeout: float | None = None) -> list[str]:
    """Run a CLI tool; stream its output (\\r progress bars included) to `log`
    (progress lines throttled to one per second). Cancels with `stop`.
    Raises VectorError on a non-zero exit, Cancelled when stopped."""
    if not quiet:
        log("$ " + " ".join(cmd))
    kwargs: dict[str, Any] = {"start_new_session": True} if os.name == "posix" else {}
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                **kwargs)
    except OSError as exc:
        raise VectorError(f"could not start {os.path.basename(cmd[0])}: {exc}") from None
    lines: list[str] = []
    last_progress = [0.0]

    def reader() -> None:
        assert proc.stdout is not None
        buf = b""
        while True:
            chunk = proc.stdout.read1(65536) if hasattr(proc.stdout, "read1") else proc.stdout.read(4096)
            if not chunk:
                break
            buf += chunk
            parts = re.split(rb"[\r\n]", buf)
            buf = parts.pop()
            for raw in parts:
                handle(raw, progress_like=b"%" in raw)
        if buf:
            handle(buf, progress_like=False)

    def handle(raw: bytes, progress_like: bool) -> None:
        line = raw.decode("utf-8", "replace").strip()
        if not line:
            return
        lines.append(line)
        del lines[:-200]
        if on_line:
            try:
                on_line(line)
            except Exception:  # noqa: BLE001
                pass
        if quiet:
            return
        now = time.monotonic()
        if progress_like and now - last_progress[0] < 1.0:
            return
        if progress_like:
            last_progress[0] = now
        log(line[:500])

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    t0 = time.monotonic()
    while proc.poll() is None:
        if stop is not None and stop.is_set():
            _kill(proc)
            thread.join(timeout=5)
            raise Cancelled("cancelled")
        if timeout and time.monotonic() - t0 > timeout:
            _kill(proc)
            thread.join(timeout=5)
            raise VectorError(f"{os.path.basename(cmd[0])} timed out after {timeout:.0f} s")
        time.sleep(0.1)
    thread.join(timeout=10)
    if proc.returncode != 0:
        tail = " | ".join(lines[-4:]) or "no output"
        raise VectorError(f"{os.path.basename(cmd[0])} failed (exit {proc.returncode}): {tail[:600]}")
    return lines


def _check_stop(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise Cancelled("cancelled")


def _open_url(url: str, timeout: float):
    if not url.lower().startswith(("https://", "http://")):
        raise VectorError(f"refusing to download {url!r} (http/https only)")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    return urllib.request.urlopen(req, timeout=timeout)  # noqa: S310 (scheme checked)


def http_json(url: str, timeout: float = 30.0) -> Any:
    try:
        with _open_url(url, timeout) as response:
            return json.loads(response.read(16 * 1024 ** 2))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise VectorError(f"{url}: {getattr(exc, 'reason', exc)}") from None


def download_file(url: str, dest: Path, log: LogFn, stop: threading.Event | None = None,
                  progress: ProgressFn | None = None, timeout: float = 60.0, label: str = "") -> int:
    """Stream `url` to `dest` (.part + os.replace). Returns the size."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
    label = label or dest.name
    got = 0
    try:
        with _open_url(url, timeout) as response, open(part, "wb") as fh:
            total = int(response.headers.get("Content-Length") or 0) or None
            last = 0.0
            while True:
                _check_stop(stop)
                chunk = response.read(1024 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                now = time.monotonic()
                if now - last >= 2.0:
                    last = now
                    pct = f" ({got * 100 // total}%)" if total else ""
                    log(f"  {label}: {got / 1024 ** 2:,.1f} MB{f' of {total / 1024 ** 2:,.1f} MB' if total else ''}{pct}")
                    if progress:
                        progress({"phase": f"downloading {label}", "bytes": got, "total": total})
        os.chmod(part, 0o644)
        os.replace(part, dest)
    except (urllib.error.URLError, OSError) as exc:
        raise VectorError(f"download of {label} failed: {getattr(exc, 'reason', exc)}") from None
    finally:
        if part.exists():
            try:
                part.unlink()
            except OSError:
                pass
    log(f"  {label}: {got / 1024 ** 2:,.1f} MB downloaded")
    return got


_PM_CACHE: dict[str, Any] = {"t": 0.0, "key": None, "error": None}


def protomaps_build(timeout: float = 8.0, max_age: float = 3600.0) -> str | None:
    """Newest Protomaps daily build key (e.g. 20261103.pmtiles), cached."""
    age = time.monotonic() - _PM_CACHE["t"]
    if _PM_CACHE["t"] and (age < max_age if _PM_CACHE["key"] else age < 60):
        return _PM_CACHE["key"]
    key = None
    try:
        builds = http_json(PM_BUILDS, timeout=timeout)
        keys = sorted(str(b.get("key")) for b in builds if isinstance(b, dict) and PM_KEY_RE.match(str(b.get("key"))))
        key = keys[-1] if keys else None
        _PM_CACHE["error"] = None if key else "no build listed"
    except VectorError as exc:
        _PM_CACHE["error"] = str(exc)
    _PM_CACHE.update(t=time.monotonic(), key=key)
    return key


# ---- metadata lifecycle ----------------------------------------------------------

def check_name(name: str, kind: str) -> None:
    """NameConflict when a set of another kind already uses `name`."""
    meta = read_meta(name)
    if meta and meta.get("kind") and meta.get("kind") != kind:
        raise NameConflict(f"vector set '{name}' already exists as a {meta.get('kind')} set; delete it first "
                           f"(Data library) or choose another name")


def begin_set(name: str, provider: str, bbox: list[float] | None, minzoom: int, maxzoom: int,
              **extra: Any) -> dict[str, Any]:
    """vector.json state=downloading (keeps `created` and the last good source info)."""
    info = PROVIDERS[provider]
    meta = read_meta(name) or {}
    previous_ok = meta.get("state") == "downloaded" or bool(meta.get("previousSource"))
    meta.update({
        "kind": info["kind"], "provider": provider, "label": info["label"],
        "attribution": info["attribution"], "license": info["license"],
        "bbox": [round(float(v), 6) for v in bbox] if bbox else meta.get("bbox"),
        "minzoom": minzoom, "maxzoom": maxzoom, "state": "downloading", "error": None,
        "previousSource": meta.get("source") if previous_ok and source_path(meta) else None,
    })
    meta.update(extra)
    return write_meta(name, meta)


def fail_set(name: str, message: str) -> None:
    """A download/convert failed or was cancelled: an older complete source
    stays usable (state downloaded + error note), otherwise state error."""
    meta = read_meta(name)
    if not meta or meta.get("state") != "downloading":
        return
    prev = meta.get("previousSource")
    if prev and source_path({**meta, "source": prev}):
        meta.update(state="downloaded", source=prev, error=f"last download failed: {message} - the previous data is kept")
    else:
        meta.update(state="error", error=message)
    meta.pop("previousSource", None)
    write_meta(name, meta)


def finish_set(name: str, source: str, **fields: Any) -> dict[str, Any]:
    meta = read_meta(name) or {"name": name}
    path = set_dir(name) / source
    meta.update(fields)
    meta.update(state="downloaded", error=None, source=source, sourceBytes=path.stat().st_size)
    meta.pop("previousSource", None)
    # the other source kind of an older set with the same name is stale now
    for other in ("source.gpkg", "source.pmtiles"):
        if other != source:
            try:
                (set_dir(name) / other).unlink()
            except OSError:
                pass
    return write_meta(name, meta)


def mark_interrupted(message: str) -> int:
    """At platform start: sets left `downloading` by a killed process."""
    n = 0
    for meta in list_sets():
        if meta.get("state") == "downloading":
            fail_set(meta["name"], message)
            n += 1
    return n


def handoff(name: str) -> dict[str, Any]:
    """Ask the engine to build the set. Never raises:
    {state: queued | started | engine-offline | error, message}."""
    from . import handoff as engine_client
    try:
        status, payload = engine_client.request("POST", "/api/vector/jobs", {"name": name}, timeout=15)
    except engine_client.EngineUnavailable as exc:
        return {"state": "engine-offline", "message": ENGINE_OFFLINE_VECTOR, "detail": str(exc)}
    if status in (200, 201, 202):
        payload = payload if isinstance(payload, dict) else {}
        state = payload.get("state") if payload.get("state") in ("queued", "started") else "queued"
        pos = payload.get("position")
        msg = (f"the engine is building '{name}'" if state == "started"
               else f"queued in the engine{f' (position {pos})' if pos else ''}: it builds '{name}' next")
        return {"state": state, "message": payload.get("message") or msg, "position": pos}
    detail = payload.get("detail") if isinstance(payload, dict) else None
    return {"state": "error", "message": f"the engine refused the build (HTTP {status}): {detail or 'no detail'}"}


# ---- GeoPackage inspection -------------------------------------------------------

_GEOM_KIND = {"POINT": "point", "MULTIPOINT": "point", "LINESTRING": "line", "MULTILINESTRING": "line",
              "POLYGON": "polygon", "MULTIPOLYGON": "polygon", "CURVEPOLYGON": "polygon",
              "MULTISURFACE": "polygon", "COMPOUNDCURVE": "line", "MULTICURVE": "line", "CIRCULARSTRING": "line"}
_LABEL_FIELDS = ("name", "name_en", "name_ar", "title", "label", "nom", "nombre")


def _qi(identifier: str) -> str:
    """SQL identifier quoting."""
    return '"' + str(identifier).replace('"', '""') + '"'


def _qs(value: Any) -> str:
    """SQL string literal (NULL for None)."""
    return "NULL" if value is None else "'" + str(value).replace("'", "''") + "'"


def gpkg_layers(path: Path) -> list[dict[str, Any]]:
    """[{id, geometry, features, fields, bbox}] of a GeoPackage (read-only sqlite)."""
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = con.execute(
            "SELECT c.table_name, g.geometry_type_name, c.min_x, c.min_y, c.max_x, c.max_y "
            "FROM gpkg_contents c JOIN gpkg_geometry_columns g ON g.table_name = c.table_name "
            "WHERE c.data_type = 'features' ORDER BY c.table_name").fetchall()
        out = []
        for table, gtype, x0, y0, x1, y1 in rows:
            count = con.execute(f"SELECT count(*) FROM {_qi(table)}").fetchone()[0]
            fields = [r[1] for r in con.execute(f"PRAGMA table_info({_qi(table)})").fetchall()]
            bbox = [x0, y0, x1, y1] if None not in (x0, y0, x1, y1) else None
            out.append({"id": table, "geometry": _GEOM_KIND.get(str(gtype).upper(), "polygon"),
                        "features": int(count), "fields": fields, "bbox": bbox})
        return out
    finally:
        con.close()


def _label_field(fields: list[str]) -> str | None:
    lower = {f.lower(): f for f in fields}
    for cand in _LABEL_FIELDS:
        if cand in lower:
            return lower[cand]
    return None


def ogr_layers(src: str, extra: list[str] | None = None, log: LogFn | None = None) -> list[dict[str, Any]]:
    """Layers of any OGR datasource via `ogrinfo -json -so`."""
    exe = tool("ogrinfo")
    if not exe:
        raise VectorError("ogrinfo not installed")
    cmd = [exe, "-ro", "-json", "-so", *(extra or []), src]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.SubprocessError) as exc:
        raise VectorError(f"ogrinfo failed: {exc}") from None
    if res.returncode != 0:
        msg = (res.stderr or res.stdout or "").strip().splitlines()
        raise VectorError(f"GDAL cannot read this file: {(msg[-1] if msg else 'unknown format')[:400]}")
    try:
        info = json.loads(res.stdout)
    except ValueError:
        raise VectorError("ogrinfo returned unreadable output") from None
    return [layer for layer in info.get("layers") or [] if isinstance(layer, dict)]


def _clamp_bbox(bbox: list[float]) -> list[float]:
    w, s, e, n = (float(v) for v in bbox)
    w, e = max(-180.0, min(180.0, w)), max(-180.0, min(180.0, e))
    s, n = max(-90.0, min(90.0, s)), max(-90.0, min(90.0, n))
    if e - w < 1e-4:
        w, e = max(-180.0, w - 0.0005), min(180.0, e + 0.0005)
    if n - s < 1e-4:
        s, n = max(-90.0, s - 0.0005), min(90.0, n + 0.0005)
    return [round(w, 6), round(s, 6), round(e, 6), round(n, 6)]


# ---- borders ---------------------------------------------------------------------

def ensure_naturalearth(log: LogFn, stop: threading.Event | None = None,
                        progress: ProgressFn | None = None) -> dict[str, Path]:
    """Natural Earth 10m countries + states shapefiles, downloaded once to
    data/sources/naturalearth/<layer>/<layer>.shp."""
    out: dict[str, Path] = {}
    for key, layer in NE_LAYERS.items():
        target = NE_DIR / layer
        shp = target / f"{layer}.shp"
        if shp.is_file():
            out[key] = shp
            continue
        log(f"Natural Earth {layer}: downloading (once; kept in data/sources/naturalearth)")
        zpath = NE_DIR / f"{layer}.zip"
        download_file(NE_BASE + f"{layer}.zip", zpath, log, stop, progress, label=f"{layer}.zip")
        tmp = NE_DIR / f".tmp-{layer}-{uuid.uuid4().hex[:6]}"
        tmp.mkdir(parents=True, exist_ok=True)
        try:
            with zipfile.ZipFile(zpath) as zf:
                for member in zf.infolist():
                    base = os.path.basename(member.filename)
                    if not base or member.is_dir() or not base.startswith(layer) or "/" in base or "\\" in base:
                        continue
                    with zf.open(member) as src, open(tmp / base, "wb") as dst:
                        shutil.copyfileobj(src, dst)
            if not (tmp / f"{layer}.shp").is_file():
                raise VectorError(f"{layer}.zip has no {layer}.shp")
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            os.replace(tmp, target)
        except zipfile.BadZipFile:
            raise VectorError(f"{layer}.zip is not a valid zip file") from None
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            try:
                zpath.unlink()
            except OSError:
                pass
        out[key] = shp
    return out


def countries_in_bbox(countries_shp: Path, bbox: list[float]) -> list[dict[str, Any]]:
    """Natural Earth countries whose polygon intersects the bbox."""
    exe = tool("ogr2ogr")
    if not exe:
        raise VectorError("ogr2ogr not installed")
    layer = countries_shp.stem
    w, s, e, n = bbox
    sql = f"SELECT ISO_A3, ISO_A3_EH, ADM0_A3, NAME, NAME_EN, NAME_AR, geometry FROM {_qi(layer)}"
    cmd = [exe, "-f", "CSV", "/vsistdout/", str(countries_shp), "-dialect", "SQLite", "-sql", sql,
           "-spat", str(w), str(s), str(e), str(n)]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    if res.returncode != 0:
        raise VectorError(f"could not list the countries of the bbox: {(res.stderr or '').strip()[-300:]}")
    out, seen = [], set()
    for row in csv.DictReader(res.stdout.splitlines()):
        row = {k.upper(): (v or "").strip() for k, v in row.items() if k}
        iso = next((row.get(k) for k in ("ISO_A3", "ISO_A3_EH", "ADM0_A3")
                    if re.match(r"^[A-Z]{3}$", row.get(k) or "")), None)
        if not iso or iso in seen:
            continue
        seen.add(iso)
        out.append({"iso": iso, "adm0_a3": row.get("ADM0_A3") or iso, "name": row.get("NAME") or iso,
                    "name_en": row.get("NAME_EN") or row.get("NAME") or iso, "name_ar": row.get("NAME_AR") or None})
    return sorted(out, key=lambda c: c["iso"])


def geoboundaries_file(iso: str, level: int, log: LogFn, stop: threading.Event | None = None,
                       progress: ProgressFn | None = None) -> Path | None:
    """geoBoundaries gbOpen GeoJSON of one country/level (cached in
    data/sources/geoboundaries/); None when geoBoundaries has none."""
    if not re.match(r"^[A-Z]{3}$", iso) or level not in (0, 1, 2):
        return None
    dest = GB_DIR / f"{iso}_ADM{level}.geojson"
    if dest.is_file() and dest.stat().st_size > 0:
        return dest
    try:
        meta = http_json(GB_API.format(iso=iso, level=level))
    except VectorError as exc:
        log(f"  geoBoundaries {iso} ADM{level}: not available ({exc})")
        return None
    if isinstance(meta, list):
        meta = meta[0] if meta else {}
    if not isinstance(meta, dict):
        return None
    for key in ("gjDownloadURL", "simplifiedGeometryGeoJSON"):
        url = str(meta.get(key) or "")
        if not url.startswith("https://"):
            continue
        try:
            download_file(url, dest, log, stop, progress, timeout=120, label=f"geoBoundaries {iso} ADM{level}")
            return dest
        except Cancelled:
            raise
        except VectorError as exc:
            log(f"  geoBoundaries {iso} ADM{level}: {key} failed ({exc})")
    return None


def _ogr_append(out: Path, src: str, sql: str, table: str, bbox: list[float], log: LogFn,
                stop: threading.Event | None) -> None:
    exe = tool("ogr2ogr")
    w, s, e, n = (str(v) for v in bbox)
    cmd = [exe, "-f", "GPKG", *(["-update", "-append"] if out.exists() else []), str(out), src,
           "-dialect", "SQLite", "-sql", sql, "-nln", table, "-nlt", "MULTIPOLYGON", "-t_srs", "EPSG:4326",
           # whole features that touch the bbox, NOT clipped: a clip cut would be drawn
           # as a fake border line along the bbox edge
           "-spat", w, s, e, n, "-makevalid", "-lco", "GEOMETRY_NAME=geom"]
    run_tool(cmd, log, stop, quiet=True)


def download_borders(name: str, bbox: list[float], levels: list[int], minzoom: int, maxzoom: int,
                     log: LogFn, stop: threading.Event | None = None,
                     progress: ProgressFn | None = None) -> dict[str, Any]:
    """geoBoundaries ADM0/1/2 (+ Natural Earth names/fallback) touching the
    bbox -> data/vector/<name>/source.gpkg (tables admin0/admin1/admin2)."""
    progress = progress or (lambda _p: None)
    levels = sorted({int(v) for v in levels if int(v) in (0, 1, 2)}) or [0, 1]
    ok, reason = provider_status("borders")
    if not ok:
        raise VectorError(reason)
    progress({"phase": "Natural Earth (country list)", "percent": 0})
    ne = ensure_naturalearth(log, stop, progress)
    _check_stop(stop)
    countries = countries_in_bbox(ne["countries"], bbox)
    if not countries:
        raise VectorError("no country intersects this bbox (open sea?) - select an area on land")
    use_gb = len(countries) <= MAX_GB_COUNTRIES
    warnings: list[str] = []
    if not use_gb:
        warnings.append(f"{len(countries)} countries in the bbox (> {MAX_GB_COUNTRIES}): Natural Earth only "
                        f"(admin0/admin1, no admin2) - select a smaller area for geoBoundaries detail")
        log("NOTE " + warnings[-1])
    log(f"countries in the bbox: {', '.join(c['iso'] for c in countries)}")
    sdir = set_dir(name)
    sdir.mkdir(parents=True, exist_ok=True)
    tmp = sdir / ".source-tmp.gpkg"
    for stale in sdir.glob(".source-tmp.gpkg*"):
        stale.unlink()
    states_layer = ne["states"].stem
    total = len(countries) * len(levels)
    done = 0
    fallbacks: list[str] = []
    missing: list[str] = []
    try:
        for c in countries:
            for level in levels:
                _check_stop(stop)
                tag = f"{c['iso']} ADM{level}"
                progress({"phase": f"borders {tag}", "percent": round(100 * done / total, 1),
                          "done": done, "total": total})
                gb = geoboundaries_file(c["iso"], level, log, stop, progress) if use_gb else None
                table = f"admin{level}"
                wrote = False
                if gb is not None:
                    try:
                        layers = ogr_layers(str(gb))
                    except VectorError as exc:
                        log(f"  {tag}: unreadable geoBoundaries file ({exc}) - deleting it")
                        gb.unlink(missing_ok=True)
                        layers = []
                    lyr = layers[0] if layers else None
                    fields = {f.get("name") for f in (lyr or {}).get("fields") or []}
                    if lyr and "shapeName" in fields:
                        iso_expr = (f"COALESCE(NULLIF(g.shapeISO, ''), {_qs(c['iso'])})" if "shapeISO" in fields
                                    else _qs(c["iso"]))
                        if level == 0:
                            iso_expr, name_ar = _qs(c["iso"]), f"CAST({_qs(c['name_ar'])} AS TEXT)"
                        else:
                            name_ar = "CAST(NULL AS TEXT)"
                        base = (f"SELECT g.shapeName AS name, g.shapeName AS name_en, {{name_ar}} AS name_ar, "
                                f"{iso_expr} AS iso, CAST({level} AS INTEGER) AS level, g.geometry "
                                f"FROM {_qi(lyr['name'])} g")
                        attempts = []
                        if level == 1 and "shapeISO" in fields:
                            attempts.append(base.format(name_ar="CAST(n.name_ar AS TEXT)") +
                                            f" LEFT JOIN {_qi(str(ne['states']))}.{_qi(states_layer)} n "
                                            f"ON n.iso_3166_2 = g.shapeISO")
                        attempts.append(base.format(name_ar=name_ar))
                        for i, sql in enumerate(attempts):
                            try:
                                _ogr_append(tmp, str(gb), sql, table, bbox, log, stop)
                                wrote = True
                                break
                            except Cancelled:
                                raise
                            except VectorError as exc:
                                log(f"  {tag}: {'name_ar join' if i < len(attempts) - 1 else 'convert'} failed ({exc})")
                if not wrote and level in (0, 1):
                    a3 = _qs(c["adm0_a3"])
                    if level == 0:
                        src = ne["countries"]
                        sql = (f"SELECT NAME AS name, NAME_EN AS name_en, CAST(NAME_AR AS TEXT) AS name_ar, "
                               f"{_qs(c['iso'])} AS iso, CAST(0 AS INTEGER) AS level, geometry "
                               f"FROM {_qi(src.stem)} WHERE ADM0_A3 = {a3}")
                    else:
                        src = ne["states"]
                        sql = (f"SELECT name AS name, name_en AS name_en, CAST(name_ar AS TEXT) AS name_ar, "
                               f"iso_3166_2 AS iso, CAST(1 AS INTEGER) AS level, geometry "
                               f"FROM {_qi(src.stem)} WHERE adm0_a3 = {a3}")
                    _ogr_append(tmp, str(src), sql, table, bbox, log, stop)
                    wrote = True
                    fallbacks.append(tag)
                    log(f"  {tag}: Natural Earth used (no geoBoundaries data)")
                if not wrote:
                    missing.append(tag)
                    log(f"  {tag}: no data (geoBoundaries has none and Natural Earth has no admin2)")
                else:
                    log(f"  {tag}: added")
                done += 1
        if not tmp.exists():
            raise VectorError("no border polygons were found for this bbox")
        layers = [layer for layer in gpkg_layers(tmp) if layer["features"] > 0]
        if not layers:
            raise VectorError("no border polygons intersect the bbox")
        # bounds = the extent of the (unclipped) features, so clients never cut
        # the borders at the selection rectangle
        boxes = [layer["bbox"] for layer in layers if layer.get("bbox")]
        if boxes:
            bbox = _clamp_bbox([min(b[0] for b in boxes), min(b[1] for b in boxes),
                                max(b[2] for b in boxes), max(b[3] for b in boxes)])
        os.chmod(tmp, 0o644)
        os.replace(tmp, sdir / "source.gpkg")
    finally:
        for stale in sdir.glob(".source-tmp.gpkg*"):
            stale.unlink(missing_ok=True)
    out_layers = [{"id": layer["id"], "geometry": "polygon", "features": layer["features"],
                   "minzoom": LEVEL_MINZOOM.get(int(layer["id"][-1]) if layer["id"][-1].isdigit() else 0, 0),
                   "label": "name"} for layer in layers]
    if missing:
        warnings.append(f"no data for {', '.join(missing)}")
    if fallbacks:
        warnings.append(f"Natural Earth used for {', '.join(fallbacks)}")
    meta = finish_set(name, "source.gpkg", layers=out_layers, levels=levels, bbox=list(bbox),
                      countries=[c["iso"] for c in countries], warnings=warnings or None)
    progress({"phase": "done", "percent": 100})
    counts = ", ".join("%s %d" % (layer["id"], layer["features"]) for layer in out_layers)
    log(f"WROTE source.gpkg: {counts} features, {meta['sourceBytes'] / 1024 ** 2:,.1f} MB")
    return {"layers": out_layers, "countries": meta["countries"], "sourceBytes": meta["sourceBytes"],
            "warnings": warnings}


# ---- Protomaps basemap -----------------------------------------------------------

def count_tiles(bbox: list[float], minzoom: int, maxzoom: int) -> int:
    import math

    def tx(lon: float, z: int) -> int:
        return min(2 ** z - 1, max(0, int((lon + 180.0) / 360.0 * 2 ** z)))

    def ty(lat: float, z: int) -> int:
        lat = max(-MERCATOR_MAX_LAT, min(MERCATOR_MAX_LAT, lat))
        r = math.radians(lat)
        return min(2 ** z - 1, max(0, int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * 2 ** z)))

    w, s, e, n = bbox
    return sum((tx(e, z) - tx(w, z) + 1) * (ty(s, z) - ty(n, z) + 1) for z in range(minzoom, maxzoom + 1))


def download_basemap(name: str, bbox: list[float], minzoom: int, maxzoom: int, log: LogFn,
                     stop: threading.Event | None = None, progress: ProgressFn | None = None) -> dict[str, Any]:
    """`pmtiles extract` of the newest Protomaps daily build for the bbox ->
    data/vector/<name>/source.pmtiles."""
    progress = progress or (lambda _p: None)
    exe = tool("pmtiles")
    if not exe:
        raise VectorError("pmtiles not installed in this image (rebuild the data-platform image)")
    key = protomaps_build(timeout=20, max_age=600)
    if not key:
        raise VectorError(f"could not find the newest Protomaps build ({_PM_CACHE.get('error') or 'no answer'})")
    log(f"Protomaps build {key} (https://build.protomaps.com/{key})")
    sdir = set_dir(name)
    sdir.mkdir(parents=True, exist_ok=True)
    tmp = sdir / ".source-tmp.pmtiles"
    tmp.unlink(missing_ok=True)
    w, s, e, n = bbox
    cmd = [exe, "extract", PM_BASE + key, str(tmp), f"--bbox={w},{s},{e},{n}", f"--maxzoom={maxzoom}"]
    if minzoom > 0:
        cmd.append(f"--minzoom={minzoom}")
    state: dict[str, Any] = {"percent": None, "phase": "planning the extract"}
    t0 = time.monotonic()

    def on_line(line: str) -> None:
        m = _PCT_RE.search(line)
        if m:
            state["percent"] = min(100.0, float(m.group(1)))
        low = line.lower()
        if "fetching" in low or "download" in low:
            state["phase"] = "downloading tiles"

    done = threading.Event()

    def watcher() -> None:
        last_log = 0.0
        while not done.wait(2.0):
            size = tmp.stat().st_size if tmp.exists() else 0
            progress({"phase": state["phase"], "percent": state["percent"], "bytes": size})
            if time.monotonic() - last_log >= 10:
                last_log = time.monotonic()
                pct = f", {state['percent']:.0f}%" if state["percent"] is not None else ""
                log(f"  source.pmtiles: {size / 1024 ** 2:,.1f} MB written{pct} ({time.monotonic() - t0:.0f} s)")

    threading.Thread(target=watcher, daemon=True).start()
    try:
        run_tool(cmd, log, stop, on_line=on_line)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise VectorError("pmtiles extract wrote no file")
        os.chmod(tmp, 0o644)
        os.replace(tmp, sdir / "source.pmtiles")
    finally:
        done.set()
        tmp.unlink(missing_ok=True)
    meta = finish_set(name, "source.pmtiles", build={"date": key[:8], "key": key})
    progress({"phase": "done", "percent": 100, "bytes": meta["sourceBytes"]})
    log(f"WROTE source.pmtiles {meta['sourceBytes'] / 1024 ** 2:,.1f} MB (build {key[:8]})")
    return {"build": key[:8], "sourceBytes": meta["sourceBytes"]}


# ---- import ----------------------------------------------------------------------

def _layer_id(raw: str, used: set[str]) -> str:
    base = re.sub(r"[^a-z0-9_]+", "_", str(raw or "").lower()).strip("_")[:48] or "layer"
    if base[0].isdigit() or base.startswith(_RESERVED_PREFIXES):
        base = f"l_{base}"
    out, i = base, 2
    while out in used:
        out, i = f"{base}_{i}", i + 1
    used.add(out)
    return out


def _display_layer_name(layer: str | None, path: Path, original_name: str | None) -> str:
    """Single-layer formats name the layer after the file: use the user's
    original file name, not the upload's temporary one."""
    layer = str(layer or "")
    stem = path.name.rsplit(".", 1)[0]
    if original_name and (not layer or layer == stem or layer == path.name):
        return os.path.basename(original_name).rsplit(".", 1)[0]
    return layer or "layer"


_SPLIT = (("points", "MULTIPOINT", ("POINT", "MULTIPOINT")),
          ("lines", "MULTILINESTRING", ("LINESTRING", "MULTILINESTRING")),
          ("polygons", "MULTIPOLYGON", ("POLYGON", "MULTIPOLYGON")))


def import_file(name: str, path: Path, maxzoom: int, log: LogFn, stop: threading.Event | None = None,
                progress: ProgressFn | None = None, original_name: str | None = None) -> dict[str, Any]:
    """Any OGR-readable file -> data/vector/<name>/source.gpkg (EPSG:4326,
    multi-geometries, valid; one table per source layer)."""
    progress = progress or (lambda _p: None)
    ok, reason = provider_status("import")
    if not ok:
        raise VectorError(reason)
    ext = file_extension(original_name or path.name)
    extra = CSV_OPEN_OPTIONS if ext == ".csv" else []
    candidates = [f"/vsizip/{path}"] if ext == ".zip" else [str(path)]
    if ext == ".kmz":
        candidates.append(f"/vsizip/{path}/doc.kml")
    src, layers, err = None, [], None
    progress({"phase": "reading the file", "percent": 0})
    for cand in candidates:
        try:
            layers = ogr_layers(cand, extra)
            src = cand
            break
        except VectorError as exc:
            err = exc
    if src is None:
        raise err or VectorError("GDAL cannot read this file")
    geo_layers = [lyr for lyr in layers if lyr.get("geometryFields")]
    if not geo_layers:
        raise VectorError("the file has no layer with geometries")
    sdir = set_dir(name)
    sdir.mkdir(parents=True, exist_ok=True)
    tmp = sdir / ".source-tmp.gpkg"
    for stale in sdir.glob(".source-tmp.gpkg*"):
        stale.unlink()
    exe = tool("ogr2ogr")
    used: set[str] = set()
    total = len(geo_layers)
    try:
        for i, lyr in enumerate(geo_layers):
            _check_stop(stop)
            gf = lyr["geometryFields"][0]
            gtype = re.sub(r"^(3D|MEASURED)+", "", str(gf.get("type") or "Unknown").replace(" ", "").upper())
            gtype = re.sub(r"(ZM|Z|M|25D)$", "", gtype)
            lid = _layer_id(_display_layer_name(lyr.get("name"), path, original_name), used)
            progress({"phase": f"converting layer {lyr.get('name')}", "percent": round(100 * i / total, 1),
                      "done": i, "total": total, "features": lyr.get("featureCount")})
            log(f"layer {lyr.get('name')!r}: {lyr.get('featureCount', '?')} features, {gf.get('type')} -> {lid}")
            srs = ["-s_srs", "EPSG:4326"] if not gf.get("coordinateSystem") else []
            common = [*extra, "-t_srs", "EPSG:4326", *srs, "-makevalid", "-lco", "GEOMETRY_NAME=geom",
                      "-lco", "FID=fid_gpkg"]
            if gtype in _GEOM_KIND:
                jobs_ = [(lid, ["-nlt", "PROMOTE_TO_MULTI"])]
            else:   # mixed geometry types: one table per kind
                used.discard(lid)
                jobs_ = []
                for suffix, nlt, types in _SPLIT:
                    where = "OGR_GEOMETRY IN (" + ",".join(f"'{t}'" for t in types) + ")"
                    jobs_.append((_layer_id(f"{lid}_{suffix}", used), ["-nlt", nlt, "-where", where]))
            for table, opts in jobs_:
                cmd = [exe, "-f", "GPKG", *(["-update", "-append"] if tmp.exists() else []), str(tmp), src,
                       str(lyr.get("name") or ""), "-nln", table, *opts, *common]
                run_tool(cmd, log, stop)
        if not tmp.exists():
            raise VectorError("nothing was converted")
        found = gpkg_layers(tmp)
        out_layers = [{"id": layer["id"], "geometry": layer["geometry"], "features": layer["features"],
                       "minzoom": 0, "label": _label_field(layer["fields"])}
                      for layer in found if layer["features"] > 0]
        if not out_layers:
            raise VectorError("the file has no features with a usable geometry")
        boxes = [layer["bbox"] for layer in found if layer["features"] > 0 and layer["bbox"]]
        if not boxes:
            raise VectorError("could not determine the data extent")
        bbox = _clamp_bbox([min(b[0] for b in boxes), min(b[1] for b in boxes),
                            max(b[2] for b in boxes), max(b[3] for b in boxes)])
        os.chmod(tmp, 0o644)
        os.replace(tmp, sdir / "source.gpkg")
    finally:
        for stale in sdir.glob(".source-tmp.gpkg*"):
            stale.unlink(missing_ok=True)
    meta = finish_set(name, "source.gpkg", layers=out_layers, bbox=bbox,
                      originalFile=os.path.basename(original_name or path.name))
    progress({"phase": "done", "percent": 100})
    nfeat = sum(layer["features"] for layer in out_layers)
    log(f"WROTE source.gpkg: {len(out_layers)} layer(s), {nfeat} features, "
        f"{meta['sourceBytes'] / 1024 ** 2:,.1f} MB, bbox {bbox}")
    return {"layers": out_layers, "bbox": bbox, "features": nfeat, "sourceBytes": meta["sourceBytes"]}


def run_provider(name: str, provider: str, bbox: list[float] | None, minzoom: int, maxzoom: int,
                 options: dict[str, Any], log: LogFn, stop: threading.Event | None = None,
                 progress: ProgressFn | None = None) -> dict[str, Any]:
    """The download/convert step of a vector job."""
    if provider == "borders":
        return download_borders(name, list(bbox or []), options.get("levels") or [0, 1], minzoom, maxzoom,
                                log, stop, progress)
    if provider == "protomaps":
        return download_basemap(name, list(bbox or []), minzoom, maxzoom, log, stop, progress)
    if provider == "import":
        return import_file(name, Path(options["source"]), maxzoom, log, stop, progress,
                           original_name=options.get("filename"))
    raise VectorError(f"unknown provider {provider!r}")
