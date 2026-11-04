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
