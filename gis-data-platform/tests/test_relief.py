"""Elevation colour layer (/relief/): bake from local DEMs, stop, resume, links."""
import sys
import time

import numpy as np
import pytest
from PIL import Image

rasterio = pytest.importorskip("rasterio")

AREA = "relief_area"
BBOX = [44.0, 24.0, 46.0, 25.0]   # two 1-degree cells


def _write_dem(path, lon, lat, size=240):
    """Height grows west -> east across the two cells: 0 m at 44E, 2000 m at 46E."""
    from rasterio.transform import from_origin

    xs = lon + (np.arange(size) + 0.5) / size
    heights = np.tile(((xs - 44.0) / 2.0 * 2000.0).astype(np.float32), (size, 1))
    heights[:5, :5] = -32767.0   # a no-data corner
    profile = {"driver": "GTiff", "width": size, "height": size, "count": 1, "dtype": "float32",
               "crs": "EPSG:4326", "transform": from_origin(lon, lat + 1, 1 / size, 1 / size),
               "nodata": -32767.0}
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(heights, 1)


@pytest.fixture()
def area(client):
    relief = sys.modules["app.relief"]
    catalog = sys.modules["app.catalog"]
    for lon in (44, 45):
        _write_dem(relief.DEM_ROOT / relief.dem_filename("copernicus", 24, lon), lon, 24)
    catalog.create_area(AREA, BBOX, "copernicus", 0, 9, dataset={"state": "done"})
    return relief


def _wait(client, name, states=("done", "error", "stopped"), timeout=120.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        row = client.get(f"/api/relief/sets/{name}").json()
        if row["status"] in states and not (row.get("job") or {}).get("state") in ("running", "queued"):
            return row
        time.sleep(0.2)
    raise AssertionError(f"relief bake of {name} did not settle: {row}")


def test_ramp_lut_endpoints(area):
    relief = area
    lut = relief.build_lut()
    assert tuple(lut[0]) == (0x2B, 0x6C, 0xFF)
    assert tuple(lut[-1]) == (0xE8, 0x30, 0x2A)
    rgb, alpha = relief.colourize(np.array([[-50.0, 0.0, 9000.0, np.nan]], dtype=np.float32), lut)
    assert tuple(rgb[0, 0]) == tuple(lut[0]) and tuple(rgb[0, 2]) == tuple(lut[-1])
    assert alpha.tolist() == [[True, True, True, False]]


def test_info_and_estimate(client, area):
    info = client.get("/api/relief/info").json()
    row = next(a for a in info["areas"] if a["name"] == AREA)
    assert row["demFiles"] == 2 and row["defaultMaxzoom"] == 9
    est = client.get(f"/api/relief/estimate?area={AREA}&maxzoom=9").json()
    assert est["tiles"] > 0 and est["bytes"] > 0 and "enoughDisk" in est


def test_bake_writes_imagery_set_with_links(client, area):
    relief = area
    r = client.post("/api/relief/jobs", json={"name": "relief-t", "area": AREA, "maxzoom": 9})
    assert r.status_code == 202, r.text
    row = _wait(client, "relief-t")
    assert row["status"] == "done", row
    assert row["progress"]["percent"] == 100.0
    links = row["links"]
    assert links["xyz"].endswith("/tiles/imagery-sets/relief-t/{z}/{x}/{y}")
    assert links["tilejson"].endswith("/tiles/imagery-sets/relief-t.json")
    assert links["mapserver"].endswith("/arcgis/rest/services/relief-t/MapServer")

    imagery = sys.modules["app.imagery"]
    meta = imagery.get_set("relief-t")
    assert meta["provider"] == "dem-relief" and meta["format"] == "webp" and meta["maxzoom"] == 9
    assert meta["legend"]["range"] == [0.0, 1500.0]
    root = relief.set_dir("relief-t")
    for z in range(0, 10):
        assert list((root / str(z)).rglob("*.webp")), f"no tiles at z{z}"

    # colours: west edge ~0 m -> blue, east (>= 1500 m) -> red, outside the area transparent
    def pixel(lon, lat, z=9):
        n = 2 ** z
        fx = (lon + 180) / 360 * n
        import math
        fy = (1 - math.log(math.tan(math.radians(lat)) + 1 / math.cos(math.radians(lat))) / math.pi) / 2 * n
        x, y = int(fx), int(fy)
        path = root / str(z) / str(x) / f"{y}.webp"
        if not path.is_file():
            return None
        with Image.open(path) as im:
            return im.convert("RGBA").getpixel((int((fx - x) * 256), int((fy - y) * 256)))

    blue = pixel(44.02, 24.5)
    red = pixel(45.95, 24.5)
    assert blue[3] == 255 and blue[2] > 200 and blue[0] < 90, blue
    assert red[3] == 255 and red[0] > 200 and red[2] < 80, red
    outside = pixel(43.95, 24.5)
    assert outside is None or outside[3] == 0

    # the imagery delivery serves it like any other set
    tile = imagery.tile("relief-t", 9, 0, 0)
    assert tile is not None
    # already complete: a second start is refused, restart is allowed
    assert client.post("/api/relief/jobs", json={"name": "relief-t"}).status_code == 409


def test_stop_then_resume_continues(client, area):
    relief = area
    r = client.post("/api/relief/jobs", json={"name": "relief-s", "area": AREA, "maxzoom": 12})
    assert r.status_code == 202, r.text
    deadline = time.time() + 120
    while time.time() < deadline:
        row = client.get("/api/relief/sets/relief-s").json()
        if (row.get("progress") or {}).get("done", 0) > 0 and row["status"] == "building":
            break
        time.sleep(0.1)
    stop = client.post("/api/relief/sets/relief-s/stop")
    assert stop.status_code == 200, stop.text
    row = _wait(client, "relief-s")
    if row["status"] == "done":
        pytest.skip("bake finished before the stop landed (fast machine)")
    assert row["status"] == "stopped", row
    done_blocks = [ln for ln in (relief.set_dir("relief-s") / relief.DONE_FILE).read_text().splitlines()[1:]]
    assert done_blocks, "nothing was recorded before the stop"
    assert relief.read_state("relief-s")["status"] == "stopped"
    assert sys.modules["app.imagery"].get_set("relief-s") is None   # not published while partial

    r = client.post("/api/relief/jobs", json={"name": "relief-s"})   # Resume: saved parameters
    assert r.status_code == 202, r.text
    row = _wait(client, "relief-s")
    assert row["status"] == "done", row
    log = client.get(f"/api/jobs/{row['job']['id']}?tail=200").json()["log"]
    assert any("resuming at" in ln for ln in log), log


def test_refuses_unknown_area_and_name_clash(client, area):
    assert client.post("/api/relief/jobs", json={"name": "x1", "area": "nope"}).status_code == 404
    imagery = sys.modules["app.imagery"]
    root = imagery.set_dir("taken")
    root.mkdir(parents=True)
    (root / ".provider").write_text("s2cloudless2024")
    assert client.post("/api/relief/jobs", json={"name": "taken", "area": AREA}).status_code == 409


def test_page_served(client):
    r = client.get("/relief/")
    assert r.status_code == 200 and "Elevation colour layer" in r.text
