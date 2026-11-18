"""Baked elevation colour layer: an imagery set rendered from the local DEMs.

A relief set is an ordinary imagery set (``data/imagery/<name>/{z}/{x}/{y}.webp``
+ ``imagery.json``), so nginx, the TileJSON, the ArcGIS MapServer, the viewers
and the Data library serve it like any other imagery. Pixels are a fixed
colour ramp of the height: 0 m blue ... 1500 m and above red; no-data and
everything outside the source area are transparent.

The build runs as its own process (``python -m app.relief build <name>``,
started by the job runner) with a process pool, so a country-scale bake can
run for hours without touching the web process:

1. max zoom: the area's tile range in META x META blocks; each worker warps
   the 1-degree source COGs into the block's Web-Mercator grid (windowed
   reads, one block in memory), colours it and writes the tiles;
2. lower zooms: averaged down from the four children, level by level.

Stop = SIGTERM the process group. Resume = run it again: finished blocks and
finished overview levels are listed in ``.blocks-done`` (keyed by the ramp,
range and zooms, so changing those restarts from scratch) and skipped.
``relief.json`` holds the parameters + last progress so the page can show a
partial set and offer Resume after a restart.
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import shutil
import signal
import sys
import time
import uuid
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import numpy as np

from .config import DEM_ROOT, IMAGERY_ROOT

PROVIDER = "dem-relief"
RELIEF_VERSION = 1           # bump when written pixels change (invalidates resume)
META = 8                     # metatile = META x META tiles
TILE = 256
MAX_ZOOM_LIMIT = 15          # 30 m DEM: z13 is ~19 m/px at the equator; beyond that is interpolation
WEBP_QUALITY = 90            # lossy WebP + exact alpha: smooth ramp, ~4x smaller than lossless
EST_TILE_BYTES = 14_000      # disk estimate per tile (measured on a desert/mountain mix, then rounded up)
PROGRESS_EVERY_S = 3.0
RELIEF_FILE = "relief.json"
DONE_FILE = ".blocks-done"
PROVIDER_MARKER = ".provider"
WEB_MERCATOR_R = 6378137.0 * math.pi
MERCATOR_MAX_LAT = 85.05112878

RANGE = (0.0, 1500.0)
# (height m, hex) - blue -> cyan -> green -> yellow -> orange -> red
RAMP: list[tuple[float, str]] = [
    (0, "#2b6cff"),
    (300, "#33d6ff"),
    (600, "#3ddc4a"),
    (900, "#f2e640"),
    (1200, "#ff8a2a"),
    (1500, "#e8302a"),
]
LABEL = "Elevation colour 0-1500 m (baked from local DEMs)"
ATTRIBUTION = "Elevation: Copernicus DEM GLO-30 (ESA) / FABDEM - colour relief rendered locally"
LICENSE = "Derived from the source DEM licence"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---- names, files -----------------------------------------------------------------

def valid_name(name: str) -> bool:
    return bool(name) and len(name) <= 64 and all(c.isalnum() or c in "_-" for c in name)


def set_dir(name: str) -> Path:
    return IMAGERY_ROOT / name


def read_state(name: str) -> dict[str, Any] | None:
    try:
        data = json.loads((set_dir(name) / RELIEF_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def write_state(name: str, state: dict[str, Any]) -> None:
    root = set_dir(name)
    root.mkdir(parents=True, exist_ok=True)
    tmp = root / f"{RELIEF_FILE}.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp, root / RELIEF_FILE)


def update_state(name: str, **fields: Any) -> dict[str, Any]:
    state = read_state(name) or {}
    state.update(fields)
    write_state(name, state)
    return state


def list_states() -> list[dict[str, Any]]:
    out = []
    for path in IMAGERY_ROOT.glob(f"*/{RELIEF_FILE}"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("name"):
            out.append(data)
    return sorted(out, key=lambda s: s.get("started") or "", reverse=True)


# ---- source DEMs -------------------------------------------------------------------

def dem_filename(provider: str, lat: int, lon: int) -> str:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    if provider == "fabdem":
        return f"{ns}{abs(lat):02d}{ew}{abs(lon):03d}_FABDEM_V1-2.tif"
    return f"Copernicus_DSM_COG_10_{ns}{abs(lat):02d}_00_{ew}{abs(lon):03d}_00_DEM.tif"


def source_files(provider: str, bbox: Iterable[float]) -> dict[tuple[int, int], str]:
    """{(lat, lon): path} of the 1-degree DEMs on disk that cover the bbox."""
    minlon, minlat, maxlon, maxlat = (float(v) for v in bbox)
    out = {}
    for lat in range(int(math.floor(minlat)), int(math.floor(maxlat - 1e-9)) + 1):
        for lon in range(int(math.floor(minlon)), int(math.floor(maxlon - 1e-9)) + 1):
            path = DEM_ROOT / dem_filename(provider, lat, lon)
            try:
                if path.stat().st_size > 0:
                    out[(lat, lon)] = str(path)
            except OSError:
                continue
    return out


# ---- tile maths -----------------------------------------------------------------------

def clamp_bbox(bbox: Iterable[float]) -> list[float]:
    minlon, minlat, maxlon, maxlat = (float(v) for v in bbox)
    return [max(-180.0, minlon), max(-MERCATOR_MAX_LAT, minlat),
            min(180.0, maxlon), min(MERCATOR_MAX_LAT, maxlat)]


def _lon_to_x(lon: float, z: int) -> int:
    n = 2 ** z
    return min(n - 1, max(0, int(math.floor((lon + 180.0) / 360.0 * n))))


def _lat_to_y(lat: float, z: int) -> int:
    n = 2 ** z
    r = math.radians(lat)
    y = (1.0 - math.log(math.tan(r) + 1.0 / math.cos(r)) / math.pi) / 2.0 * n
    return min(n - 1, max(0, int(math.floor(y))))


def tile_range(bbox: list[float], z: int) -> tuple[int, int, int, int]:
    minlon, minlat, maxlon, maxlat = clamp_bbox(bbox)
    return _lon_to_x(minlon, z), _lat_to_y(maxlat, z), _lon_to_x(maxlon, z), _lat_to_y(minlat, z)


def count_tiles(bbox: list[float], minzoom: int, maxzoom: int) -> dict[int, int]:
    out = {}
    for z in range(minzoom, maxzoom + 1):
        x0, y0, x1, y1 = tile_range(bbox, z)
        out[z] = (x1 - x0 + 1) * (y1 - y0 + 1)
    return out


def tile_bounds(z: int, x: int, y: int, nx: int = 1, ny: int = 1) -> tuple[float, float, float, float]:
    """EPSG:3857 bounds of the nx*ny tile block whose top-left tile is (x, y)."""
    size = 2 * WEB_MERCATOR_R / 2 ** z
    return (-WEB_MERCATOR_R + x * size, WEB_MERCATOR_R - (y + ny) * size,
            -WEB_MERCATOR_R + (x + nx) * size, WEB_MERCATOR_R - y * size)


def lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    lat = max(-MERCATOR_MAX_LAT, min(MERCATOR_MAX_LAT, lat))
    return (math.radians(lon) * 6378137.0,
            math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * 6378137.0)


def mercator_to_lonlat(mx: float, my: float) -> tuple[float, float]:
    return (mx / WEB_MERCATOR_R * 180.0,
            math.degrees(math.atan(math.sinh(my / WEB_MERCATOR_R * math.pi))))


def metatiles(rng: tuple[int, int, int, int]):
    """(x0, y0, nx, ny) blocks aligned on META, clipped to the tile range."""
    x0, y0, x1, y1 = rng
    for by in range(y0 // META * META, y1 + 1, META):
        for bx in range(x0 // META * META, x1 + 1, META):
            ax, ay = max(bx, x0), max(by, y0)
            ex, ey = min(bx + META - 1, x1), min(by + META - 1, y1)
            yield ax, ay, ex - ax + 1, ey - ay + 1


def estimate(bbox: list[float], minzoom: int, maxzoom: int) -> dict[str, Any]:
    per_zoom = count_tiles(bbox, minzoom, maxzoom)
    tiles = sum(per_zoom.values())
    return {"tiles": tiles, "bytes": tiles * EST_TILE_BYTES, "perZoom": per_zoom,
            "blocks": sum(1 for _ in metatiles(tile_range(bbox, maxzoom)))}


def default_maxzoom(area_maxzoom: int | None) -> int:
    try:
        z = int(area_maxzoom) if area_maxzoom is not None else 12
    except (TypeError, ValueError):
        z = 12
    return max(0, min(MAX_ZOOM_LIMIT, z))


# ---- colour ramp ----------------------------------------------------------------------

def _hex(c: str) -> tuple[int, int, int]:
    c = c.lstrip("#")
    return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)


def build_lut() -> np.ndarray:
    """(1501, 3) uint8: colour per whole metre over RANGE."""
    lo, hi = RANGE
    hs = np.arange(int(lo), int(hi) + 1, dtype=np.float32)
    xs = [h for h, _ in RAMP]
    cols = np.array([_hex(c) for _, c in RAMP], dtype=np.float32)
    return np.stack([np.interp(hs, xs, cols[:, i]) for i in range(3)], axis=-1).round().astype(np.uint8)


def colourize(heights: np.ndarray, lut: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """float heights (NaN = no data) -> (H, W, 3) uint8 rgb, (H, W) bool alpha."""
    valid = np.isfinite(heights)
    lo, hi = RANGE
    idx = np.clip(np.nan_to_num(heights, nan=lo), lo, hi) - lo
    rgb = lut[np.rint(idx).astype(np.int32)]
    return rgb, valid


def ramp_key() -> str:
    return f"v{RELIEF_VERSION}|{RANGE[0]:g}-{RANGE[1]:g}|" + ",".join(f"{h:g}{c}" for h, c in RAMP)


# ---- tile writing ---------------------------------------------------------------------

def _tile_path(root: Path, z: int, x: int, y: int) -> Path:
    return root / str(z) / str(x) / f"{y}.webp"


def write_tile(root: Path, z: int, x: int, y: int, rgb: np.ndarray, alpha: np.ndarray) -> int:
    """WebP (alpha where partly covered); an empty tile removes any old file."""
    from PIL import Image

    target = _tile_path(root, z, x, y)
    if not alpha.any():
        try:
            target.unlink()
        except OSError:
            pass
        return 0
    image = Image.fromarray(np.ascontiguousarray(rgb), "RGB")
    if not alpha.all():
        image.putalpha(Image.fromarray(np.where(alpha, 255, 0).astype(np.uint8), "L"))
    buffer = io.BytesIO()
    image.save(buffer, format="WEBP", quality=WEBP_QUALITY, method=4, exact=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.part")
    tmp.write_bytes(buffer.getvalue())
    os.chmod(tmp, 0o644)
    tmp.replace(target)
    return len(buffer.getvalue())


# ---- worker tasks (run in the process pool) -------------------------------------------

_LUT: np.ndarray | None = None


def _worker_init() -> None:
    global _LUT
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, signal.SIG_IGN)
    _LUT = build_lut()
    os.environ.setdefault("GDAL_CACHEMAX", "64")


def render_block(root: str, z: int, block: tuple[int, int, int, int], bbox: list[float],
                 sources: list[str]) -> tuple[int, int]:
    """Warp + colour + write one max-zoom block. Returns (tiles, bytes)."""
    import rasterio
    from rasterio.transform import from_bounds
    from rasterio.warp import Resampling, reproject

    lut = _LUT if _LUT is not None else build_lut()
    x, y, nx, ny = block
    w, h = nx * TILE, ny * TILE
    b = tile_bounds(z, x, y, nx, ny)
    transform = from_bounds(*b, w, h)
    heights = np.full((h, w), np.nan, dtype=np.float32)
    for path in sources:
        with rasterio.open(path) as src:
            nodata = src.nodata
            part = np.full((h, w), np.nan, dtype=np.float32)
            reproject(source=rasterio.band(src, 1), destination=part,
                      src_nodata=nodata, dst_transform=transform, dst_crs="EPSG:3857",
                      dst_nodata=np.nan, resampling=Resampling.bilinear)
        fill = np.isnan(heights) & np.isfinite(part)
        heights[fill] = part[fill]
    # clip to the source area: nothing outside the bbox is painted
    mx0, my0 = lonlat_to_mercator(bbox[0], bbox[1])
    mx1, my1 = lonlat_to_mercator(bbox[2], bbox[3])
    px = b[0] + (np.arange(w) + 0.5) * (b[2] - b[0]) / w
    py = b[3] - (np.arange(h) + 0.5) * (b[3] - b[1]) / h
    heights[:, (px < mx0) | (px > mx1)] = np.nan
    heights[(py < my0) | (py > my1), :] = np.nan
    rgb, alpha = colourize(heights, lut)
    tiles = size = 0
    root_p = Path(root)
    for i in range(nx):
        for j in range(ny):
            sl = (slice(j * TILE, (j + 1) * TILE), slice(i * TILE, (i + 1) * TILE))
            written = write_tile(root_p, z, x + i, y + j, rgb[sl], alpha[sl])
            if written:
                tiles += 1
                size += written
    return tiles, size


def render_overview_row(root: str, z: int, x0: int, x1: int, y: int) -> tuple[int, int]:
    """Average the z+1 children into tiles (x0..x1, y) of zoom z."""
    from PIL import Image

    root_p = Path(root)
    tiles = size = 0
    for x in range(x0, x1 + 1):
        canvas = None
        for dx in (0, 1):
            for dy in (0, 1):
                child = _tile_path(root_p, z + 1, 2 * x + dx, 2 * y + dy)
                if not child.is_file():
                    continue
                try:
                    with Image.open(child) as image:
                        if canvas is None:
                            canvas = Image.new("RGBA", (2 * TILE, 2 * TILE), (0, 0, 0, 0))
                        canvas.paste(image.convert("RGBA"), (dx * TILE, dy * TILE))
                except (OSError, ValueError):
                    continue
        if canvas is None:
            write_tile(root_p, z, x, y, np.zeros((TILE, TILE, 3), np.uint8), np.zeros((TILE, TILE), bool))
            continue
        arr = np.asarray(canvas, dtype=np.float32).reshape(TILE, 2, TILE, 2, 4)
        a = arr[..., 3] / 255.0
        weight = a.sum(axis=(1, 3))
        rgb = (arr[..., :3] * a[..., None]).sum(axis=(1, 3)) / np.maximum(weight, 1e-6)[..., None]
        rgb8 = np.clip(rgb + 0.5, 0, 255).astype(np.uint8)
        written = write_tile(root_p, z, x, y, rgb8, weight >= 0.5)
        if written:
            tiles += 1
            size += written
    return tiles, size


# ---- the build (main process of `python -m app.relief build`) ----------------------------

class Stopped(Exception):
    pass


def _emit(kind: str, **data: Any) -> None:
    """One line on stdout for the job runner: plain text or PROGRESS {json}."""
    if kind == "progress":
        print("PROGRESS " + json.dumps(data, separators=(",", ":")), flush=True)
    else:
        print(data.get("text", ""), flush=True)


def _say(text: str) -> None:
    _emit("log", text=text)


def build(name: str, workers: int = 2) -> dict[str, Any]:
    state = read_state(name)
    if not state:
        raise RuntimeError(f"no {RELIEF_FILE} for '{name}' (start it from the page or the API)")
    bbox = clamp_bbox(state["bbox"])
    minzoom, maxzoom = int(state["minzoom"]), int(state["maxzoom"])
    provider = state.get("demProvider") or "copernicus"
    root = set_dir(name)
    root.mkdir(parents=True, exist_ok=True)
    (root / PROVIDER_MARKER).write_text(PROVIDER, encoding="utf-8")

    stop = {"flag": False}

    def on_term(signum, _frame):
        stop["flag"] = True

    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    if hasattr(signal, "SIGBREAK"):   # Windows: the job runner stops the group with CTRL_BREAK
        signal.signal(signal.SIGBREAK, on_term)

    files = source_files(provider, bbox)
    if not files:
        raise RuntimeError(f"no source DEM files of '{state.get('area')}' ({provider}) are on disk in {DEM_ROOT}")
    per_zoom = count_tiles(bbox, minzoom, maxzoom)
    blocks = list(metatiles(tile_range(bbox, maxzoom)))
    key = f"{ramp_key()}|{provider}|{','.join(f'{v:.6f}' for v in bbox)}|z{minzoom}-{maxzoom}"
    done_path = root / DONE_FILE
    done: set[str] = set()
    if done_path.is_file():
        lines = done_path.read_text(encoding="utf-8").splitlines()
        if lines and lines[0] == key:
            done = set(lines[1:])
        else:
            _say("  parameters changed since the last run - starting from scratch")
    if not done:
        done_path.write_text(key + "\n", encoding="utf-8")

    def tag(block):
        return "b:" + "/".join(map(str, block))

    # progress units = tiles: max-zoom blocks count their tiles, overview levels their tile count
    total_units = sum(per_zoom.values())
    done_units = sum(nx * ny for (bx, by, nx, ny) in blocks if tag((bx, by, nx, ny)) in done)
    done_units += sum(per_zoom[z] for z in range(minzoom, maxzoom) if f"z:{z}" in done)
    # overview rows of a level that was stopped half-way: "o:z:y:x0:x1"
    for t in done:
        if t.startswith("o:"):
            _, z, _y, x0, x1 = t.split(":")
            if f"z:{z}" not in done:
                done_units += int(x1) - int(x0) + 1
    stats = {"tiles": 0, "bytes": 0}
    t0 = time.time()
    units_at_start = done_units
    last = 0.0

    def progress(stage: str, force: bool = False) -> None:
        nonlocal last
        now = time.time()
        if not force and now - last < PROGRESS_EVERY_S:
            return
        last = now
        elapsed = now - t0
        rate = (done_units - units_at_start) / elapsed if elapsed > 1 else 0.0
        eta = (total_units - done_units) / rate if rate > 0 else None
        pct = round(100.0 * done_units / total_units, 2) if total_units else 100.0
        data = {"stage": stage, "done": done_units, "total": total_units, "percent": pct,
                "rate": round(rate, 1), "eta": round(eta) if eta is not None else None,
                "written": stats["tiles"], "bytes": stats["bytes"]}
        _emit("progress", **data)
        try:
            update_state(name, progress=data, updated=_now())
        except OSError:
            pass

    resumed = done_units > 0
    _say(f"relief '{name}': area {state.get('area')} ({provider}), z{minzoom}-{maxzoom}, "
         f"{total_units} tile(s), {len(blocks)} block(s), {len(files)} DEM file(s), {workers} worker(s)"
         + (f" - resuming at {100.0 * done_units / total_units:.1f}%" if resumed else ""))
    update_state(name, status="building", error=None, updated=_now())

    def block_sources(block) -> list[str]:
        bx, by, nx, ny = block
        b = tile_bounds(maxzoom, bx, by, nx, ny)
        west, south = mercator_to_lonlat(b[0], b[1])
        east, north = mercator_to_lonlat(b[2], b[3])
        west, south = max(west, bbox[0]), max(south, bbox[1])
        east, north = min(east, bbox[2]), min(north, bbox[3])
        if west >= east or south >= north:
            return []
        out = []
        for lat in range(int(math.floor(south)), int(math.floor(north - 1e-9)) + 1):
            for lon in range(int(math.floor(west)), int(math.floor(east - 1e-9)) + 1):
                path = files.get((lat, lon))
                if path:
                    out.append(path)
        return out

    def mark(t: str) -> None:
        with done_path.open("a", encoding="utf-8") as fh:
            fh.write(t + "\n")

    def run_pool(tasks: list[tuple[Any, tuple, int, str]], stage: str) -> None:
        """tasks: (fn, args, units, done_tag-or-''). Bounded in-flight queue."""
        nonlocal done_units
        it = iter(tasks)
        errors: list[str] = []
        with ProcessPoolExecutor(max_workers=workers, initializer=_worker_init,
                                 max_tasks_per_child=200) as pool:
            inflight: dict[Any, tuple[int, str]] = {}

            def fill() -> None:
                while len(inflight) < workers * 3 and not stop["flag"]:
                    try:
                        fn, args, units, t = next(it)
                    except StopIteration:
                        return
                    inflight[pool.submit(fn, *args)] = (units, t)

            fill()
            while inflight:
                finished, _ = wait(list(inflight), timeout=1.0, return_when=FIRST_COMPLETED)
                for fut in finished:
                    units, t = inflight.pop(fut)
                    try:
                        tiles, size = fut.result()
                    except Exception as exc:  # noqa: BLE001
                        if stop["flag"]:
                            continue
                        errors.append(str(exc))
                        _say(f"  FAILED {t or stage}: {exc}")
                        if len(errors) > 20:
                            raise RuntimeError(f"too many failures, last: {exc}") from exc
                        continue
                    stats["tiles"] += tiles
                    stats["bytes"] += size
                    done_units += units
                    if t:
                        mark(t)
                if stop["flag"]:
                    for fut in inflight:
                        fut.cancel()
                    pool.shutdown(wait=False, cancel_futures=True)
                    raise Stopped()
                fill()
                progress(stage)
        if errors:
            raise RuntimeError(f"{len(errors)} task(s) failed in {stage}: {errors[0]} "
                               "(Resume retries them)")

    # 1. max zoom
    pending = [b for b in blocks if tag(b) not in done]
    if len(pending) < len(blocks):
        _say(f"  {len(blocks) - len(pending)} block(s) already built, kept")
    stage = f"z{maxzoom} blocks"
    # a block outside every DEM still runs (no sources): it writes nothing and clears stale tiles
    tasks = [(render_block, (str(root), maxzoom, block, bbox, block_sources(block)), block[2] * block[3], tag(block))
             for block in pending]
    progress(stage, force=True)
    try:
        run_pool(tasks, stage)
        # 2. overviews, one level at a time (each needs the level below)
        for z in range(maxzoom - 1, minzoom - 1, -1):
            if f"z:{z}" in done:
                continue
            stage = f"z{z} overviews"
            x0, y0, x1, y1 = tile_range(bbox, z)
            rows = []
            step = max(1, min(64, x1 - x0 + 1))
            for y in range(y0, y1 + 1):
                for xs in range(x0, x1 + 1, step):
                    xe = min(x1, xs + step - 1)
                    t = f"o:{z}:{y}:{xs}:{xe}"
                    if t not in done:
                        rows.append((render_overview_row, (str(root), z, xs, xe, y), xe - xs + 1, t))
            progress(stage, force=True)
            run_pool(rows, stage)
            mark(f"z:{z}")
            done.add(f"z:{z}")
    except Stopped:
        progress(stage, force=True)
        update_state(name, status="stopped", updated=_now())
        _say("  STOPPED - built tiles are kept; Resume continues from here")
        raise
    progress("done", force=True)

    tiles, size = count_set(root)
    meta = {
        "name": name, "kind": "imagery", "provider": PROVIDER, "relief": True,
        "label": LABEL, "license": LICENSE, "attribution": ATTRIBUTION,
        "bbox": bbox, "minzoom": minzoom, "maxzoom": maxzoom, "format": "webp",
        "tileSize": TILE, "scheme": "xyz", "crs": "EPSG:3857",
        "tiles": tiles, "bytes": size, "failed": 0, "updated": _now(),
        "source": {"area": state.get("area"), "demProvider": provider},
        "legend": {"unit": "m", "range": list(RANGE), "stops": [[h, c] for h, c in RAMP]},
    }
    tmp = root / f"imagery.json.{uuid.uuid4().hex}.tmp"
    tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    os.replace(tmp, root / "imagery.json")
    update_state(name, status="done", finished=_now(), tiles=tiles, bytes=size, updated=_now())
    _say(f"WROTE {tiles} relief tiles ({size / 1e6:.1f} MB) in {time.time() - t0:.0f} s -> {root}")
    return {"tiles": tiles, "bytes": size}


def count_set(root: Path) -> tuple[int, int]:
    tiles = size = 0
    for dirpath, _dirs, names in os.walk(root):
        for n in names:
            if n.endswith(".webp"):
                tiles += 1
                try:
                    size += os.stat(os.path.join(dirpath, n)).st_size
                except OSError:
                    pass
    return tiles, size


def disk_free(path: Path = IMAGERY_ROOT) -> int:
    try:
        return shutil.disk_usage(path).free
    except OSError:
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.relief")
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="build (or resume) a relief set from its relief.json")
    b.add_argument("name")
    b.add_argument("--workers", type=int, default=2)
    args = parser.parse_args(argv)
    if args.cmd == "build":
        try:
            build(args.name, workers=max(1, args.workers))
        except Stopped:
            return 3
        except Exception as exc:  # noqa: BLE001
            try:
                update_state(args.name, status="error", error=str(exc), updated=_now())
            except OSError:
                pass
            print(f"FATAL {exc}", flush=True)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
