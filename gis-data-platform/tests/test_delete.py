"""Data library deletes: an area with everything it owns, forgetting missing
source DEMs, the job history and imagery sets."""
from __future__ import annotations

import json
import sys
import time

from .test_library import BBOX, FAR, add_area, lib, write_lerc  # noqa: F401  (fixture)

NEAR = [46.95, 24.60, 47.10, 24.80]   # shares the N24E046 DEM cell with BBOX


def dem(lib, fname, size=10):
    p = lib["dem"] / fname
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)
    return p


def publish(lib, bbox, version="20260101T000000-abcdef12"):
    root = lib["tiles"] / "published"
    (root / version / "terrain" / "0" / "0").mkdir(parents=True, exist_ok=True)
    (root / version / "terrain" / "0" / "0" / "0.webp").write_bytes(b"w")
    (root / version / "meta.json").write_text("{}", encoding="utf-8")
    (root / "current.json").write_text(json.dumps({"version": version, "bounds": bbox, "revision": 3}),
                                       encoding="utf-8")
    return root / version


def wait_trash(timeout=10.0):
    cleanup = sys.modules["app.cleanup"]
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not cleanup.trash_status()["busy"]:
            return True
        cleanup.purge_async()
        time.sleep(0.05)
    return False


def _cop(lat, lon):
    return f"Copernicus_DSM_COG_10_N{lat:02d}_00_E{lon:03d}_00_DEM.tif"


def test_delete_area_removes_everything_it_owns(lib):
    add_area(lib, "big", BBOX)
    add_area(lib, "near", NEAR)
    write_lerc(lib, "big")
    write_lerc(lib, "near", bbox=NEAR)
    shared = dem(lib, _cop(24, 46))                 # BBOX and NEAR both need it
    only_near = dem(lib, _cop(24, 47))
    version_dir = publish(lib, BBOX)
    r = lib["platform"].delete("/api/library/big")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["removed"]["arcgis"] is True
    assert body["removed"]["published"]
    assert body["removed"]["demFiles"] == 0 and body["removed"]["demKept"] == 1
    names = [a["name"] for a in lib["catalog"].list_areas()]
    assert names == ["near"]
    svc = lib["tiles"] / "arcgis" / "rest" / "services"
    assert not (svc / "big").exists() and (svc / "near").is_dir()
    assert not (lib["tiles"] / "published" / "current.json").exists()
    assert wait_trash()
    assert not version_dir.exists()
    assert shared.exists() and only_near.exists()
    # deleting the last user of the cells removes the DEMs too
    r = lib["platform"].delete("/api/library/near")
    assert r.status_code == 200, r.text
    assert r.json()["removed"]["demFiles"] == 2
    assert wait_trash()
    assert not shared.exists() and not only_near.exists()
    assert lib["platform"].get("/api/library").json()["areas"] == []


def test_delete_keeps_a_published_set_of_another_area(lib):
    add_area(lib, "a", BBOX)
    add_area(lib, "far", FAR)
    publish(lib, FAR)
    assert lib["platform"].delete("/api/library/a").status_code == 200
    assert (lib["tiles"] / "published" / "current.json").is_file()


def test_delete_with_the_engine_down(lib):
    add_area(lib, "a", BBOX)
    write_lerc(lib, "a")
    lib["state"]["up"] = False
    r = lib["platform"].delete("/api/library/a")
    assert r.status_code == 200, r.text
    assert "engine not running" in r.json()["engine"]
    assert not (lib["tiles"] / "arcgis" / "rest" / "services" / "a").exists()
    assert lib["catalog"].list_areas() == []


def test_delete_refused_while_the_engine_builds_it(lib, monkeypatch):
    add_area(lib, "a", BBOX)
    jobs = lib["jobs"]
    monkeypatch.setattr(jobs, "current_job", lambda tail=0: {"name": "a", "state": "running", "step": "build",
                                                             "mode": "lerc", "kind": "elevation"})
    r = lib["platform"].delete("/api/library/a")
    assert r.status_code == 409
    assert [a["name"] for a in lib["catalog"].list_areas()] == ["a"]


def test_delete_unknown_area(lib):
    assert lib["platform"].delete("/api/library/nope").status_code == 404


def test_forget_and_restore_missing_dems(lib):
    add_area(lib, "a", NEAR)            # needs N24E046 + N24E047
    dem(lib, _cop(24, 46))
    src = lambda: next(a for a in lib["platform"].get("/api/library").json()["areas"] if a["name"] == "a")["sources"]
    assert src()["downloadable"] == 1
    r = lib["platform"].post("/api/library/a/missing", json={"ignore": True})
    assert r.status_code == 200, r.text
    s = src()
    assert s["downloadable"] == 0 and s["ignored"] == 1
    assert lib["platform"].post("/api/library/a/download").status_code == 409
    assert lib["platform"].post("/api/library/a/missing", json={"ignore": True}).status_code == 409
    assert lib["platform"].post("/api/library/a/missing", json={"ignore": False}).status_code == 200
    assert src()["downloadable"] == 1 and src()["ignored"] == 0


def _fake_job(jobs, name, state):
    import threading
    from collections import deque
    job = jobs._new_job("imagery", name, "x", [0, 0, 1, 1], 0, 1, None, ("download",))
    job.update(state=state, finished=None if state == "running" else "2026-01-01T00:00:00Z", log=deque())
    job["_stop"] = threading.Event()
    with jobs._LOCK:
        jobs._register(job)
    jobs._persist(job)
    return job["id"]


def test_job_history_delete_and_clear(lib):
    jobs = lib["jobs"]
    done = _fake_job(jobs, "one", "done")
    err = _fake_job(jobs, "two", "error")
    run = _fake_job(jobs, "three", "running")
    c = lib["platform"]
    assert c.delete(f"/api/jobs/{run}").status_code == 409
    assert c.delete(f"/api/jobs/{done}").status_code == 200
    assert not (jobs.JOBS_ROOT / f"{done}.json").exists()
    assert c.delete(f"/api/jobs/{done}").status_code == 404
    r = c.delete("/api/jobs")
    assert r.json() == {"deleted": 1}
    ids = [j["id"] for j in c.get("/api/library").json()["jobs"]]
    assert ids == [run] and err not in ids
    with jobs._LOCK:
        jobs._JOBS[run]["state"] = "cancelled"


def test_library_page_has_the_delete_controls(lib):
    html = lib["platform"].get("/library/").text
    for needle in ("Delete…", "Forget missing", "Clear finished", "/api/jobs/", "Freeing disk space", "doDeleteImagery"):
        assert needle in html
