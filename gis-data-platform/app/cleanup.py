"""Deleting data from the volume (data library "Delete").

Big trees (an ArcGIS service or the published WebP set of a country is
hundreds of thousands of files) are first RENAMED into ``data/.trash/``
(atomic and instant on the same filesystem: nginx stops serving them at
once), then removed by one background thread. Either app (engine or
data-platform) can purge the trash; a purge interrupted by a restart is
resumed on the next start (``purge_async()`` at start-up).

Which app deletes what:
- engine        the area's ArcGIS service (tiles/arcgis/rest/services/<name>)
                and the published WebP set when the area owns it
                (DELETE engine:8787/api/conversion/<name>)
- data-platform the area's source DEMs no other saved area needs, its job
                records; when the engine is down it also does the engine's
                part (nothing can be building then)
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .config import DATA_ROOT, TILE_ROOT

log = logging.getLogger(__name__)

TRASH_ROOT = DATA_ROOT / ".trash"
_ROUND = 4

_LOCK = threading.Lock()
_THREAD: threading.Thread | None = None
_STATE: dict[str, Any] = {"running": False, "removedFiles": 0, "removedBytes": 0, "current": None,
                          "started": None, "finished": None, "error": None}


def _same_bbox(a: Any, b: Any) -> bool:
    if not (isinstance(a, (list, tuple)) and isinstance(b, (list, tuple)) and len(a) == 4 and len(b) == 4):
        return False
    try:
        return [round(float(v), _ROUND) for v in a] == [round(float(v), _ROUND) for v in b]
    except (TypeError, ValueError):
        return False


def move_to_trash(path: Path, label: str) -> bool:
    """Rename `path` into the trash (instant); False when it does not exist."""
    if not path.exists() and not path.is_symlink():
        return False
    TRASH_ROOT.mkdir(parents=True, exist_ok=True)
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in label)[:80]
    target = TRASH_ROOT / f"{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}-{safe}"
    os.replace(path, target)
    return True


def _remove_tree(root: Path) -> None:
    """rmtree that counts what it frees (progress for the library page)."""
    if root.is_file() or root.is_symlink():
        try:
            size = root.lstat().st_size
            root.unlink()
            with _LOCK:
                _STATE["removedFiles"] += 1
                _STATE["removedBytes"] += size
        except OSError:
            pass
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        n = b = 0
        for name in filenames:
            p = os.path.join(dirpath, name)
            try:
                size = os.lstat(p).st_size
                os.unlink(p)
                n += 1
                b += size
            except OSError:
                pass
        for name in dirnames:
            try:
                os.rmdir(os.path.join(dirpath, name))
            except OSError:
                pass
        if n:
            with _LOCK:
                _STATE["removedFiles"] += n
                _STATE["removedBytes"] += b
    shutil.rmtree(root, ignore_errors=True)


def _purge() -> None:
    try:
        while True:
            try:
                entries = sorted(p for p in TRASH_ROOT.iterdir())
            except OSError:
                entries = []
            if not entries:
                break
            for entry in entries:
                with _LOCK:
                    _STATE["current"] = entry.name
                _remove_tree(entry)
                if entry.exists():      # another process purges it too / not removable
                    time.sleep(0.5)
                    if entry.exists():
                        log.warning("could not remove %s from the trash", entry)
                        return
    except Exception as exc:  # noqa: BLE001
        log.exception("trash purge failed")
        with _LOCK:
            _STATE["error"] = str(exc)
    finally:
        with _LOCK:
            _STATE.update(running=False, current=None, finished=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))


def purge_async() -> bool:
    """Empty the trash in a background thread (one at a time)."""
    global _THREAD
    with _LOCK:
        if _THREAD is not None and _THREAD.is_alive():
            return False
        if not TRASH_ROOT.is_dir():
            return False
        _STATE.update(running=True, removedFiles=0, removedBytes=0, current=None, error=None,
                      started=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), finished=None)
        _THREAD = threading.Thread(target=_purge, name="trash-purge", daemon=True)
        _THREAD.start()
    return True


def trash_status() -> dict[str, Any]:
    """What is still in the trash (any process) + this process's purge progress."""
    try:
        pending = sorted(p.name for p in TRASH_ROOT.iterdir())
    except OSError:
        pending = []
    with _LOCK:
        state = dict(_STATE)
    state["pending"] = pending
    state["busy"] = bool(pending) or state["running"]
    return state


def _published_current() -> dict[str, Any] | None:
    try:
        data = json.loads((TILE_ROOT / "published" / "current.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def owns_published(bbox: Any) -> bool:
    current = _published_current()
    return bool(current) and _same_bbox(current.get("bounds"), bbox)


def delete_elevation_outputs(name: str, bbox: Any) -> dict[str, Any]:
    """Move the area's ArcGIS service and (when it owns it) the published
    WebP set into the trash. current.json goes FIRST so terrain.json never
    points at a version that is being removed."""
    out: dict[str, Any] = {"arcgis": False, "published": None}
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise ValueError(f"invalid area name {name!r}")
    services = TILE_ROOT / "arcgis" / "rest" / "services"
    out["arcgis"] = move_to_trash(services / name, f"arcgis-{name}")
    current = _published_current()
    if current and _same_bbox(current.get("bounds"), bbox):
        version = str(current.get("version") or "")
        try:
            (TILE_ROOT / "published" / "current.json").unlink()
        except OSError:
            pass
        if version and "/" not in version and version not in (".", ".."):
            move_to_trash(TILE_ROOT / "published" / version, f"published-{version}")
        out["published"] = version or True
    return out
