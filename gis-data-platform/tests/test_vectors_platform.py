"""Data-platform vector sets: providers, borders / Protomaps / import jobs,
list (engine merge), rebuild, delete. Downloads are monkeypatched (no
network); GDAL tests are skipped when ogr2ogr is not installed."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
import time

import pytest

HAS_GDAL = bool(shutil.which("ogr2ogr") and shutil.which("ogrinfo"))
needs_gdal = pytest.mark.skipif(not HAS_GDAL, reason="ogr2ogr/ogrinfo (gdal-bin) not installed")


def _mods():
    return sys.modules["app.vectors"], sys.modules["app.jobs"], sys.modules["app.handoff"]


def _wait(client, job_id, timeout=60.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}?tail=200").json()
        if job["state"] not in ("queued", "running"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish within {timeout} s")


def _poly(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def _fc(features):
    return {"type": "FeatureCollection",
            "features": [{"type": "Feature", "properties": p, "geometry": g} for p, g in features]}


def _shp(tmp_path, layer, fc):
    src = tmp_path / f"{layer}.geojson"
    src.write_text(json.dumps(fc), encoding="utf-8")
    out = tmp_path / "ne" / layer
    out.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ogr2ogr", "-f", "ESRI Shapefile", "-lco", "ENCODING=UTF-8", str(out / f"{layer}.shp"),
                    str(src)], check=True, capture_output=True)
    return out / f"{layer}.shp"


@pytest.fixture()
def fake_sources(tmp_path, monkeypatch, client):
    """Natural Earth + geoBoundaries stand-ins (country AAA has geoBoundaries
    ADM0/ADM1, BBB only Natural Earth; CCC is outside the test bbox)."""
    if not HAS_GDAL:
        pytest.skip("gdal-bin not installed")
    vectors, _, _ = _mods()
    countries = _shp(tmp_path, "ne_10m_admin_0_countries", _fc([
        ({"ISO_A3": "AAA", "ISO_A3_EH": "AAA", "ADM0_A3": "AAA", "NAME": "Alpha", "NAME_EN": "Alpha",
          "NAME_AR": "ألفا"}, _poly(0, 0, 2, 2)),
        ({"ISO_A3": "-99", "ISO_A3_EH": "BBB", "ADM0_A3": "BBB", "NAME": "Beta", "NAME_EN": "Beta",
          "NAME_AR": "بيتا"}, _poly(2, 0, 4, 2)),
        ({"ISO_A3": "CCC", "ISO_A3_EH": "CCC", "ADM0_A3": "CCC", "NAME": "Gamma", "NAME_EN": "Gamma",
          "NAME_AR": None}, _poly(50, 0, 52, 2)),
    ]))
    states = _shp(tmp_path, "ne_10m_admin_1_states_provinces", _fc([
        ({"name": "A One", "name_en": "A One", "name_ar": "أ واحد", "iso_3166_2": "AA-01", "adm0_a3": "AAA"},
         _poly(0, 0, 1, 2)),
        ({"name": "A Two", "name_en": "A Two", "name_ar": None, "iso_3166_2": "AA-02", "adm0_a3": "AAA"},
         _poly(1, 0, 2, 2)),
        ({"name": "B One", "name_en": "B One", "name_ar": "ب واحد", "iso_3166_2": "BB-01", "adm0_a3": "BBB"},
         _poly(2, 0, 4, 2)),
    ]))
    gb = tmp_path / "gb"
    gb.mkdir()
    (gb / "AAA_ADM0.geojson").write_text(json.dumps(_fc([
        ({"shapeName": "Alpha Land", "shapeISO": "AAA", "shapeID": "x"}, _poly(0, 0, 2, 2))])), encoding="utf-8")
    (gb / "AAA_ADM1.geojson").write_text(json.dumps(_fc([
        ({"shapeName": "Alpha One", "shapeISO": "AA-01"}, _poly(0, 0, 1, 2)),
        ({"shapeName": "Alpha Two", "shapeISO": "AA-02"}, _poly(1, 0, 2, 2))])), encoding="utf-8")
    calls = []

    def fake_gb(iso, level, log, stop=None, progress=None):
        calls.append((iso, level))
        path = gb / f"{iso}_ADM{level}.geojson"
        return path if path.exists() else None

    monkeypatch.setattr(vectors, "ensure_naturalearth",
                        lambda log, stop=None, progress=None: {"countries": countries, "states": states})
    monkeypatch.setattr(vectors, "geoboundaries_file", fake_gb)
    return calls


def _gpkg_rows(path, table, cols="name, name_en, name_ar, iso, level"):
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return con.execute(f"SELECT {cols} FROM {table} ORDER BY iso, name").fetchall()
    finally:
        con.close()


# ---- providers ------------------------------------------------------------------

def test_providers_shape(client, monkeypatch):
    vectors, _, _ = _mods()
    monkeypatch.setattr(vectors, "protomaps_build", lambda *a, **k: "20261103.pmtiles")
    monkeypatch.setattr(vectors, "provider_status", lambda pid: (True, ""))
    monkeypatch.setattr(vectors, "import_formats",
                        lambda: [{"id": "geojson", "label": "GeoJSON", "driver": "GeoJSON",
                                  "extensions": [".geojson", ".json"]}])
    for prefix in ("", "/fetch"):
        data = client.get(f"{prefix}/api/vectors/providers").json()
        by = {p["id"]: p for p in data["providers"]}
        assert set(by) == {"borders", "protomaps", "import"}
        assert by["borders"]["kind"] == "borders" and by["borders"]["defaultMaxzoom"] == 13
        assert by["borders"]["levels"] == [0, 1, 2]
        assert by["protomaps"]["kind"] == "basemap" and by["protomaps"]["license"] == "ODbL"
        assert by["protomaps"]["defaultMaxzoom"] == 15 and by["protomaps"]["build"] == "20261103"
        assert by["import"]["kind"] == "import" and by["import"]["formats"][0]["id"] == "geojson"
        assert by["import"]["maxBytes"] > 0


def test_formats_parsed_from_ogrinfo(client, monkeypatch):
    vectors, _, _ = _mods()
    out = ("Supported Formats: (ro:read-only, rw:read-write, +:update, v:virtual-I/O s:subdatasets)\n"
           "  GPKG -raster,vector- (rw+vs): GeoPackage (*.gpkg, *.gpkg.zip)\n"
           "  GTiff -raster- (rw+vs): GeoTIFF (*.tif, *.tiff)\n"
           "  ESRI Shapefile -vector- (rw+v): ESRI Shapefile (*.shp)\n"
           "  KML -vector- (rw+v): Keyhole Markup Language (KML) (*.kml)\n"
           "  CSV -vector- (rw+v): Comma Separated Value (.csv) (*.csv)\n")
    monkeypatch.setattr(vectors, "tool", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(vectors.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 0, stdout=out, stderr=""))
    vectors._FORMATS_CACHE.update(t=0.0, drivers=None)
    ids = [f["id"] for f in vectors.import_formats()]
    assert ids == ["gpkg", "shapefile", "kml", "kmz", "csv"]   # kmz via the KML driver + /vsizip/
    assert ".tif" not in vectors.import_extensions()


# ---- validation -------------------------------------------------------------------

@pytest.mark.parametrize("body", [
    {"name": "../x", "provider": "borders", "bbox": [0, 0, 1, 1]},
    {"name": "ok", "provider": "nope", "bbox": [0, 0, 1, 1]},
    {"name": "ok", "provider": "borders", "bbox": [1, 0, 0, 1]},
    {"name": "ok", "provider": "borders", "bbox": [0, 0, 1, 91]},
    {"name": "ok", "provider": "borders", "bbox": [0, 0, 1, 1], "levels": [3]},
    {"name": "ok", "provider": "borders", "bbox": [0, 0, 1, 1], "levels": []},
    {"name": "ok", "provider": "borders", "bbox": [0, 0, 1, 1], "minzoom": 9, "maxzoom": 5},
    {"name": "ok", "provider": "protomaps", "bbox": [-180, -85, 180, 85], "maxzoom": 15},
    {"name": "ok", "provider": "import", "bbox": [0, 0, 1, 1]},
])
def test_job_validation(client, body):
    assert client.post("/api/vectors/jobs", json=body).status_code == 422


def test_tool_missing_is_400(client, monkeypatch):
    vectors, _, _ = _mods()
    monkeypatch.setattr(vectors, "tool", lambda n: None)
    r = client.post("/api/vectors/jobs", json={"name": "b", "provider": "borders", "bbox": [0, 0, 1, 1]})
    assert r.status_code == 400 and "not installed" in r.json()["detail"]


# ---- borders --------------------------------------------------------------------

@needs_gdal
def test_borders_job_engine_offline(client, fake_sources):
    vectors, _, _ = _mods()
    r = client.post("/api/vectors/jobs", json={"name": "ab_borders", "provider": "borders",
                                               "bbox": [0.5, 0.5, 3.5, 1.5], "levels": [0, 1, 2]})
    assert r.status_code == 202, r.text
    snap = r.json()
    assert snap["kind"] == "vector" and [s["name"] for s in snap["steps"]] == ["download", "handoff"]
    job = _wait(client, snap["id"])
    assert job["state"] == "done", (job.get("error"), job.get("log"))
    assert "engine offline - it builds the set when it starts" in job["warning"]
    assert job["result"]["handoff"]["state"] == "engine-offline"
    meta = vectors.read_meta("ab_borders")
    assert meta["state"] == "downloaded" and meta["kind"] == "borders" and meta["provider"] == "borders"
    assert meta["source"] == "source.gpkg" and meta["sourceBytes"] > 0
    assert meta["minzoom"] == 0 and meta["maxzoom"] == 13 and meta["created"] and meta["updated"]
    layers = {l_["id"]: l_ for l_ in meta["layers"]}
    assert set(layers) == {"admin0", "admin1"}   # no admin2 anywhere -> table empty/absent
    assert layers["admin0"] == {"id": "admin0", "geometry": "polygon", "features": 2, "minzoom": 0, "label": "name"}
    assert layers["admin1"]["minzoom"] == 3 and layers["admin1"]["features"] == 3
    gpkg = vectors.set_dir("ab_borders") / "source.gpkg"
    assert _gpkg_rows(gpkg, "admin0") == [("Alpha Land", "Alpha Land", "ألفا", "AAA", 0),
                                          ("Beta", "Beta", "بيتا", "BBB", 0)]
    assert _gpkg_rows(gpkg, "admin1") == [("Alpha One", "Alpha One", "أ واحد", "AA-01", 1),
                                          ("Alpha Two", "Alpha Two", None, "AA-02", 1),
                                          ("B One", "B One", "ب واحد", "BB-01", 1)]
    # NOT clipped (a clip would draw a fake border along the bbox edge): whole
    # features that touch the bbox; the set's bounds = their extent
    con = sqlite3.connect(f"file:{gpkg}?mode=ro", uri=True)
    ext = con.execute("SELECT min_x, min_y, max_x, max_y FROM gpkg_contents WHERE table_name='admin0'").fetchone()
    con.close()
    assert ext[0] <= 0.5 and ext[1] <= 0.5 and ext[2] >= 3.5 and ext[3] >= 1.5 and ext != (0.5, 0.5, 3.5, 1.5)
    assert meta["bbox"][0] <= ext[0] + 1e-6 and meta["bbox"][2] >= ext[2] - 1e-6
    assert ("CCC", 0) not in fake_sources and ("AAA", 2) in fake_sources
    assert "Natural Earth used for BBB ADM0" in job["warning"]
    assert not list(vectors.set_dir("ab_borders").glob(".source-tmp*"))


@needs_gdal
def test_borders_handoff_to_engine(client, fake_sources, monkeypatch):
    _, _, handoff = _mods()
    calls = []

    def fake_request(method, path, body=None, timeout=None):
        calls.append((method, path, body))
        return 202, {"state": "queued", "position": 1}

    monkeypatch.setattr(handoff, "request", fake_request)
    r = client.post("/api/vectors/jobs", json={"name": "a_only", "provider": "borders",
                                               "bbox": [0.2, 0.2, 1.8, 1.8], "levels": [0]})
    job = _wait(client, r.json()["id"])
    assert job["state"] == "done" and not job["warning"], job
    assert job["result"]["handoff"]["state"] == "queued"
    assert ("POST", "/api/vector/jobs", {"name": "a_only"}) in calls


@needs_gdal
def test_borders_sea_only_bbox_fails_cleanly(client, fake_sources):
    vectors, _, _ = _mods()
    r = client.post("/api/vectors/jobs", json={"name": "sea", "provider": "borders", "bbox": [20, 20, 21, 21]})
    job = _wait(client, r.json()["id"])
    assert job["state"] == "error" and "no country" in job["error"]
    assert vectors.read_meta("sea")["state"] == "error"


# ---- Protomaps basemap -------------------------------------------------------------

FAKE_PMTILES = """#!{python}
import json, sys, time
args = sys.argv[1:]
open({record!r}, "w").write(json.dumps(args))
out = args[2]
for pct in (10, 55, 100):
    sys.stdout.write(f"fetching chunks {{pct}}%\\r"); sys.stdout.flush(); time.sleep(0.05)
open(out, "wb").write(b"PMTiles" + b"\\0" * 1000)
print("done")
"""


def test_basemap_job(client, tmp_path, monkeypatch):
    vectors, _, _ = _mods()
    record = tmp_path / "pmtiles-args.json"
    fake = tmp_path / "pmtiles"
    fake.write_text(FAKE_PMTILES.format(python=sys.executable, record=str(record)), encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(vectors, "tool", lambda n: str(fake) if n == "pmtiles" else shutil.which(n))
    monkeypatch.setattr(vectors, "protomaps_build", lambda *a, **k: "20261103.pmtiles")
    r = client.post("/api/vectors/jobs", json={"name": "osm", "provider": "protomaps",
                                               "bbox": [46.5, 24.5, 46.9, 24.9], "maxzoom": 12})
    assert r.status_code == 202, r.text
    job = _wait(client, r.json()["id"])
    assert job["state"] == "done", (job.get("error"), job.get("log"))
    args = json.loads(record.read_text())
    assert args[0] == "extract" and args[1] == "https://build.protomaps.com/20261103.pmtiles"
    assert "--bbox=46.5,24.5,46.9,24.9" in args and "--maxzoom=12" in args
    meta = vectors.read_meta("osm")
    assert meta["kind"] == "basemap" and meta["provider"] == "protomaps" and meta["state"] == "downloaded"
    assert meta["source"] == "source.pmtiles" and meta["sourceBytes"] == 1007
    assert meta["build"]["date"] == "20261103" and "layers" not in meta
    assert job["result"]["build"] == "20261103"


def test_basemap_cancel(client, tmp_path, monkeypatch):
    vectors, _, _ = _mods()
    fake = tmp_path / "pmtiles"
    fake.write_text(f"#!{sys.executable}\nimport time\nprint('fetching 1%', flush=True)\ntime.sleep(60)\n",
                    encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setattr(vectors, "tool", lambda n: str(fake) if n == "pmtiles" else shutil.which(n))
    monkeypatch.setattr(vectors, "protomaps_build", lambda *a, **k: "20261103.pmtiles")
    r = client.post("/api/vectors/jobs", json={"name": "slow", "provider": "protomaps", "bbox": [0, 0, 1, 1]})
    job_id = r.json()["id"]
    time.sleep(0.5)
    assert client.delete("/api/vectors/slow").status_code == 409            # busy
    assert client.post("/api/vectors/jobs", json={"name": "other", "provider": "protomaps",
                                                  "bbox": [0, 0, 1, 1]}).status_code == 409
    t0 = time.time()
    job = client.post(f"/api/jobs/{job_id}/cancel").json()
    assert time.time() - t0 < 15
    job = _wait(client, job_id)
    assert job["state"] == "cancelled"
    assert vectors.read_meta("slow")["state"] == "error"


def test_name_conflict_other_kind(client, monkeypatch):
    vectors, _, _ = _mods()
    vectors.write_meta("taken", {"kind": "basemap", "provider": "protomaps", "state": "downloaded"})
    monkeypatch.setattr(vectors, "provider_status", lambda pid: (True, ""))
    r = client.post("/api/vectors/jobs", json={"name": "taken", "provider": "borders", "bbox": [0, 0, 1, 1]})
    assert r.status_code == 409 and "already exists" in r.json()["detail"]


# ---- import ---------------------------------------------------------------------

MIXED = _fc([
    ({"name": "p1", "pop": 5}, {"type": "Point", "coordinates": [10.0, 20.0]}),
    ({"name": "l1"}, {"type": "LineString", "coordinates": [[10.0, 20.0], [11.0, 21.0]]}),
    ({"name": "a1"}, _poly(10, 20, 10.5, 20.5)),
    ({"name": "p2", "pop": 7}, {"type": "Point", "coordinates": [12.0, 22.0]}),
])


@needs_gdal
def test_import_raw_upload_mixed_geometries(client, tmp_path):
    vectors, _, _ = _mods()
    data = json.dumps(MIXED).encode()
    r = client.post("/api/vectors/import?name=my_file&filename=My%20Data.geojson&maxzoom=12", content=data,
                    headers={"content-type": "application/octet-stream"})
    assert r.status_code == 202, r.text
    assert [s["name"] for s in r.json()["steps"]] == ["convert", "handoff"]
    job = _wait(client, r.json()["id"])
    assert job["state"] == "done", (job.get("error"), job.get("log"))
    meta = vectors.read_meta("my_file")
    assert meta["kind"] == "import" and meta["maxzoom"] == 12 and meta["state"] == "downloaded"
    by = {l_["id"]: l_ for l_ in meta["layers"]}
    assert {v["geometry"]: v["features"] for v in by.values()} == {"point": 2, "line": 1, "polygon": 1}
    assert all(k.startswith("my_data_") for k in by) and all(v["label"] == "name" for v in by.values())
    assert meta["bbox"] == [10.0, 20.0, 12.0, 22.0]
    assert meta["originalFile"] == "My Data.geojson"
    # the uploaded copy is gone: the set keeps source.gpkg only
    assert not list(tmp_path.glob(".vector-upload-*"))


@needs_gdal
def test_import_multipart(client, tmp_path):
    pytest.importorskip("python_multipart")
    vectors, _, _ = _mods()
    csv_text = "name,lon,lat\nRiyadh,46.7,24.7\nJeddah,39.2,21.5\n"
    r = client.post("/api/vectors/import", data={"name": "cities", "maxzoom": "10"},
                    files={"file": ("cities.csv", csv_text.encode(), "text/csv")})
    assert r.status_code == 202, r.text
    job = _wait(client, r.json()["id"])
    assert job["state"] == "done", (job.get("error"), job.get("log"))
    meta = vectors.read_meta("cities")
    assert meta["layers"] == [{"id": "cities", "geometry": "point", "features": 2, "minzoom": 0, "label": "name"}]
    assert meta["maxzoom"] == 10 and meta["bbox"] == [39.2, 21.5, 46.7, 24.7]


@needs_gdal
def test_import_json_path_rules(client, tmp_path):
    vectors, _, _ = _mods()
    inside = tmp_path / "zone.geojson"
    inside.write_text(json.dumps(_fc([({"NAME": "z"}, _poly(1, 1, 2, 2))])), encoding="utf-8")
    outside = tmp_path.parent / f"outside-{os.getpid()}.geojson"
    outside.write_text("{}", encoding="utf-8")
    try:
        assert client.post("/api/vectors/import", json={"name": "z", "path": str(outside)}).status_code == 403
    finally:
        outside.unlink()
    assert client.post("/api/vectors/import", json={"name": "z", "path": "missing.geojson"}).status_code == 404
    assert client.post("/api/vectors/import", json={"name": "bad/name", "path": "zone.geojson"}).status_code == 422
    r = client.post("/api/vectors/import", json={"name": "zone", "path": "zone.geojson"})
    assert r.status_code == 202, r.text
    job = _wait(client, r.json()["id"])
    assert job["state"] == "done", (job.get("error"), job.get("log"))
    assert inside.exists()                       # a file from the incoming dir is not deleted
    meta = vectors.read_meta("zone")
    assert meta["layers"][0]["label"] == "NAME" and meta["maxzoom"] == 14


@needs_gdal
def test_import_rejects(client, tmp_path, monkeypatch):
    r = client.post("/api/vectors/import?name=x&filename=evil.exe", content=b"MZ",
                    headers={"content-type": "application/octet-stream"})
    assert r.status_code == 400 and "unsupported" in r.json()["detail"]
    r = client.post("/api/vectors/import?name=x", content=b"{}", headers={"content-type": "application/octet-stream"})
    assert r.status_code == 422
    monkeypatch.setenv("GIS_INGEST_MAX_BYTES", "10")
    r = client.post("/api/vectors/import?name=x&filename=a.geojson", content=b"x" * 100,
                    headers={"content-type": "application/octet-stream"})
    assert r.status_code == 413
    assert not list(tmp_path.glob(".vector-upload-*"))
    monkeypatch.delenv("GIS_INGEST_MAX_BYTES")
    r = client.post("/api/vectors/import?name=broken&filename=a.geojson", content=b"not json at all",
                    headers={"content-type": "application/octet-stream"})
    job = _wait(client, r.json()["id"])
    assert job["state"] == "error" and "convert step failed" in job["error"]
    assert not list(tmp_path.glob(".vector-upload-*"))


# ---- list / rebuild / delete ------------------------------------------------------

def _fake_set(vectors, name, kind="borders", state="downloaded"):
    d = vectors.set_dir(name)
    d.mkdir(parents=True, exist_ok=True)
    src = "source.pmtiles" if kind == "basemap" else "source.gpkg"
    (d / src).write_bytes(b"x" * 10)
    return vectors.write_meta(name, {"kind": kind, "provider": "protomaps" if kind == "basemap" else kind,
                                     "state": state, "source": src, "sourceBytes": 10, "bbox": [0, 0, 1, 1],
                                     "minzoom": 0, "maxzoom": 13, "layers": []})


def test_list_engine_down_reads_build_json(client):
    vectors, _, _ = _mods()
    meta = _fake_set(vectors, "s1")
    sig = vectors.source_signature(meta)
    vectors.write_json_atomic(vectors.tiles_dir("s1") / "build.json",
                              {"state": "done", "tiles": 42, "bytes": 1234, "sourceSignature": sig})
    _fake_set(vectors, "s2", kind="basemap")
    data = client.get("/api/vectors").json()
    assert data["engine"]["running"] is False
    by = {s["name"]: s for s in data["sets"]}
    assert by["s1"]["engine"]["tiles"] == 42 and by["s1"]["engine"]["live"] is False
    assert by["s1"]["engine"]["upToDate"] is True and by["s2"]["engine"] is None
    assert by["s1"]["urls"]["tilejson"].endswith("/tiles/vector-sets/s1.json")
    assert by["s1"]["urls"]["style"].endswith("/tiles/vector-sets/s1/style.json")
    assert by["s1"]["urls"]["arcgis"].endswith("/arcgis/rest/services/s1/VectorTileServer")
    assert client.get("/fetch/api/vectors").status_code == 200


def test_list_merges_engine_status(client, monkeypatch):
    vectors, _, handoff = _mods()
    _fake_set(vectors, "s1")
    _fake_set(vectors, "s2")

    def fake_request(method, path, body=None, timeout=None):
        assert (method, path) == ("GET", "/api/vector/status")
        return 200, {"current": {"name": "s1", "step": "build", "percent": 40, "elapsed": 3, "log": ["x"]},
                     "queue": ["s2"], "sets": {"s1": {"state": "building", "tiles": 5}}}

    monkeypatch.setattr(handoff, "request", fake_request)
    data = client.get("/api/vectors").json()
    assert data["engine"]["running"] is True and data["engine"]["queue"] == ["s2"]
    by = {s["name"]: s for s in data["sets"]}
    assert by["s1"]["engine"]["state"] == "building" and by["s1"]["engine"]["current"]["percent"] == 40
    assert by["s2"]["engine"]["queued"] is True and by["s2"]["engine"]["position"] == 1


def test_rebuild(client, monkeypatch):
    vectors, _, handoff = _mods()
    _fake_set(vectors, "ok")
    _fake_set(vectors, "half", state="error")
    assert client.post("/api/vectors/nope/build").status_code == 404
    assert client.post("/api/vectors/half/build").status_code == 409
    r = client.post("/api/vectors/ok/build")
    assert r.status_code == 200 and r.json()["state"] == "engine-offline"
    monkeypatch.setattr(handoff, "request", lambda *a, **k: (202, {"state": "started", "position": 0}))
    assert client.post("/fetch/api/vectors/ok/build").json()["state"] == "started"


def test_delete_engine_down(client):
    vectors, _, _ = _mods()
    cleanup = sys.modules["app.cleanup"]
    _fake_set(vectors, "gone")
    tdir = vectors.tiles_dir("gone")
    (tdir / "0" / "0").mkdir(parents=True)
    (tdir / "0" / "0" / "0.pbf").write_bytes(b"t")
    r = client.delete("/api/vectors/gone")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["deleted"] is True and "engine not running" in body["message"]
    assert not vectors.set_dir("gone").exists() and not tdir.exists()
    deadline = time.time() + 10
    while cleanup.trash_status()["busy"] and time.time() < deadline:
        time.sleep(0.05)
    assert not cleanup.trash_status()["pending"]
    assert client.delete("/api/vectors/gone").status_code == 404
    assert client.delete("/api/vectors/..").status_code == 404


def test_delete_engine_up(client, monkeypatch):
    vectors, _, handoff = _mods()
    _fake_set(vectors, "s")
    calls = []

    def fake_request(method, path, body=None, timeout=None):
        calls.append((method, path))
        return 200, {"deleted": True}

    monkeypatch.setattr(handoff, "request", fake_request)
    r = client.delete("/api/vectors/s")
    assert r.status_code == 200 and ("DELETE", "/api/vector/s") in calls
    assert not vectors.set_dir("s").exists()
    _fake_set(vectors, "busy")
    monkeypatch.setattr(handoff, "request", lambda *a, **k: (409, {"detail": "building"}))
    r = client.delete("/api/vectors/busy")
    assert r.status_code == 409 and vectors.set_dir("busy").exists()


def test_interrupted_download_marked_on_start(client, monkeypatch):
    vectors, jobs, _ = _mods()
    _fake_set(vectors, "cut", state="downloading")
    d = vectors.set_dir("fresh")
    d.mkdir(parents=True)
    vectors.write_meta("fresh", {"kind": "borders", "state": "downloading"})
    meta = vectors.read_meta("cut")
    meta["previousSource"] = "source.gpkg"
    vectors.write_meta("cut", meta)
    jobs.init()
    assert vectors.read_meta("cut")["state"] == "downloaded"
    assert "previous data is kept" in vectors.read_meta("cut")["error"]
    assert vectors.read_meta("fresh")["state"] == "error"


def test_pages_have_vector_ui(client):
    html = client.get("/fetch/").text
    for marker in ('id="mode-vector"', "api/vectors/providers", "api/vectors/import", "upload.onprogress",
                   'id="vectorlevels"'):
        assert marker in html, marker
    lib = client.get("/library/").text
    for marker in ("Vector sets", "/api/vectors", 'id="vectors"'):
        assert marker in lib, marker
