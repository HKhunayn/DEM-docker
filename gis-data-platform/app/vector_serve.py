"""ENGINE: vector sets - PUBLIC read-only serving metadata (TileJSON,
MapLibre style, ArcGIS VectorTileServer + root.json) and the API-port
fallback for tiles. nginx serves the tile files itself (gis-tiles.conf);
the build queue / internal API is app/vector_build.py.
See docs/vector-contract.md.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import vectors

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}
_META_CACHE = "no-cache"           # metadata changes with every build
_TILE_CACHE = "public, max-age=3600"
_EMPTY_CACHE = "public, max-age=300"
FONT = "Noto Sans Regular"
LANGS = ("en", "ar")
FLAVORS = ("light", "dark")

# ArcGIS 512-px tiling scheme (same numbers as Esri's World_Basemap_v2
# VectorTileServer): level 0 = one 512 px tile for the world.
_ORIGIN = 20037508.342787
_RES0_512 = 78271.51696402048        # 156543.03392804097 / 2
_SCALE0_512 = 295828763.7957775      # 591657527.591555 / 2 (96 dpi)
_R = 6378137.0
_MAX_LAT = 85.0511287798066
_WEB_MERCATOR = {"wkid": 102100, "latestWkid": 3857}


def assets_root() -> Path:
    return Path(os.environ.get("GIS_VECTOR_ASSETS", "/opt/vector-assets"))


def _finite(obj: Any) -> Any:
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _finite(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_finite(v) for v in obj]
    return obj


def _json(data: Any, cache: str = _META_CACHE) -> JSONResponse:
    return JSONResponse(_finite(data), headers={"Cache-Control": cache})


def _base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def served_build(name: str) -> dict[str, Any] | None:
    """The build whose tiles are on disk now: build.json when done, else the
    last good build kept while a rebuild is queued/running/failed."""
    build = vectors.read_build(name)
    if not isinstance(build, dict):
        return None
    if build.get("state") == "done":
        return build
    last = build.get("lastDone")
    return last if isinstance(last, dict) and last.get("state") == "done" else None


def _served(name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """(vector.json, served build) or 404."""
    if not vectors.valid_name(name):
        raise HTTPException(status_code=404, detail="vector set not found", headers=_NO_STORE)
    meta = vectors.read_meta(name)
    build = served_build(name)
    if meta is None or build is None:
        raise HTTPException(status_code=404, detail="vector set not found or not built yet", headers=_NO_STORE)
    meta["name"] = name
    return meta, build


def _bounds(meta: dict[str, Any], build: dict[str, Any]) -> list[float]:
    for cand in (build.get("bounds"), meta.get("bbox")):
        try:
            b = [float(v) for v in cand]  # type: ignore[union-attr]
        except (TypeError, ValueError):
            continue
        if len(b) == 4 and all(math.isfinite(v) for v in b) and b[0] < b[2] and b[1] < b[3]:
            return [max(-180.0, b[0]), max(-_MAX_LAT, b[1]), min(180.0, b[2]), min(_MAX_LAT, b[3])]
    return [-180.0, -_MAX_LAT, 180.0, _MAX_LAT]


def _zooms(build: dict[str, Any]) -> tuple[int, int]:
    minzoom = int(build.get("minzoom") or 0)
    maxzoom = int(build.get("maxzoom") if build.get("maxzoom") is not None else 14)
    return minzoom, max(minzoom, maxzoom)


def _urls(base: str, name: str) -> dict[str, str]:
    return {"tilejson": f"{base}/tiles/vector-sets/{name}.json",
            "style": f"{base}/tiles/vector-sets/{name}/style.json",
            "arcgis": f"{base}/arcgis/rest/services/{name}/VectorTileServer",
            "tiles": f"{base}/tiles/vector-sets/{name}/{{z}}/{{x}}/{{y}}.pbf"}


def built_sets() -> list[tuple[dict[str, Any], dict[str, Any]]]:
    out = []
    for meta in vectors.list_sets():
        build = served_build(meta["name"])
        if build is not None:
            out.append((meta, build))
    return out


# ---- list + TileJSON ----------------------------------------------------------

@router.get("/api/vectors")
def list_vectors(request: Request) -> JSONResponse:
    base = _base(request)
    sets = []
    for meta, build in built_sets():
        name = meta["name"]
        minzoom, maxzoom = _zooms(build)
        urls = _urls(base, name)
        sets.append({"name": name, "kind": meta.get("kind"), "label": meta.get("label") or name,
                     "bbox": _bounds(meta, build), "minzoom": minzoom, "maxzoom": maxzoom,
                     "attribution": meta.get("attribution") or "",
                     "layers": build.get("vector_layers") or [],
                     "tilejson": urls["tilejson"], "style": urls["style"], "arcgis": urls["arcgis"],
                     "updated": build.get("finished") or meta.get("updated")})
    return _json({"sets": sets}, "no-store")


def tilejson(meta: dict[str, Any], build: dict[str, Any], base: str) -> dict[str, Any]:
    name = meta["name"]
    minzoom, maxzoom = _zooms(build)
    w, s, e, n = _bounds(meta, build)
    span = max(e - w, (n - s) * 1.5, 1e-6)
    center_zoom = max(minzoom, min(maxzoom, int(math.floor(math.log2(360.0 / span)))))
    return {"tilejson": "3.0.0", "name": meta.get("label") or name, "scheme": "xyz",
            "tiles": [_urls(base, name)["tiles"]], "minzoom": minzoom, "maxzoom": maxzoom,
            "bounds": [w, s, e, n], "center": [(w + e) / 2, (s + n) / 2, center_zoom],
            "vector_layers": build.get("vector_layers") or [],
            "attribution": meta.get("attribution") or "",
            "version": str(build.get("finished") or "")}


@router.get("/tiles/vector-sets/{name}.json")
def vector_tilejson(name: str, request: Request) -> JSONResponse:
    meta, build = _served(name)
    return _json(tilejson(meta, build, _base(request)))


# ---- styles -----------------------------------------------------------------

def _lang(value: str | None) -> str:
    return value if value in LANGS else "en"


def _flavor(value: str | None) -> str:
    return value if value in FLAVORS else "light"


def _text_field(fields: dict[str, Any], lang: str, label: str | None = None) -> Any:
    order = ["name_ar", "name", "name_en"] if lang == "ar" else ["name_en", "name", "name_ar"]
    if label and label not in order:
        order.insert(1, label)
    present = [f for f in order if f in fields]
    if not present:
        return None
    if len(present) == 1:
        return ["get", present[0]]
    return ["coalesce", *[["get", f] for f in present]]


_PALETTE = {"light": ["#d7263d", "#1b998b", "#2e86ab", "#f46036", "#7b2cbf", "#3a5a40", "#c2185b", "#5c6bc0"],
            "dark": ["#ff6b81", "#4fd1c5", "#63b3ed", "#fbb36b", "#c084fc", "#9ae6b4", "#f687b3", "#a3bffa"]}
_BORDER = {"light": {"admin0": "#6b2d8f", "admin1": "#8a5a9e", "admin2": "#a98bb5", "casing": "#ffffff",
                     "text": "#3b1d4f", "halo": "#ffffff"},
           "dark": {"admin0": "#e0b3ff", "admin1": "#c9a3e0", "admin2": "#a98bb5", "casing": "#1a1a1a",
                    "text": "#f3e8ff", "halo": "#111111"}}


def _symbol(set_name: str, layer: dict[str, Any], text: Any, minzoom: int, size: Any,
            color: str, halo: str, placement: str = "point") -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": f"{set_name}-{layer['id']}", "type": "symbol", "source": set_name, "source-layer": layer["id"],
        "minzoom": minzoom,
        "layout": {"text-field": text, "text-font": [FONT], "text-size": size, "text-max-width": 8,
                   "symbol-placement": placement},
        "paint": {"text-color": color, "text-halo-color": halo, "text-halo-width": 1.5},
    }
    if placement == "point":
        out["layout"]["text-padding"] = 4
    return out


def _border_level(layer_id: str) -> int | None:
    base = layer_id[:-6] if layer_id.endswith("_label") else layer_id
    if base in ("admin0", "admin1", "admin2"):
        return int(base[-1])
    return None


def overlay_layers(set_name: str, kind: str, vector_layers: list[dict[str, Any]], lang: str,
                   flavor: str, labels: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Generated MapLibre layers for borders / imported sets."""
    labels = labels or {}
    out: list[dict[str, Any]] = []
    symbols: list[dict[str, Any]] = []
    colors = _PALETTE[flavor]
    b = _BORDER[flavor]
    by_id = {v.get("id"): v for v in vector_layers}
    for i, layer in enumerate(vector_layers):
        lid = str(layer.get("id"))
        fields = layer.get("fields") or {}
        geom = layer.get("geometry_type")
        minzoom = int(layer.get("minzoom") or 0)
        level = _border_level(lid) if kind == "borders" else None
        is_label = lid.endswith("_label") and lid[:-6] in by_id
        if is_label:
            text = _text_field(fields, lang, labels.get(lid[:-6]))
            if text is None:
                continue
            if level is not None:
                start = {0: max(minzoom, 2), 1: max(minzoom, 5), 2: max(minzoom, 9)}[level]
                size = {0: ["interpolate", ["linear"], ["zoom"], 2, 11, 6, 16],
                        1: ["interpolate", ["linear"], ["zoom"], 5, 10, 10, 14],
                        2: ["interpolate", ["linear"], ["zoom"], 9, 10, 13, 13]}[level]
                symbols.append(_symbol(set_name, {"id": lid}, text, start, size, b["text"], b["halo"]))
            else:
                symbols.append(_symbol(set_name, {"id": lid}, text, minzoom, 12, colors[i % len(colors)],
                                       b["halo"]))
            continue
        if level is not None:
            width = {0: ["interpolate", ["linear"], ["zoom"], 0, 0.8, 6, 2, 12, 3.5],
                     1: ["interpolate", ["linear"], ["zoom"], 3, 0.5, 8, 1.4, 12, 2.5],
                     2: ["interpolate", ["linear"], ["zoom"], 6, 0.4, 12, 1.4]}[level]
            if level == 0:
                out.append({"id": f"{set_name}-{lid}-casing", "type": "line", "source": set_name,
                            "source-layer": lid, "minzoom": minzoom,
                            "layout": {"line-join": "round", "line-cap": "round"},
                            "paint": {"line-color": b["casing"], "line-opacity": 0.6,
                                      "line-width": ["interpolate", ["linear"], ["zoom"], 0, 2, 6, 4, 12, 6.5]}})
            line: dict[str, Any] = {"id": f"{set_name}-{lid}", "type": "line", "source": set_name,
                                    "source-layer": lid, "minzoom": minzoom,
                                    "layout": {"line-join": "round", "line-cap": "round"},
                                    "paint": {"line-color": b[f"admin{level}"], "line-width": width}}
            if level > 0:
                line["layout"]["line-cap"] = "butt"
                line["paint"]["line-dasharray"] = [3, 2] if level == 1 else [2, 2]
            out.append(line)
            continue
        color = colors[i % len(colors)]
        if geom == "polygon":
            out.append({"id": f"{set_name}-{lid}-fill", "type": "fill", "source": set_name, "source-layer": lid,
                        "minzoom": minzoom, "paint": {"fill-color": color, "fill-opacity": 0.25}})
            out.append({"id": f"{set_name}-{lid}-outline", "type": "line", "source": set_name,
                        "source-layer": lid, "minzoom": minzoom,
                        "paint": {"line-color": color, "line-width": 1.2}})
        elif geom == "line":
            out.append({"id": f"{set_name}-{lid}", "type": "line", "source": set_name, "source-layer": lid,
                        "minzoom": minzoom, "layout": {"line-join": "round", "line-cap": "round"},
                        "paint": {"line-color": color, "line-width": ["interpolate", ["linear"], ["zoom"],
                                                                      minzoom, 1, 16, 3]}})
            text = _text_field(fields, lang, labels.get(lid))
            if text is not None:
                symbols.append(_symbol(set_name, {"id": f"{lid}"}, text, max(minzoom, 12), 11, color, b["halo"],
                                       placement="line"))
                symbols[-1]["id"] = f"{set_name}-{lid}-label"
        elif geom == "point":
            out.append({"id": f"{set_name}-{lid}", "type": "circle", "source": set_name, "source-layer": lid,
                        "minzoom": minzoom,
                        "paint": {"circle-color": color, "circle-radius": 4, "circle-stroke-color": b["halo"],
                                  "circle-stroke-width": 1}})
            text = _text_field(fields, lang, labels.get(lid))
            if text is not None:
                sym = _symbol(set_name, {"id": lid}, text, max(minzoom, 10), 11, color, b["halo"])
                sym["id"] = f"{set_name}-{lid}-label"
                sym["layout"]["text-offset"] = [0, 1.1]
                sym["layout"]["text-anchor"] = "top"
                symbols.append(sym)
        else:   # unknown geometry: draw it every way MapLibre filters by type
            out.append({"id": f"{set_name}-{lid}-fill", "type": "fill", "source": set_name, "source-layer": lid,
                        "minzoom": minzoom, "filter": ["==", ["geometry-type"], "Polygon"],
                        "paint": {"fill-color": color, "fill-opacity": 0.25}})
            out.append({"id": f"{set_name}-{lid}-line", "type": "line", "source": set_name, "source-layer": lid,
                        "minzoom": minzoom, "paint": {"line-color": color, "line-width": 1.2}})
            out.append({"id": f"{set_name}-{lid}-point", "type": "circle", "source": set_name,
                        "source-layer": lid, "minzoom": minzoom, "filter": ["==", ["geometry-type"], "Point"],
                        "paint": {"circle-color": color, "circle-radius": 4}})
    # borders: wider levels drawn last (on top)
    if kind == "borders":
        out.sort(key=lambda l: -(_border_level(l.get("source-layer", "")) or 0))
    return out + symbols


def basemap_layers(set_name: str, lang: str, flavor: str) -> list[dict[str, Any]]:
    path = assets_root() / "styles" / f"protomaps-{flavor}-{lang}.json"
    try:
        layers = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise HTTPException(status_code=503, detail=f"basemap style {path.name} is missing from the engine image",
                            headers=_NO_STORE)
    if isinstance(layers, dict):
        layers = layers.get("layers", [])
    out = []
    for layer in layers:
        layer = dict(layer)
        if "source" in layer:
            layer["source"] = set_name
        layer["id"] = f"{set_name}-{layer.get('id')}"
        if lang == "ar" and "text-font" in (layer.get("layout") or {}):
            # Noto Sans Italic has no Arabic glyphs: Arabic water labels would vanish
            layout = dict(layer["layout"])
            layout["text-font"] = json.loads(json.dumps(layout["text-font"]).replace("Noto Sans Italic", FONT))
            layer["layout"] = layout
        out.append(layer)
    return out


def _plain_font(font: Any) -> list[str]:
    if isinstance(font, list) and font and all(isinstance(f, str) for f in font):
        return font
    text = json.dumps(font)
    for name in ("Noto Sans Medium", "Noto Sans Italic"):
        if name in text:
            return [name]
    return [FONT]


def _simple_field(value: Any) -> bool:
    """A text-field ArcGIS handles: a string, ["get", key] or a coalesce of those."""
    if isinstance(value, str):
        return True
    if isinstance(value, list) and len(value) == 2 and value[0] == "get" and isinstance(value[1], str):
        return True
    return isinstance(value, list) and len(value) > 1 and value[0] == "coalesce" \
        and all(_simple_field(v) for v in value[1:])


def arcgis_safe(layers: list[dict[str, Any]], lang: str, basemap: bool) -> list[dict[str, Any]]:
    """ArcGIS Maps SDK (4.34) drops EVERY layer of a style whose symbol
    layers use `format` / `is-supported-script` text-fields or expression
    text-fonts (Protomaps' multi-script labels): measured - only the grey
    background rendered. Labels become a plain coalesce of the localized
    name and text-font a literal font stack; MapLibre keeps the original."""
    field = ["coalesce", ["get", f"name:{lang}"], ["get", "name"]]
    out = []
    for layer in layers:
        if layer.get("type") != "symbol":
            out.append(layer)
            continue
        layer = dict(layer)
        layout = dict(layer.get("layout") or {})
        if "text-font" in layout:
            layout["text-font"] = _plain_font(layout["text-font"])
        if basemap and "text-field" in layout and not _simple_field(layout["text-field"]):
            layout["text-field"] = field
        layer["layout"] = layout
        out.append(layer)
    return out


def style(meta: dict[str, Any], build: dict[str, Any], base: str, lang: str, flavor: str,
          source_id: str | None = None, source_url: str | None = None, arcgis: bool = False) -> dict[str, Any]:
    """MapLibre style v8 for one set (source id = the set name unless given)."""
    name = meta["name"]
    sid = source_id or name
    kind = str(meta.get("kind") or "import")
    if kind == "basemap":
        layers = basemap_layers(sid, lang, flavor)
    else:
        labels = {str(l.get("id")): l["label"] for l in (meta.get("layers") or [])
                  if isinstance(l, dict) and isinstance(l.get("label"), str)}
        layers = overlay_layers(sid, kind, build.get("vector_layers") or [], lang, flavor, labels)
    if arcgis:
        layers = arcgis_safe(layers, lang, kind == "basemap")
    if source_id:
        # layer ids stay "<set>-..." so the same ids work in both styles
        for layer in layers:
            if layer["id"].startswith(f"{sid}-") and sid != name:
                layer["id"] = f"{name}-" + layer["id"][len(sid) + 1:]
    minzoom, maxzoom = _zooms(build)
    return {
        "version": 8,
        "name": meta.get("label") or name,
        "metadata": {"gis:set": name, "gis:kind": kind, "gis:lang": lang, "gis:flavor": flavor},
        "glyphs": f"{base}/tiles/vector-assets/fonts/{{fontstack}}/{{range}}.pbf",
        "sprite": f"{base}/tiles/vector-assets/sprites/v4/{flavor}",
        "sources": {sid: {"type": "vector", "url": source_url or _urls(base, name)["tilejson"],
                          "minzoom": minzoom, "maxzoom": maxzoom,
                          "attribution": meta.get("attribution") or ""}},
        "layers": layers,
    }


@router.get("/tiles/vector-sets/{name}/style.json")
def vector_style(name: str, request: Request, lang: str = "en", flavor: str = "light") -> JSONResponse:
    meta, build = _served(name)
    return _json(style(meta, build, _base(request), _lang(lang), _flavor(flavor)))


# ---- ArcGIS VectorTileServer --------------------------------------------------

def _mercator(lon: float, lat: float) -> tuple[float, float]:
    lat = max(-_MAX_LAT, min(_MAX_LAT, lat))
    return math.radians(lon) * _R, math.log(math.tan(math.pi / 4 + math.radians(lat) / 2)) * _R


def vectortileserver_json(meta: dict[str, Any], build: dict[str, Any]) -> dict[str, Any]:
    name = meta["name"]
    w, s, e, n = _bounds(meta, build)
    xmin, ymin = _mercator(w, s)
    xmax, ymax = _mercator(e, n)
    extent = {"xmin": xmin, "ymin": ymin, "xmax": xmax, "ymax": ymax, "spatialReference": _WEB_MERCATOR}
    minzoom, maxzoom = _zooms(build)
    return {
        "currentVersion": 11.1,
        "name": name,
        "copyrightText": meta.get("attribution") or "",
        "capabilities": "TilesOnly",
        "tiles": ["tile/{z}/{y}/{x}.pbf"],
        "defaultStyles": "resources/styles",
        "exportTilesAllowed": False,
        "initialExtent": extent,
        "fullExtent": extent,
        "minScale": 0,
        "maxScale": 0,
        "tileInfo": {
            "rows": 512, "cols": 512, "dpi": 96, "format": "pbf",
            "origin": {"x": -_ORIGIN, "y": _ORIGIN},
            "spatialReference": _WEB_MERCATOR,
            "lods": [{"level": z, "resolution": _RES0_512 / 2 ** z, "scale": _SCALE0_512 / 2 ** z}
                     for z in range(0, maxzoom + 1)],
        },
        "maxzoom": maxzoom,
        "minLOD": minzoom,
        "maxLOD": maxzoom,
        "resourceInfo": {"styleVersion": 8, "tileCompression": "gzip",
                         "cacheInfo": {"storageInfo": {"packetSize": 128, "storageFormat": "compactV2"}}},
    }


@router.get("/arcgis/rest/services/{name}/VectorTileServer")
@router.get("/arcgis/rest/services/{name}/VectorTileServer/")
def arcgis_vectortileserver(name: str) -> JSONResponse:
    meta, build = _served(name)
    return _json(vectortileserver_json(meta, build))


@router.get("/arcgis/rest/services/{name}/VectorTileServer/resources/styles")
@router.get("/arcgis/rest/services/{name}/VectorTileServer/resources/styles/")
@router.get("/arcgis/rest/services/{name}/VectorTileServer/resources/styles/root.json")
def arcgis_root_style(name: str, request: Request, lang: str = "en", flavor: str = "light") -> JSONResponse:
    """root.json: ArcGIS convention - one source "esri" whose url is the
    service ("../../" relative to .../resources/styles/root.json); glyphs and
    sprite absolute."""
    meta, build = _served(name)
    data = style(meta, build, _base(request), _lang(lang), _flavor(flavor), source_id="esri", source_url="../../",
                 arcgis=True)
    data["sources"]["esri"] = {"type": "vector", "url": "../../"}
    return _json(data)


# ---- tiles (nginx serves these; API-port fallback with the same headers) -----

def _tile(name: str, z: int, x: int, y: int) -> Response:
    if not vectors.valid_name(name) or not (0 <= z <= 24 and 0 <= x < 2 ** z and 0 <= y < 2 ** z):
        return Response(status_code=204, headers={"Cache-Control": _EMPTY_CACHE})
    path = vectors.tiles_dir(name) / str(z) / str(x) / f"{y}.pbf"
    if not path.is_file():
        return Response(status_code=204, headers={"Cache-Control": _EMPTY_CACHE})
    return FileResponse(path, media_type="application/x-protobuf",
                        headers={"Content-Encoding": "gzip", "Cache-Control": _TILE_CACHE})


@router.get("/tiles/vector-sets/{name}/{z}/{x}/{y}.pbf")
def vector_tile(name: str, z: int, x: int, y: int) -> Response:
    return _tile(name, z, x, y)


@router.get("/arcgis/rest/services/{name}/VectorTileServer/tile/{z}/{y}/{x}")
def arcgis_vector_tile(name: str, z: int, y: int, x: str) -> Response:
    col = x[:-4] if x.endswith(".pbf") else x
    if not col.isdigit():
        return Response(status_code=204, headers={"Cache-Control": _EMPTY_CACHE})
    return _tile(name, z, int(col), y)


def directory_entries() -> list[dict[str, str]]:
    """ArcGIS REST directory entries (/arcgis/rest/services)."""
    return [{"name": meta["name"], "type": "VectorTileServer"} for meta, _b in built_sets()]
