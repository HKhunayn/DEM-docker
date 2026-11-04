"""ENGINE: build vector sets into MVT tiles (Planetiler for GeoPackage
sources, explode for Protomaps .pmtiles extracts); one build at a time.
See docs/vector-contract.md.

Output: data/tiles/vector/<name>/<z>/<x>/<y>.pbf (gzip MVT) + build.json.
A build writes into data/tiles/vector/.staging-<name>-<ts>/ and swaps it in
with os.replace; the previous tiles go to the trash (app/cleanup.py). While a
set is queued/building/failed, build.json keeps the last good build under
``lastDone`` so the old tiles keep being served (vector_serve.served_build).

Internal API (engine:8787 only; nginx :5000 answers 403 for /api/vector/*):
  POST   /api/vector/jobs {name}   -> 202 {state: queued|started, position}
  GET    /api/vector/status        -> {current, queue, sets}
  DELETE /api/vector/{name}        -> cancel/dequeue, tiles -> trash
"""
from __future__ import annotations

import collections
import gzip
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from . import cleanup, settings, vectors

log = logging.getLogger(__name__)

# Bump when the generated tiles change for the same source (schema rules,
# minzoom rule, attributes): sets built by an older builder are rebuilt.
BUILDER_VERSION = 1
MAX_FIELDS = 24                    # string/number attributes kept per layer
NAME_FIELDS = ("name", "name_en", "name_ar", "iso", "level")   # always kept
FEATURES_PER_TILE = 2000           # density rule: average features per tile
WARN_TILE_BYTES = 500 * 1024       # gzip bytes; warning in build.json above
PLANETILER_MAXZOOM = 15            # Planetiler's hard limit
LOG_KEEP = 40
BORDER_MINZOOM = {"admin0": 0, "admin1": 3, "admin2": 6}
_LAYER_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$")
_GZIP_MAGIC = b"\x1f\x8b"


def planetiler_jar() -> Path:
    return Path(os.environ.get("PLANETILER_JAR", "/opt/planetiler/planetiler.jar"))


def java_bin() -> str | None:
    return shutil.which(os.environ.get("JAVA", "java"))


def planetiler_available() -> bool:
    return java_bin() is not None and planetiler_jar().is_file()


def planetiler_tool() -> str:
    return f"planetiler {os.environ.get('PLANETILER_VERSION', '').strip() or '?'}"


# ---- state ------------------------------------------------------------------

_LOCK = threading.RLock()
_WAKE = threading.Condition(_LOCK)
_QUEUE: list[str] = []
_CURRENT: dict[str, Any] | None = None     # {name, step, percent, started, t0, log}
_CANCEL: set[str] = set()
_PROC: subprocess.Popen | None = None
_WORKER: threading.Thread | None = None
_IDLE = threading.Event()
_IDLE.set()
_STOP = threading.Event()
_PERIODIC: threading.Thread | None = None


class BuildCancelled(Exception):
    pass


class BuildError(Exception):
    pass


def _now() -> str:
    return vectors.now_iso()


def _write_state(name: str, **fields: Any) -> dict[str, Any]:
    """build.json in the LIVE tiles dir for queued/building/error states,
    carrying the last good build (``lastDone``) so serving continues."""
    prev = vectors.read_build(name) or {}
    last = prev if prev.get("state") == "done" else prev.get("lastDone")
    data: dict[str, Any] = {"state": fields.pop("state"), "error": None, "builder": BUILDER_VERSION}
    data.update(fields)
    if isinstance(last, dict):
        data["lastDone"] = {k: v for k, v in last.items() if k != "lastDone"}
    vectors.write_json_atomic(vectors.tiles_dir(name) / "build.json", data)
    return data


def _log(line: str) -> None:
    with _LOCK:
        if _CURRENT is not None:
            _CURRENT["log"].append(line.rstrip()[:400])


def _log_lines() -> list[str]:
    with _LOCK:
        return list(_CURRENT["log"]) if _CURRENT is not None else []


def _progress(step: str | None = None, percent: float | None = None) -> None:
    with _LOCK:
        if _CURRENT is not None:
            if step is not None:
                _CURRENT["step"] = step
            if percent is not None:
                _CURRENT["percent"] = round(max(0.0, min(100.0, float(percent))), 1)


def _check_cancel(name: str) -> None:
    with _LOCK:
        if name in _CANCEL:
            raise BuildCancelled(name)


# ---- queue ------------------------------------------------------------------

def _validate_source(name: str) -> dict[str, Any]:
    """vector.json of a buildable set: LookupError (404) / ValueError (409)."""
    if not vectors.valid_name(name):
        raise LookupError(f"invalid vector set name {name!r}")
    meta = vectors.read_meta(name)
    if meta is None:
        raise LookupError(f"vector set {name!r} not found")
    if meta.get("state") != "downloaded":
        raise ValueError(f"vector set {name!r} is not downloaded (state {meta.get('state')!r})")
    path = vectors.source_path(meta)
    if path is None:
        raise ValueError(f"vector set {name!r}: source file {meta.get('source')!r} is missing")
    if meta.get("kind") == "basemap" and path.suffix != ".pmtiles":
        raise ValueError(f"vector set {name!r}: a basemap needs source.pmtiles")
    if meta.get("kind") in ("borders", "import") and path.suffix != ".gpkg":
        raise ValueError(f"vector set {name!r}: kind {meta.get('kind')!r} needs source.gpkg")
    return meta


def enqueue(name: str) -> dict[str, Any]:
    """Queue a build. {state: started|queued, position} (position 0 = runs now)."""
    _validate_source(name)
    with _LOCK:
        _CANCEL.discard(name)
        running = _CURRENT is not None and _CURRENT["name"] == name
        if name not in _QUEUE:
            _QUEUE.append(name)
            if not running:
                _write_state(name, state="queued", queued=_now())
        # a set that is building right now is built again afterwards (newer source)
        position = _QUEUE.index(name) + (1 if _CURRENT is not None else 0)
        _IDLE.clear()
        _ensure_worker()
        _WAKE.notify_all()
        return {"state": "started" if position == 0 else "queued", "position": position}


def needs_build(meta: dict[str, Any]) -> bool:
    """Downloaded set without a finished (or failed) build of this source."""
    if meta.get("state") != "downloaded" or not vectors.valid_name(meta.get("name", "")):
        return False
    sig = vectors.source_signature(meta)
    if sig is None:
        return False
    build = vectors.read_build(meta["name"]) or {}
    if build.get("state") in ("done", "error") and build.get("sourceSignature") == sig \
            and build.get("builder") == BUILDER_VERSION:
        return False      # done, or failed for this very source (retry = POST /api/vector/jobs)
    return True


def queue_pending() -> list[str]:
    """Queue every downloaded set whose tiles are missing/stale (start-up +
    periodic pickup, like autobuild). Returns the names queued now."""
    queued = []
    for meta in vectors.list_sets():
        name = meta["name"]
        with _LOCK:
            busy = name in _QUEUE or (_CURRENT is not None and _CURRENT["name"] == name)
        if busy or not needs_build(meta):
            continue
        try:
            enqueue(name)
            queued.append(name)
        except (LookupError, ValueError) as exc:
            log.warning("vector pickup %s: %s", name, exc)
    return queued


def clean_leftovers() -> bool:
    """Staging/work dirs a killed engine left behind (call while idle)."""
    try:
        entries = list(vectors.VECTOR_TILES_ROOT.iterdir())
    except OSError:
        return False
    moved = False
    for entry in entries:
        if entry.is_dir() and entry.name.startswith((".staging-", ".work-")):
            try:
                moved = cleanup.move_to_trash(entry, f"vector{entry.name}") or moved
            except OSError:
                pass
    if moved:
        cleanup.purge_async()
    return moved


def start(delay: float = 0.0, pickup: bool = True) -> None:
    """Engine start-up: clean leftovers, then queue pending sets (if pickup)."""
    _STOP.clear()

    def run() -> None:
        if delay and _STOP.wait(delay):
            return
        with _LOCK:
            idle = _CURRENT is None and not _QUEUE
        if idle:
            clean_leftovers()
        if pickup:
            queue_pending()

    threading.Thread(target=run, name="vector-pickup", daemon=True).start()


def start_periodic() -> None:
    """Re-check for downloaded-but-unbuilt sets while the automatic
    conversion setting is on (interval = autobuildIntervalS, read live)."""
    global _PERIODIC
    _STOP.clear()
    if _PERIODIC is not None and _PERIODIC.is_alive():
        return

    def loop() -> None:
        while True:
            try:
                interval = float(settings.get("autobuildIntervalS"))
            except Exception:  # noqa: BLE001
                interval = 60.0
            if _STOP.wait(max(5.0, interval) if interval > 0 else 60.0):
                return
            try:
                if interval > 0 and bool(settings.get("autobuild")):
                    queue_pending()
            except Exception:  # noqa: BLE001
                log.exception("vector periodic pickup failed")

    _PERIODIC = threading.Thread(target=loop, name="vector-periodic", daemon=True)
    _PERIODIC.start()


def _ensure_worker() -> None:
    global _WORKER
    if _WORKER is None:     # cleared under _LOCK by an exiting worker
        _WORKER = threading.Thread(target=_worker, name="vector-build", daemon=True)
        _WORKER.start()


def _worker() -> None:
    global _CURRENT, _WORKER
    while True:
        with _LOCK:
            if not _QUEUE:
                _CURRENT = None
                _IDLE.set()
                _WAKE.wait(timeout=30.0)
                if not _QUEUE:
                    _WORKER = None  # idle: the thread ends, enqueue() starts a new one
                    return
            name = _QUEUE.pop(0)
            _CANCEL.discard(name)
            _CURRENT = {"name": name, "step": "starting", "percent": 0.0, "t0": time.monotonic(),
                        "started": _now(), "log": collections.deque(maxlen=LOG_KEEP)}
        try:
            build(name)
        except Exception:  # noqa: BLE001 - never kill the worker
            log.exception("vector build %s crashed", name)
        finally:
            with _LOCK:
                _CANCEL.discard(name)
                _CURRENT = None
                if not _QUEUE:
                    _IDLE.set()


def wait_idle(timeout: float = 60.0) -> bool:
    """Tests/shutdown: wait until the queue is empty and nothing builds."""
    return _IDLE.wait(timeout)


def status() -> dict[str, Any]:
    with _LOCK:
        cur = None
        if _CURRENT is not None:
            cur = {"name": _CURRENT["name"], "step": _CURRENT["step"], "percent": _CURRENT["percent"],
                   "started": _CURRENT["started"],
                   "elapsed": round(time.monotonic() - _CURRENT["t0"], 1), "log": list(_CURRENT["log"])}
        queue = list(_QUEUE)
    sets = {}
    for meta in vectors.list_sets():
        build = vectors.read_build(meta["name"])
        if build is not None:
            sets[meta["name"]] = build
    return {"current": cur, "queue": queue, "sets": sets}


def cancel(name: str, wait: float = 30.0) -> bool:
    """Dequeue / stop a build of `name`; True when it was queued or running."""
    with _LOCK:
        found = name in _QUEUE
        while name in _QUEUE:
            _QUEUE.remove(name)
        running = _CURRENT is not None and _CURRENT["name"] == name
        if running:
            _CANCEL.add(name)
            _kill_proc()
    if running:
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            with _LOCK:
                if _CURRENT is None or _CURRENT["name"] != name:
                    break
            time.sleep(0.05)
    return found or running


def delete(name: str) -> dict[str, Any]:
    """Cancel/dequeue, then move the tiles dir to the trash."""
    if not vectors.valid_name(name):
        raise LookupError(f"invalid vector set name {name!r}")
    stopped = cancel(name)
    with _LOCK:
        moved = cleanup.move_to_trash(vectors.tiles_dir(name), f"vector-{name}")
    if moved:
        cleanup.purge_async()
    return {"deleted": True, "cancelled": stopped, "removedTiles": moved}


def _kill_proc() -> None:
    proc = _PROC
    if proc is not None and proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (OSError, AttributeError):
            proc.terminate()


def shutdown() -> None:
    _STOP.set()
    with _LOCK:
        _QUEUE.clear()
        if _CURRENT is not None:
            _CANCEL.add(_CURRENT["name"])
        _kill_proc()
        _WAKE.notify_all()


# ---- one build --------------------------------------------------------------

def build(name: str) -> dict[str, Any]:
    """Build `name` now (worker thread). Returns the resulting build state."""
    t0 = time.time()
    started = _now()
    try:
        meta = _validate_source(name)
    except (LookupError, ValueError) as exc:
        _log(f"ERROR {exc}")
        if vectors.read_meta(name) is None:
            return {"state": "error", "error": str(exc)}       # deleted meanwhile
        return _write_state(name, state="error", error=str(exc), started=started, finished=_now(),
                            log=_log_lines())
    signature = vectors.source_signature(meta)
    source = vectors.source_path(meta)
    assert source is not None
    basemap = meta.get("kind") == "basemap"
    tool = "pmtiles-explode" if basemap else planetiler_tool()
    _write_state(name, state="building", started=started, sourceSignature=signature, tool=tool)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    root = vectors.VECTOR_TILES_ROOT
    staging = root / f".staging-{name}-{stamp}"
    work = root / f".work-{name}-{stamp}"
    try:
        staging.mkdir(parents=True, exist_ok=False)
        if basemap:
            result = _explode_pmtiles(name, source, staging)
        else:
            work.mkdir(parents=True, exist_ok=True)
            result = _planetiler(name, meta, source, staging, work)
        _check_cancel(name)
        _progress("scan", 96)
        scan = scan_tiles(staging)
        _check_cancel(name)
        warnings = list(result.pop("warnings", [])) + scan.pop("warnings")
        if scan["tiles"] == 0:
            warnings.append("no tiles were written (empty source or nothing inside the bbox)")
        bounds = result.pop("bounds", None) or meta.get("bbox")
        done = {"state": "done", "started": started, "finished": _now(), "tool": tool,
                "builder": BUILDER_VERSION, **scan, **result, "bounds": bounds,
                "sourceSignature": signature, "error": None, "warnings": warnings,
                "seconds": round(time.time() - t0, 1)}
        done["log"] = _log_lines()[-15:]
        vectors.write_json_atomic(staging / "build.json", done)
        with _LOCK:      # a DELETE between here and the swap must win
            _check_cancel(name)
            final = vectors.tiles_dir(name)
            if final.exists():
                cleanup.move_to_trash(final, f"vector-{name}-old")
            os.replace(staging, final)
        cleanup.purge_async()
        _progress("done", 100)
        _log(f"done: {scan['tiles']} tiles, {scan['bytes']} bytes, largest {scan['maxTileBytes']} bytes")
        return done
    except BuildCancelled:
        _log("cancelled")
        return {"state": "cancelled"}
    except Exception as exc:  # noqa: BLE001
        msg = str(exc) or exc.__class__.__name__
        _log(f"ERROR {msg}")
        log.warning("vector build %s failed: %s", name, msg)
        if vectors.read_meta(name) is None:
            return {"state": "error", "error": msg}
        return _write_state(name, state="error", error=msg, started=started, finished=_now(),
                            sourceSignature=signature, tool=tool, log=_log_lines()[-15:])
    finally:
        moved = False
        for leftover in (staging, work):
            if leftover.exists():
                try:
                    moved = cleanup.move_to_trash(leftover, f"vector{leftover.name}") or moved
                except OSError:
                    shutil.rmtree(leftover, ignore_errors=True)
        if moved:
            cleanup.purge_async()


def scan_tiles(root: Path) -> dict[str, Any]:
    """Count tiles/bytes and the largest tile; make sure every tile is gzip
    and world-readable. {tiles, bytes, maxTileBytes, maxTile, zooms, warnings}."""
    tiles = total = biggest = big = 0
    biggest_at = None
    zooms: list[int] = []
    for zdir in sorted((p for p in root.iterdir() if p.is_dir() and p.name.isdigit()), key=lambda p: int(p.name)):
        zooms.append(int(zdir.name))
        for xdir in os.scandir(zdir):
            if not xdir.is_dir() or not xdir.name.isdigit():
                continue
            for entry in os.scandir(xdir.path):
                if not entry.name.endswith(".pbf"):
                    continue
                path = entry.path
                with open(path, "rb") as fh:
                    head = fh.read(2)
                if head != _GZIP_MAGIC:
                    with open(path, "rb") as fh:
                        raw = fh.read()
                    with open(path, "wb") as fh:
                        fh.write(gzip.compress(raw, 6, mtime=0))
                st = os.stat(path)
                if not st.st_mode & 0o004:
                    os.chmod(path, 0o644)
                tiles += 1
                total += st.st_size
                if st.st_size > WARN_TILE_BYTES:
                    big += 1
                if st.st_size > biggest:
                    biggest, biggest_at = st.st_size, f"{zdir.name}/{xdir.name}/{entry.name[:-4]}"
    for dirpath, dirnames, _files in os.walk(root):
        for d in dirnames:
            p = os.path.join(dirpath, d)
            if os.stat(p).st_mode & 0o005 != 0o005:
                os.chmod(p, 0o755)
    os.chmod(root, 0o755)
    warnings = []
    if big:
        warnings.append(f"{big} tile(s) larger than {WARN_TILE_BYTES // 1024} KB gzip "
                        f"(largest {biggest // 1024} KB at {biggest_at}): slow to draw; "
                        "consider a higher layer minzoom or fewer attributes")
    return {"tiles": tiles, "bytes": total, "maxTileBytes": biggest, "maxTile": biggest_at,
            "zooms": zooms, "warnings": warnings}


# ---- basemap: explode a .pmtiles extract -----------------------------------

def _enum_is(value: Any, member: Any) -> bool:
    return value == member or value == getattr(member, "value", object())


def _explode_pmtiles(name: str, source: Path, out: Path) -> dict[str, Any]:
    from pmtiles.reader import MmapSource, Reader, all_tiles
    from pmtiles.tile import Compression, TileType

    _progress("explode", 0)
    with open(source, "rb") as fh:
        reader = Reader(MmapSource(fh))
        header = reader.header()
        if not _enum_is(header.get("tile_type"), TileType.MVT):
            raise BuildError(f"{source.name}: not a vector (MVT) archive (tile type {header.get('tile_type')})")
        compression = header.get("tile_compression")
        if _enum_is(compression, Compression.GZIP):
            recompress = False
        elif _enum_is(compression, Compression.NONE) or _enum_is(compression, Compression.UNKNOWN):
            recompress = True
        else:
            raise BuildError(f"{source.name}: unsupported tile compression {compression}")
        try:
            metadata = reader.metadata() or {}
        except Exception:  # noqa: BLE001
            metadata = {}
        total = int(header.get("addressed_tiles_count") or 0) or None
        _log(f"explode {source.name}: {total or '?'} tiles, z{header.get('min_zoom')}-{header.get('max_zoom')}, "
             f"compression {getattr(compression, 'name', compression)}")
        made: set[tuple[int, int]] = set()
        n = 0
        last = time.monotonic()
        for (z, x, y), data in all_tiles(reader.get_bytes):
            if (z, x) not in made:
                (out / str(z) / str(x)).mkdir(parents=True, exist_ok=True)
                made.add((z, x))
            if recompress or data[:2] != _GZIP_MAGIC:
                data = gzip.compress(data, 6, mtime=0)
            with open(out / str(z) / str(x) / f"{y}.pbf", "wb") as fh_out:
                fh_out.write(data)
            n += 1
            if n % 2048 == 0 or time.monotonic() - last > 2:
                last = time.monotonic()
                _check_cancel(name)
                if total:
                    _progress("explode", 95.0 * n / total)
        _log(f"exploded {n} tiles")
    layers = metadata.get("vector_layers")
    if not isinstance(layers, list):
        try:
            layers = json.loads(metadata.get("json", "{}")).get("vector_layers", [])
        except (AttributeError, TypeError, ValueError):
            layers = []
    bounds = None
    try:
        bounds = [header["min_lon_e7"] / 1e7, header["min_lat_e7"] / 1e7,
                  header["max_lon_e7"] / 1e7, header["max_lat_e7"] / 1e7]
    except (KeyError, TypeError):
        pass
    return {"minzoom": int(header.get("min_zoom", 0)), "maxzoom": int(header.get("max_zoom", 0)),
            "bounds": bounds, "vector_layers": [_clean_layer(v) for v in layers if isinstance(v, dict)],
            "warnings": []}


def _clean_layer(layer: dict[str, Any]) -> dict[str, Any]:
    out = {"id": str(layer.get("id")), "fields": layer.get("fields") if isinstance(layer.get("fields"), dict) else {}}
    for key in ("minzoom", "maxzoom", "description", "geometry_type"):
        if key in layer:
            out[key] = layer[key]
    return out


# ---- borders / import: Planetiler -------------------------------------------

_GEOM_KIND = {"POINT": "point", "MULTIPOINT": "point", "LINESTRING": "line", "MULTILINESTRING": "line",
              "POLYGON": "polygon", "MULTIPOLYGON": "polygon", "CURVEPOLYGON": "polygon",
              "MULTISURFACE": "polygon", "COMPOUNDCURVE": "line", "MULTICURVE": "line", "CIRCULARSTRING": "line"}


def _field_type(decl: str) -> str | None:
    d = (decl or "").upper()
    if d.startswith("BOOL"):
        return "Boolean"
    if any(t in d for t in ("INT", "REAL", "DOUBLE", "FLOAT", "NUMERIC", "DECIMAL")):
        return "Number"
    if d.startswith("TEXT") or "CHAR" in d or d in ("DATE", "DATETIME", ""):
        return "String"
    return None     # BLOB / geometry


def inspect_gpkg(path: Path) -> dict[str, dict[str, Any]]:
    """{table: {geometry, features, fields{name: type}, bbox}} straight from
    the GeoPackage's SQLite tables (no GDAL needed)."""
    out: dict[str, dict[str, Any]] = {}
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        cols = {r[0]: (r[1], (r[2] or "").upper())
                for r in con.execute("SELECT table_name, column_name, geometry_type_name FROM gpkg_geometry_columns")}
        rows = con.execute("SELECT table_name, min_x, min_y, max_x, max_y FROM gpkg_contents "
                           "WHERE data_type = 'features'").fetchall()
        for table, minx, miny, maxx, maxy in rows:
            if table not in cols:
                continue
            geom_col, geom_type = cols[table]
            quoted = '"' + table.replace('"', '""') + '"'
            fields: dict[str, str] = {}
            for _cid, col, decl, _nn, _default, pk in con.execute(f"PRAGMA table_info({quoted})"):
                if pk or col == geom_col:
                    continue
                ftype = _field_type(decl)
                if ftype:
                    fields[col] = ftype
            count = con.execute(f"SELECT COUNT(*) FROM {quoted}").fetchone()[0]
            bbox = None
            if None not in (minx, miny, maxx, maxy):
                bbox = [float(minx), float(miny), float(maxx), float(maxy)]
            else:
                rtree = '"' + f"rtree_{table}_{geom_col}".replace('"', '""') + '"'
                try:
                    r = con.execute(f"SELECT min(minx), min(miny), max(maxx), max(maxy) FROM {rtree}").fetchone()
                    if r and None not in r:
                        bbox = [float(v) for v in r]
                except sqlite3.Error:
                    pass
            out[table] = {"geometry": _GEOM_KIND.get(geom_type, "any"), "features": int(count),
                          "fields": fields, "bbox": bbox}
    finally:
        con.close()
    return out


def _lat_to_y(lat: float, z: int) -> int:
    lat = max(-85.0511, min(85.0511, lat))
    r = math.radians(lat)
    n = 2 ** z
    return min(n - 1, max(0, int((1 - math.log(math.tan(r) + 1 / math.cos(r)) / math.pi) / 2 * n)))


def _lon_to_x(lon: float, z: int) -> int:
    n = 2 ** z
    return min(n - 1, max(0, int((lon + 180.0) / 360.0 * n)))


def tiles_covering(bbox: list[float], z: int) -> int:
    w, s, e, n = bbox
    return (_lon_to_x(e, z) - _lon_to_x(w, z) + 1) * (_lat_to_y(s, z) - _lat_to_y(n, z) + 1)


def density_minzoom(features: int, bbox: list[float] | None, maxzoom: int,
                    limit: int = FEATURES_PER_TILE) -> int:
    """Lowest zoom whose average features per covered tile is <= limit
    (never above maxzoom). Planetiler keeps every feature, so this is the
    only thinning for dense layers."""
    if features <= limit or not bbox:
        return 0
    for z in range(0, maxzoom + 1):
        if features / max(1, tiles_covering(bbox, z)) <= limit:
            return z
    return maxzoom


def _pick_fields(fields: dict[str, str], label: str | None) -> dict[str, str]:
    keep = [f for f in NAME_FIELDS if f in fields]
    if label and label in fields and label not in keep:
        keep.append(label)
    for f in fields:
        if len(keep) >= MAX_FIELDS:
            break
        if f not in keep and "${" not in f and f.isprintable():
            keep.append(f)
    return {f: fields[f] for f in keep}


def plan_layers(meta: dict[str, Any], tables: dict[str, dict[str, Any]],
                maxzoom: int) -> tuple[list[dict[str, Any]], list[str]]:
    """Output layers [{id, table, geometry, minzoom, fields, label_of?}] + warnings."""
    warnings: list[str] = []
    kind = meta.get("kind")
    declared = meta.get("layers") if isinstance(meta.get("layers"), list) else None
    if not declared:
        declared = [{"id": t} for t in tables]
    plans: list[dict[str, Any]] = []
    for layer in declared:
        if not isinstance(layer, dict):
            continue
        lid = str(layer.get("id") or "")
        table = str(layer.get("table") or lid)
        if not _LAYER_ID.match(lid) or table not in tables:
            warnings.append(f"layer {lid!r}: no table {table!r} in the GeoPackage - skipped")
            continue
        info = tables[table]
        geometry = layer.get("geometry") if layer.get("geometry") in ("point", "line", "polygon") else info["geometry"]
        hint = layer.get("minzoom")
        hint = int(hint) if isinstance(hint, (int, float)) else None
        if kind == "borders":
            minzoom = hint if hint is not None else BORDER_MINZOOM.get(lid, 0)
        else:
            dens = density_minzoom(info["features"], info["bbox"] or meta.get("bbox"), maxzoom)
            minzoom = max(hint or 0, dens)
            if dens > (hint or 0):
                warnings.append(f"layer {lid}: {info['features']} features -> shown from z{dens} "
                                f"(<= {FEATURES_PER_TILE} features per tile)")
        minzoom = max(0, min(minzoom, maxzoom))
        label = layer.get("label") if isinstance(layer.get("label"), str) else None
        fields = _pick_fields(info["fields"], label)
        plans.append({"id": lid, "table": table, "geometry": geometry, "minzoom": minzoom, "fields": fields})
        if geometry == "polygon":
            names = {f: t for f, t in fields.items() if f in NAME_FIELDS or f == label}
            if names:
                plans.append({"id": f"{lid}_label", "table": table, "geometry": "polygon_point_on_surface",
                              "minzoom": minzoom, "fields": names, "label_of": lid})
    return plans, warnings


def planetiler_schema(meta: dict[str, Any], source: Path, plans: list[dict[str, Any]]) -> dict[str, Any]:
    """Planetiler generate-custom schema (written as JSON = valid YAML 1.2)."""
    layers = []
    for p in plans:
        feature: dict[str, Any] = {"source": "src", "geometry": p["geometry"],
                                   "include_when": {"${feature.source_layer}": p["table"]},
                                   "attributes": [{"key": f} for f in p["fields"]]}
        if p["minzoom"] > 0:
            feature["min_zoom"] = p["minzoom"]
        layers.append({"id": p["id"], "features": [feature]})
    return {"schema_name": str(meta.get("label") or meta.get("name")),
            "attribution": str(meta.get("attribution") or ""),
            "sources": {"src": {"type": "geopackage", "local_path": str(source)}},
            "layers": layers}


_PT_TAG = re.compile(r"\[([A-Za-z0-9_:-]+)\]")
_PT_PCT = re.compile(r"(\d{1,3})%")


def _planetiler(name: str, meta: dict[str, Any], source: Path, out: Path, work: Path) -> dict[str, Any]:
    global _PROC
    if not planetiler_available():
        raise BuildError("Planetiler is not installed in this engine image (java + PLANETILER_JAR)")
    maxzoom = int(meta.get("maxzoom") or (13 if meta.get("kind") == "borders" else 14))
    warnings: list[str] = []
    if maxzoom > PLANETILER_MAXZOOM:
        warnings.append(f"maxzoom {maxzoom} -> {PLANETILER_MAXZOOM} (Planetiler limit; clients over-zoom)")
        maxzoom = PLANETILER_MAXZOOM
    _progress("inspect", 1)
    tables = inspect_gpkg(source)
    plans, plan_warnings = plan_layers(meta, tables, maxzoom)
    warnings += plan_warnings
    if not plans:
        raise BuildError("no usable layers in source.gpkg")
    schema = work / "schema.yml"
    schema.write_text(json.dumps(planetiler_schema(meta, source, plans), indent=1, ensure_ascii=False),
                      encoding="utf-8")
    mem_gb = float(settings.get("vectorBuildMemGB"))
    cmd = [java_bin() or "java", f"-Xmx{max(256, int(mem_gb * 1024))}m", "-jar", str(planetiler_jar()),
           "generate-custom", f"--schema={schema}", f"--output={out}", "--format=files",
           "--minzoom=0", f"--maxzoom={maxzoom}", "--force", f"--tmpdir={work / 'tmp'}"]
    workers = int(settings.get("buildWorkers") or 0)
    if workers > 0:
        cmd.append(f"--threads={workers}")
    _log("$ " + " ".join(cmd))
    _progress("planetiler", 2)
    idle_limit = float(settings.get("jobIdleTimeoutS"))
    proc = subprocess.Popen(cmd, cwd=work, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace", start_new_session=True)
    with _LOCK:
        _PROC = proc
        cancelled = name in _CANCEL
    if cancelled:
        _kill_proc()
    last_out = [time.monotonic()]

    def watchdog() -> None:
        while proc.poll() is None:
            if time.monotonic() - last_out[0] > idle_limit:
                _log(f"ERROR no output for {idle_limit:.0f} s - stopping Planetiler")
                _kill_proc()
                return
            time.sleep(1.0)

    threading.Thread(target=watchdog, name="vector-watchdog", daemon=True).start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            last_out[0] = time.monotonic()
            line = line.rstrip()
            if not line:
                continue
            _log(line)
            tag = _PT_TAG.search(line)
            pct = _PT_PCT.search(line)
            if tag:
                t = tag.group(1)
                p = float(pct.group(1)) if pct else None
                if t == "src":
                    _progress("read", 2 + 0.38 * (p or 0))
                elif t.startswith("sort"):
                    _progress("sort", 45)
                elif t == "archive":
                    _progress("tiles", 50 + 0.45 * (p if p is not None else 0))
        rc = proc.wait()
    finally:
        with _LOCK:
            _PROC = None
    _check_cancel(name)
    if rc != 0:
        tail = [ln for ln in _log_lines() if " ERR" in ln or "Exception" in ln or "ERROR" in ln][-3:]
        raise BuildError(f"Planetiler exited with code {rc}" + (": " + " | ".join(tail) if tail else ""))
    (out / "metadata.json").unlink(missing_ok=True)   # Planetiler's own; build.json is ours
    vector_layers = [{"id": p["id"], "fields": p["fields"], "minzoom": p["minzoom"], "maxzoom": maxzoom,
                      "geometry_type": "point" if p.get("label_of") else p["geometry"]} for p in plans]
    return {"minzoom": min(p["minzoom"] for p in plans), "maxzoom": maxzoom, "vector_layers": vector_layers,
            "warnings": warnings}


# ---- internal HTTP API (engine:8787 only) ------------------------------------

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}


class VectorJob(BaseModel):
    name: str


@router.post("/api/vector/jobs", status_code=202)
def post_job(body: VectorJob) -> dict[str, Any]:
    try:
        return enqueue(body.name)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.get("/api/vector/status")
def get_status() -> JSONResponse:
    from .main import _finite
    return JSONResponse(_finite(status()), headers=_NO_STORE)


@router.delete("/api/vector/{name}")
def delete_set(name: str) -> dict[str, Any]:
    try:
        return delete(name)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
