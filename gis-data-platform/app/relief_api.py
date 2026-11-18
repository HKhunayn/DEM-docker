"""Elevation colour layer page (/relief/) and its API (data-platform).

The page picks a saved elevation area, bakes it into an imagery set with the
fixed 0-1500 m ramp (app/relief.py), shows progress, Stop / Resume, and the
ready-to-copy XYZ / TileJSON / ArcGIS MapServer links once it is done.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse
from pydantic import BaseModel, Field

from . import catalog, imagery, jobs, relief, settings
from .config import ROOT

router = APIRouter()
page_router = APIRouter()
RELIEF_PAGE = ROOT / "app" / "static" / "relief" / "index.html"
DISK_MARGIN = 1.2   # need the estimate + 20 % free before starting


@page_router.get("/relief", include_in_schema=False)
def relief_redirect() -> RedirectResponse:
    return RedirectResponse("/relief/")


@page_router.get("/relief/", include_in_schema=False)
@page_router.get("/relief/index.html", include_in_schema=False)
def relief_page() -> FileResponse:
    response = FileResponse(RELIEF_PAGE, media_type="text/html")
    response.headers["Cache-Control"] = "no-store"
    return response


def _public(request: Request) -> str:
    from .fetch_api import engine_public_url
    return engine_public_url(request)


def _links(public: str, name: str) -> dict[str, str]:
    return {
        "xyz": f"{public}/tiles/imagery-sets/{name}/{{z}}/{{x}}/{{y}}",
        "tilejson": f"{public}/tiles/imagery-sets/{name}.json",
        "mapserver": f"{public}/arcgis/rest/services/{name}/MapServer",
    }


def _elevation_areas() -> list[dict[str, Any]]:
    return [a for a in catalog.list_areas()
            if (a.get("kind") or "elevation") == "elevation" and a.get("name") and a.get("bbox")]


def _find_area(name: str) -> dict[str, Any]:
    area = next((a for a in _elevation_areas() if a["name"] == name), None)
    if area is None:
        raise HTTPException(status_code=404, detail=f"no saved elevation area '{name}'")
    return area


@router.get("/api/relief/info")
def relief_info() -> dict[str, Any]:
    """Areas to bake from (with the DEM files on disk), the ramp, the limits."""
    areas = []
    for a in _elevation_areas():
        provider = a.get("provider") or "copernicus"
        files = relief.source_files(provider, a["bbox"])
        areas.append({"name": a["name"], "bbox": a["bbox"], "provider": provider,
                      "maxzoom": a.get("maxzoom"), "defaultMaxzoom": relief.default_maxzoom(a.get("maxzoom")),
                      "demFiles": len(files)})
    return {"areas": areas, "range": list(relief.RANGE), "ramp": relief.RAMP,
            "maxZoomLimit": relief.MAX_ZOOM_LIMIT, "workers": int(settings.get("reliefWorkers")),
            "diskFree": relief.disk_free()}


@router.get("/api/relief/estimate")
def relief_estimate(area: str, maxzoom: int, minzoom: int = 0) -> dict[str, Any]:
    a = _find_area(area)
    if not (0 <= minzoom <= maxzoom <= relief.MAX_ZOOM_LIMIT):
        raise HTTPException(status_code=400, detail=f"zooms must satisfy 0 <= minzoom <= maxzoom <= "
                                                    f"{relief.MAX_ZOOM_LIMIT}")
    est = relief.estimate(relief.clamp_bbox(a["bbox"]), minzoom, maxzoom)
    free = relief.disk_free()
    est.update(diskFree=free, enoughDisk=free >= est["bytes"] * DISK_MARGIN)
    return est


def _set_row(state: dict[str, Any], public: str, running: dict[str, Any] | None) -> dict[str, Any]:
    name = state["name"]
    job = running if running and running.get("name") == name else jobs.relief_job_for(name)
    active = bool(job and job.get("state") in jobs.ACTIVE_STATES)
    status = state.get("status") or "stopped"
    if active:
        status = "building"
    elif status == "building":     # platform restarted mid-bake
        status = "stopped"
    progress = (job or {}).get("progress") if active else None
    progress = progress or state.get("progress")
    row = {
        "name": name, "area": state.get("area"), "bbox": state.get("bbox"),
        "minzoom": state.get("minzoom"), "maxzoom": state.get("maxzoom"),
        "status": status, "error": state.get("error") if status == "error" else None,
        "progress": progress, "started": state.get("started"), "finished": state.get("finished"),
        "tiles": state.get("tiles"), "bytes": state.get("bytes"),
        "job": {k: (job or {}).get(k) for k in ("id", "state", "elapsed", "error", "started")} if job else None,
    }
    if status == "done":
        row["links"] = _links(public, name)
    return row


@router.get("/api/relief/sets")
def relief_sets(request: Request) -> dict[str, Any]:
    public = _public(request)
    running = jobs.relief_job_running()
    return {"sets": [_set_row(s, public, running) for s in relief.list_states()],
            "running": running, "public": public}


@router.get("/api/relief/sets/{name}")
def relief_set(name: str, request: Request, tail: int = 30) -> dict[str, Any]:
    state = relief.read_state(name) if relief.valid_name(name) else None
    if not state:
        raise HTTPException(status_code=404, detail="relief set not found")
    row = _set_row(state, _public(request), jobs.relief_job_running())
    if row.get("job") and row["job"].get("id"):
        full = jobs.get_job(row["job"]["id"], tail=tail)
        row["log"] = (full or {}).get("log", [])
    return row


class ReliefStart(BaseModel):
    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    area: str | None = None          # required for a new set; ignored on resume
    minzoom: int = Field(default=0, ge=0, le=relief.MAX_ZOOM_LIMIT)
    maxzoom: int | None = Field(default=None, ge=0, le=relief.MAX_ZOOM_LIMIT)
    restart: bool = False            # discard the resume log and rebuild every tile


@router.post("/api/relief/jobs", status_code=202)
def start_relief(body: ReliefStart) -> dict[str, Any]:
    """New bake, or Resume when the set exists (its saved parameters win)."""
    name = body.name
    if jobs.relief_job_running():
        raise HTTPException(status_code=409, detail="a relief bake is already running; stop it first")
    existing = relief.read_state(name)
    other = imagery.set_provider(name)
    if other and other != relief.PROVIDER:
        raise HTTPException(status_code=409, detail=f"imagery set '{name}' already exists ({other}); "
                                                    "choose another name")
    if existing is None:
        if not body.area:
            raise HTTPException(status_code=400, detail="choose the source area")
        a = _find_area(body.area)
        provider = a.get("provider") or "copernicus"
        bbox = relief.clamp_bbox(a["bbox"])
        maxzoom = body.maxzoom if body.maxzoom is not None else relief.default_maxzoom(a.get("maxzoom"))
        if body.minzoom > maxzoom:
            raise HTTPException(status_code=400, detail="minzoom must be <= maxzoom")
        if not relief.source_files(provider, bbox):
            raise HTTPException(status_code=400, detail=f"none of the DEM files of '{a['name']}' are on disk "
                                                        "yet - download the area first")
        state = {"name": name, "area": a["name"], "demProvider": provider, "bbox": bbox,
                 "minzoom": body.minzoom, "maxzoom": maxzoom, "status": "queued",
                 "started": relief._now(), "range": list(relief.RANGE), "ramp": relief.RAMP}
    else:
        state = dict(existing)
        if state.get("status") == "done" and not body.restart:
            raise HTTPException(status_code=409, detail=f"'{name}' is already complete")
        state.update(status="queued", error=None)
    est = relief.estimate(state["bbox"], int(state["minzoom"]), int(state["maxzoom"]))
    have = relief.count_set(relief.set_dir(name))[1] if existing else 0
    need = max(0, est["bytes"] - have) * DISK_MARGIN
    free = relief.disk_free()
    if free < need:
        raise HTTPException(status_code=507, detail=f"not enough disk: about {need / 1e9:.1f} GB needed, "
                                                    f"{free / 1e9:.1f} GB free")
    relief.write_state(name, state)
    if body.restart:
        try:
            (relief.set_dir(name) / relief.DONE_FILE).unlink()
        except OSError:
            pass
    try:
        return jobs.start_relief_job(name, workers=int(settings.get("reliefWorkers")))
    except jobs.JobRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/relief/sets/{name}/stop")
def stop_relief(name: str) -> dict[str, Any]:
    running = jobs.relief_job_running()
    if not running or running.get("name") != name:
        raise HTTPException(status_code=409, detail=f"no bake of '{name}' is running")
    try:
        return jobs.cancel_job(running["id"])
    except (KeyError, jobs.JobNotRunningError) as exc:
        raise HTTPException(status_code=409, detail=str(exc))


@router.delete("/api/relief/sets/{name}")
def delete_relief(name: str) -> dict[str, Any]:
    running = jobs.relief_job_running()
    if running and running.get("name") == name:
        raise HTTPException(status_code=409, detail="stop the bake first")
    if not relief.valid_name(name) or relief.read_state(name) is None:
        raise HTTPException(status_code=404, detail="relief set not found")
    imagery.delete_set(name)
    return {"deleted": True}
