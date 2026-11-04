"""ENGINE side of vector sets (docs/vector-contract.md): build queue,
internal API, public metadata (TileJSON / style / ArcGIS VectorTileServer)
and the API-port tile fallback.

Planetiler / ogr2ogr / pmtiles dependent tests skip when the tool is absent
(run the suite inside the engine image to exercise them for real).
"""
from __future__ import annotations

import gzip
import json
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

HAVE_OGR = shutil.which("ogr2ogr") is not None
try:
    import pmtiles  # noqa: F401
    HAVE_PMTILES = True
except ImportError:
    HAVE_PMTILES = False


def _mods():
    return sys.modules["app.vectors"], sys.modules["app.vector_build"], sys.modules["app.vector_serve"]


def _write_meta(name: str, **fields):
    vectors, _vb, _vs = _mods()
    meta = {"name": name, "kind": "import", "provider": "import", "label": f"Test {name}",
            "bbox": [46.0, 24.0, 47.0, 25.0], "minzoom": 0, "maxzoom": 8, "attribution": "test data",
            "license": "CC0", "state": "downloaded", "error": None, "source": "source.gpkg"}
    meta.update(fields)
    vectors.write_meta(name, meta)
    return meta


def _make_pmtiles(path: Path, compressed: bool = False) -> None:
    from pmtiles.tile import Compression, TileType, zxy_to_tileid
    from pmtiles.writer import Writer

    tiles = {(0, 0, 0): b"layer0-tile", (1, 1, 0): b"z1-tile-a", (1, 1, 1): b"z1-tile-b"}
    with open(path, "wb") as fh:
        writer = Writer(fh)
        for (z, x, y), data in sorted(tiles.items(), key=lambda kv: zxy_to_tileid(*kv[0])):
            writer.write_tile(zxy_to_tileid(z, x, y), gzip.compress(data) if compressed else data)
        writer.finalize(
            {"tile_type": TileType.MVT, "tile_compression": Compression.GZIP if compressed else Compression.NONE,
             "min_zoom": 0, "max_zoom": 1, "min_lon_e7": int(46.0e7), "min_lat_e7": int(24.0e7),
             "max_lon_e7": int(47.0e7), "max_lat_e7": int(25.0e7), "center_zoom": 0,
             "center_lon_e7": int(46.5e7), "center_lat_e7": int(24.5e7)},
            {"vector_layers": [{"id": "earth", "fields": {}}, {"id": "roads", "fields": {"kind": "String"}}],
             "attribution": "OpenStreetMap"},
        )


@pytest.fixture()
def assets(tmp_path, monkeypatch):
    root = tmp_path / "vector-assets"
    (root / "styles").mkdir(parents=True)
    for flavor in ("light", "dark"):
        for lang in ("en", "ar"):
            layers = [{"id": "background", "type": "background", "paint": {"background-color": "#eee"}},
                      {"id": "roads", "type": "line", "source": "protomaps", "source-layer": "roads",
                       "paint": {"line-color": "#999"}}]
            (root / "styles" / f"protomaps-{flavor}-{lang}.json").write_text(json.dumps(layers), encoding="utf-8")
    monkeypatch.setenv("GIS_VECTOR_ASSETS", str(root))
    return root


def _build_now(name: str):
    _v, vb, _s = _mods()
    assert vb.enqueue(name)["position"] == 0
    assert vb.wait_idle(120), "vector build did not finish"
    return _mods()[0].read_build(name)


# ---- pure helpers ------------------------------------------------------------

def test_density_minzoom_rule(engine):
    _v, vb, _s = _mods()
    bbox = [34.4, 16.3, 55.7, 32.2]
    assert vb.density_minzoom(1500, bbox, 14) == 0           # few features: from z0
    z = vb.density_minzoom(1_340_000, bbox, 14)
    assert 0 < z <= 14
    assert 1_340_000 / vb.tiles_covering(bbox, z) <= vb.FEATURES_PER_TILE
    assert 1_340_000 / vb.tiles_covering(bbox, z - 1) > vb.FEATURES_PER_TILE
    assert vb.density_minzoom(10**9, [46.0, 24.0, 46.0001, 24.0001], 12) == 12   # capped at maxzoom


def test_plan_layers_fields_and_labels(engine):
    _v, vb, _s = _mods()
    fields = {f"f{i}": "String" for i in range(40)}
    fields.update({"name": "String", "name_ar": "String", "level": "Number"})
    tables = {"admin0": {"geometry": "polygon", "features": 3, "fields": fields, "bbox": [0, 0, 1, 1]},
              "roads": {"geometry": "line", "features": 10, "fields": {"name": "String"}, "bbox": [0, 0, 1, 1]}}
    meta = {"kind": "borders", "layers": [{"id": "admin0", "geometry": "polygon", "minzoom": 0},
                                          {"id": "missing", "geometry": "line"}]}
    plans, warnings = vb.plan_layers(meta, tables, 13)
    assert [p["id"] for p in plans] == ["admin0", "admin0_label"]
    assert len(plans[0]["fields"]) == vb.MAX_FIELDS
    assert {"name", "name_ar", "level"} <= set(plans[0]["fields"])
    assert set(plans[1]["fields"]) == {"name", "name_ar", "level"}
    assert plans[1]["geometry"] == "polygon_point_on_surface"
    assert any("missing" in w for w in warnings)
    schema = vb.planetiler_schema({"name": "x"}, Path("/d/source.gpkg"), plans)
    assert schema["sources"]["src"] == {"type": "geopackage", "local_path": str(Path("/d/source.gpkg"))}
    assert schema["layers"][0]["features"][0]["include_when"] == {"${feature.source_layer}": "admin0"}
    # dense import layer: density rule raises minzoom (+ warning)
    dense = {"b": {"geometry": "polygon", "features": 1_000_000, "fields": {}, "bbox": [46, 24, 47, 25]}}
    plans, warnings = vb.plan_layers({"kind": "import", "layers": [{"id": "b"}]}, dense, 14)
    assert plans[0]["minzoom"] > 0 and warnings


# ---- internal API --------------------------------------------------------------

def test_internal_api_validation(engine):
    assert engine.post("/api/vector/jobs", json={"name": "nope"}).status_code == 404
    assert engine.post("/api/vector/jobs", json={"name": "../x"}).status_code == 404
    _write_meta("dl", state="downloading")
    assert engine.post("/api/vector/jobs", json={"name": "dl"}).status_code == 409
    _write_meta("nosrc")                      # downloaded, but no source.gpkg
    assert engine.post("/api/vector/jobs", json={"name": "nosrc"}).status_code == 409
    st = engine.get("/api/vector/status").json()
    assert st["current"] is None and st["queue"] == [] and isinstance(st["sets"], dict)
    assert engine.delete("/api/vector/nope").json()["deleted"] is True
    assert engine.delete("/api/vector/..").status_code in (404, 405)


@pytest.mark.skipif(not HAVE_PMTILES, reason="pmtiles package not installed")
def test_basemap_explode_and_public_serving(engine, assets):
    vectors, vb, vs = _mods()
    _write_meta("osm", kind="basemap", provider="protomaps", source="source.pmtiles", maxzoom=1,
                attribution="© OpenStreetMap")
    _make_pmtiles(vectors.set_dir("osm") / "source.pmtiles")
    r = engine.post("/api/vector/jobs", json={"name": "osm"})
    assert r.status_code == 202 and r.json() == {"state": "started", "position": 0}
    assert vb.wait_idle(60)
    build = vectors.read_build("osm")
    assert build["state"] == "done", build
    assert build["tiles"] == 3 and build["tool"] == "pmtiles-explode"
    assert build["minzoom"] == 0 and build["maxzoom"] == 1
    assert [l["id"] for l in build["vector_layers"]] == ["earth", "roads"]
    assert build["sourceSignature"] == vectors.source_signature(vectors.read_meta("osm"))
    tile = vectors.tiles_dir("osm") / "1" / "1" / "0.pbf"
    assert gzip.decompress(tile.read_bytes()) == b"z1-tile-a"      # gzip on disk
    assert not list(vectors.VECTOR_TILES_ROOT.glob(".staging-*"))

    st = engine.get("/api/vector/status").json()
    assert st["sets"]["osm"]["state"] == "done"

    sets = engine.get("/api/vectors").json()["sets"]
    assert [s["name"] for s in sets] == ["osm"]
    s = sets[0]
    assert s["kind"] == "basemap" and s["tilejson"] == "http://testserver/tiles/vector-sets/osm.json"
    assert s["style"] == "http://testserver/tiles/vector-sets/osm/style.json"
    assert s["arcgis"] == "http://testserver/arcgis/rest/services/osm/VectorTileServer"
    assert s["layers"][1]["id"] == "roads" and s["bbox"] == [46.0, 24.0, 47.0, 25.0]

    tj = engine.get("/tiles/vector-sets/osm.json").json()
    assert tj["tilejson"] == "3.0.0" and tj["scheme"] == "xyz"
    assert tj["tiles"] == ["http://testserver/tiles/vector-sets/osm/{z}/{x}/{y}.pbf"]
    assert tj["minzoom"] == 0 and tj["maxzoom"] == 1 and len(tj["center"]) == 3
    assert tj["attribution"] == "© OpenStreetMap"

    st = engine.get("/tiles/vector-sets/osm/style.json?lang=ar&flavor=dark").json()
    assert st["version"] == 8
    assert st["glyphs"] == "http://testserver/tiles/vector-assets/fonts/{fontstack}/{range}.pbf"
    assert st["sprite"] == "http://testserver/tiles/vector-assets/sprites/v4/dark"
    assert st["sources"]["osm"]["url"] == "http://testserver/tiles/vector-sets/osm.json"
    assert [l["id"] for l in st["layers"]] == ["osm-background", "osm-roads"]
    assert st["layers"][1]["source"] == "osm"

    # ArcGIS VectorTileServer
    vts = engine.get("/arcgis/rest/services/osm/VectorTileServer?f=json").json()
    assert vts["capabilities"] == "TilesOnly" and "type" not in vts and "tileMap" not in vts
    assert vts["tiles"] == ["tile/{z}/{y}/{x}.pbf"] and vts["defaultStyles"] == "resources/styles"
    ti = vts["tileInfo"]
    assert ti["rows"] == ti["cols"] == 512 and ti["format"] == "pbf"
    assert ti["spatialReference"] == {"wkid": 102100, "latestWkid": 3857}
    assert [l["level"] for l in ti["lods"]] == [0, 1]
    assert ti["lods"][0]["resolution"] == pytest.approx(78271.516964, rel=1e-9)
    assert ti["lods"][0]["scale"] == pytest.approx(295828763.7957775, rel=1e-9)
    assert vts["resourceInfo"]["tileCompression"] == "gzip" and vts["maxzoom"] == 1
    assert vts["fullExtent"]["xmin"] == pytest.approx(math.radians(46.0) * 6378137.0, rel=1e-9)
    assert engine.get("/arcgis/rest/services/osm/VectorTileServer?f=pjson").json() == vts
    root = engine.get("/arcgis/rest/services/osm/VectorTileServer/resources/styles/root.json").json()
    assert root["sources"] == {"esri": {"type": "vector", "url": "../../"}}
    assert all(l.get("source", "esri") == "esri" for l in root["layers"])
    assert root["glyphs"].startswith("http://testserver/tiles/vector-assets/fonts/")
    assert engine.get("/arcgis/rest/services/osm/VectorTileServer/resources/styles").json() == root

    services = engine.get("/arcgis/rest/services").json()["services"]
    assert {"name": "osm", "type": "VectorTileServer"} in services

    # API-port tile fallback: same headers as nginx; missing -> 204
    r = engine.get("/tiles/vector-sets/osm/1/1/0.pbf")
    assert r.status_code == 200 and r.headers["content-encoding"] == "gzip"
    assert r.headers["content-type"] == "application/x-protobuf"
    assert r.content == b"z1-tile-a"          # httpx decodes Content-Encoding
    r = engine.get("/arcgis/rest/services/osm/VectorTileServer/tile/1/0/1.pbf")   # z/y/x
    assert r.status_code == 200 and r.content == b"z1-tile-a"
    r = engine.get("/tiles/vector-sets/osm/5/1/1.pbf")
    assert r.status_code == 204 and "content-encoding" not in r.headers and r.content == b""

    # rebuild keeps serving the last good build while queued; delete removes it
    vb._write_state("osm", state="queued")
    assert engine.get("/tiles/vector-sets/osm.json").status_code == 200
    assert vectors.read_build("osm")["lastDone"]["tiles"] == 3
    r = engine.delete("/api/vector/osm")
    assert r.status_code == 200 and r.json()["deleted"] is True
    assert not vectors.tiles_dir("osm").exists()
    assert engine.get("/api/vectors").json()["sets"] == []
    assert engine.get("/tiles/vector-sets/osm.json").status_code == 404
    assert engine.get("/arcgis/rest/services/osm/VectorTileServer").status_code == 404


@pytest.mark.skipif(not HAVE_PMTILES, reason="pmtiles package not installed")
def test_startup_pickup_queues_pending_sets(engine):
    vectors, vb, _s = _mods()
    _write_meta("a", kind="basemap", source="source.pmtiles")
    _make_pmtiles(vectors.set_dir("a") / "source.pmtiles", compressed=True)
    _write_meta("b", state="downloading")
    assert vb.needs_build(vectors.read_meta("a")) and not vb.needs_build(vectors.read_meta("b"))
    assert vb.queue_pending() == ["a"]
    assert vb.wait_idle(60)
    assert vectors.read_build("a")["state"] == "done"
    assert not vb.needs_build(vectors.read_meta("a"))            # same source: not again
    assert vb.queue_pending() == []
    # a failed build of the same source is not retried automatically
    vectors.write_json_atomic(vectors.tiles_dir("a") / "build.json",
                              {**vectors.read_build("a"), "state": "error"})
    assert not vb.needs_build(vectors.read_meta("a"))
    # a new source file -> rebuilt
    src = vectors.set_dir("a") / "source.pmtiles"
    _make_pmtiles(src, compressed=False)
    import os
    os.utime(src, ns=(time.time_ns(), time.time_ns() + 10**9))
    assert vb.needs_build(vectors.read_meta("a"))


def test_overlay_style_borders_and_import(engine, assets):
    vectors, vb, vs = _mods()
    vl = [{"id": "admin0", "fields": {"name": "String", "name_ar": "String", "name_en": "String"},
           "minzoom": 0, "maxzoom": 13, "geometry_type": "polygon"},
          {"id": "admin0_label", "fields": {"name": "String", "name_ar": "String"}, "minzoom": 0,
           "maxzoom": 13, "geometry_type": "point"},
          {"id": "admin1", "fields": {"name": "String"}, "minzoom": 3, "maxzoom": 13, "geometry_type": "polygon"}]
    layers = vs.overlay_layers("b", "borders", vl, "ar", "light")
    ids = [l["id"] for l in layers]
    assert "b-admin0" in ids and "b-admin1" in ids and "b-admin0_label" in ids
    assert ids.index("b-admin0") > ids.index("b-admin1")         # country border on top
    label = next(l for l in layers if l["id"] == "b-admin0_label")
    assert label["layout"]["text-field"] == ["coalesce", ["get", "name_ar"], ["get", "name"]]
    assert label["layout"]["text-font"] == ["Noto Sans Regular"]
    vl2 = [{"id": "roads", "fields": {"name": "String"}, "geometry_type": "line", "minzoom": 0},
           {"id": "wells", "fields": {"name_en": "String"}, "geometry_type": "point", "minzoom": 0},
           {"id": "parcels", "fields": {}, "geometry_type": "polygon", "minzoom": 2}]
    layers = vs.overlay_layers("imp", "import", vl2, "en", "dark")
    types = {l["id"]: l["type"] for l in layers}
    assert types == {"imp-roads": "line", "imp-wells": "circle", "imp-parcels-fill": "fill",
                     "imp-parcels-outline": "line", "imp-roads-label": "symbol", "imp-wells-label": "symbol"}
    assert all(l["source"] == "imp" for l in layers)


def test_arcgis_safe_labels(engine):
    _v, _vb, vs = _mods()
    layers = [{"id": "x", "type": "symbol", "source": "esri", "layout": {
        "text-field": ["format", ["get", "name"], {}], "symbol-placement": "line",
        "text-font": ["case", ["==", ["get", "script"], "Devanagari"], ["literal", ["Noto Sans Devanagari Regular v1"]],
                      ["literal", ["Noto Sans Medium"]]]}},
              {"id": "y", "type": "line", "source": "esri"},
              {"id": "shield", "type": "symbol", "layout": {"text-field": ["get", "ref"]}}]
    out = vs.arcgis_safe(layers, "ar", basemap=True)
    assert out[0]["layout"]["text-field"] == ["coalesce", ["get", "name:ar"], ["get", "name"]]
    assert out[2]["layout"]["text-field"] == ["get", "ref"]                # simple fields kept
    assert out[0]["layout"]["text-font"] == ["Noto Sans Medium"]
    assert out[0]["layout"]["symbol-placement"] == "line" and out[1] == layers[1]
    assert layers[0]["layout"]["text-field"][0] == "format"          # input untouched


# ---- Planetiler (real build; engine image) ------------------------------------

GEOJSON_ADMIN0 = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "properties": {"name": "Testland", "name_en": "Testland", "name_ar": "أرض الاختبار",
                                       "iso": "TST", "level": 0, "pop": 12},
     "geometry": {"type": "Polygon", "coordinates": [[[46.1, 24.1], [46.9, 24.1], [46.9, 24.9], [46.1, 24.9],
                                                      [46.1, 24.1]]]}}]}
GEOJSON_ADMIN1 = {"type": "FeatureCollection", "features": [
    {"type": "Feature", "properties": {"name": f"Region {i}", "name_en": f"Region {i}", "name_ar": None,
                                       "iso": f"TST-{i}", "level": 1},
     "geometry": {"type": "Polygon", "coordinates": [[[46.1 + i * 0.4, 24.1], [46.5 + i * 0.4, 24.1],
                                                      [46.5 + i * 0.4, 24.9], [46.1 + i * 0.4, 24.9],
                                                      [46.1 + i * 0.4, 24.1]]]}} for i in range(2)]}


def _make_gpkg(path: Path, tmp: Path) -> None:
    for i, (layer, fc) in enumerate((("admin0", GEOJSON_ADMIN0), ("admin1", GEOJSON_ADMIN1))):
        src = tmp / f"{layer}.geojson"
        src.write_text(json.dumps(fc), encoding="utf-8")
        cmd = ["ogr2ogr", "-f", "GPKG", str(path), str(src), "-nln", layer, "-nlt", "PROMOTE_TO_MULTI"]
        if i:
            cmd[1:1] = ["-update"]
        subprocess.run(cmd, check=True, capture_output=True)


@pytest.mark.skipif(not HAVE_OGR, reason="ogr2ogr (gdal-bin) not installed")
def test_inspect_gpkg(engine, tmp_path):
    _v, vb, _s = _mods()
    gpkg = tmp_path / "t.gpkg"
    _make_gpkg(gpkg, tmp_path)
    info = vb.inspect_gpkg(gpkg)
    assert set(info) == {"admin0", "admin1"}
    assert info["admin0"]["geometry"] == "polygon" and info["admin0"]["features"] == 1
    assert info["admin1"]["features"] == 2
    assert info["admin0"]["fields"]["name_ar"] == "String" and info["admin0"]["fields"]["level"] == "Number"
    assert info["admin0"]["bbox"] == pytest.approx([46.1, 24.1, 46.9, 24.9])


@pytest.mark.skipif(not (HAVE_OGR and shutil.which("java")), reason="needs ogr2ogr + java")
def test_planetiler_borders_build(engine, assets, tmp_path):
    vectors, vb, vs = _mods()
    if not vb.planetiler_available():
        pytest.skip("Planetiler jar not installed (PLANETILER_JAR)")
    _write_meta("brd", kind="borders", provider="borders", maxzoom=7,
                layers=[{"id": "admin0", "geometry": "polygon", "features": 1, "minzoom": 0, "label": "name"},
                        {"id": "admin1", "geometry": "polygon", "features": 2, "minzoom": 3, "label": "name"}])
    _make_gpkg(vectors.set_dir("brd") / "source.gpkg", tmp_path)
    build = _build_now("brd")
    assert build["state"] == "done", build
    assert build["tool"].startswith("planetiler") and build["tiles"] > 0
    assert build["maxzoom"] == 7 and build["zooms"][0] == 0 and build["zooms"][-1] == 7
    assert build["maxTileBytes"] > 0 and build["warnings"] == []
    ids = {l["id"]: l for l in build["vector_layers"]}
    assert set(ids) == {"admin0", "admin0_label", "admin1", "admin1_label"}
    assert ids["admin1"]["minzoom"] == 3 and ids["admin0_label"]["geometry_type"] == "point"
    assert "pop" in ids["admin0"]["fields"] and "pop" not in ids["admin0_label"]["fields"]
    # every tile gzip; z7 tile over the polygon holds the layers + Arabic name
    root = vectors.tiles_dir("brd")
    files = list(root.rglob("*.pbf"))
    assert files and all(f.read_bytes()[:2] == b"\x1f\x8b" for f in files)
    raw = gzip.decompress((root / "7" / "80" / "55.pbf").read_bytes())
    assert b"admin0" in raw and b"admin1_label" in raw and "أرض الاختبار".encode() in raw
    z2 = gzip.decompress((root / "2" / "2" / "1.pbf").read_bytes())
    assert b"admin0" in z2 and b"admin1" not in z2.replace(b"admin1_label", b"")   # admin1 from z3
    assert not (root / "metadata.json").exists()
    assert not list(vectors.VECTOR_TILES_ROOT.glob(".work-*"))
    st = engine.get("/tiles/vector-sets/brd/style.json?lang=ar").json()
    assert any(l["id"] == "brd-admin0_label" for l in st["layers"])
    vts = engine.get("/arcgis/rest/services/brd/VectorTileServer").json()
    assert len(vts["tileInfo"]["lods"]) == 8
