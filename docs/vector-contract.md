# Vector sets — contract (data-platform ⇄ engine ⇄ viewers)

Vector sets are the third data kind next to elevation areas and imagery sets:
**borders** (admin boundaries), **basemap** (full OSM vector basemap) and
**import** (the user's own files). Same architecture as everything else:
the data-platform (:5100, local) downloads/imports, the engine builds tiles
ONCE and nginx serves files; Python never runs per tile.

## Tools (chosen by benchmark on this host, `C:\Users\hisham\Documents\DEM\vector-bench\results.tsv`)

| job | tool | measured (16 CPU / 16 GB container) |
|---|---|---|
| borders (geoBoundaries + Natural Earth, Saudi bbox, z0-13, 221k tiles) | **Planetiler** (generate-custom YAML) | 7.2 s / 1.3 GB RSS  (tippecanoe 47.8 s, GDAL MVT 440 s; same output size with the same attributes) |
| import (1.34 M buildings + 1.62 M roads, z0-14) | **Planetiler** | 31 s / 4.7 GB  (tippecanoe 233 s) — but Planetiler keeps every feature: 1.2 MB worst tile vs 0.48 MB → size rules below are REQUIRED |
| OSM basemap Saudi z0-14 | **Protomaps daily build, `pmtiles extract --bbox`** + explode to files | 38 s download + 5.7 s explode, 70 MB RSS, complete incl. ocean. (Planetiler OSM 156 s/9.9 GB, tilemaker 11 s/1.4 GB, BOTH need osmdata.openstreetmap.de water polygons, which are unreachable from this network → no sea) |

## Names, paths (shared volume `/app/data`)

- set name: `^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$`, unique across vector sets.
- `data/vector/<name>/vector.json` — written by the DATA-PLATFORM (atomic: tmp + os.replace):
  ```json
  {"name": "sau_borders", "kind": "borders|basemap|import", "provider": "borders|protomaps|import",
   "label": "Borders — geoBoundaries + Natural Earth", "bbox": [w,s,e,n], "minzoom": 0, "maxzoom": 13,
   "attribution": "...", "license": "...", "state": "downloading|downloaded|error",
   "error": null, "created": "ISO", "updated": "ISO",
   "source": "source.gpkg | source.pmtiles", "sourceBytes": 123,
   "layers": [{"id": "admin0", "geometry": "polygon|line|point", "features": 1, "minzoom": 0, "label": "name"}],
   "build": {"date": "20261103"}   // basemap: Protomaps build used
  }
  ```
  `layers` is required for kind borders/import (from the GeoPackage), absent for basemap.
- `data/vector/<name>/source.gpkg` (borders/import, EPSG:4326, one table per layer) or `source.pmtiles` (basemap).
- `data/tiles/vector/<name>/<z>/<x>/<y>.pbf` — engine output, **gzip-compressed MVT** on disk (Planetiler default
  tile compression; Protomaps tiles are already gzip). nginx serves them with `Content-Encoding: gzip`.
- `data/tiles/vector/<name>/build.json` — written by the ENGINE:
  ```json
  {"state": "queued|building|done|error", "started": "ISO", "finished": "ISO", "tool": "planetiler 0.x|pmtiles-explode",
   "tiles": 1, "bytes": 1, "maxTileBytes": 1, "minzoom": 0, "maxzoom": 13, "bounds": [w,s,e,n],
   "vector_layers": [{"id": "admin0", "fields": {"name": "String"}, "minzoom": 0, "maxzoom": 13, "geometry_type": "polygon"}],
   "sourceSignature": "<size>-<mtime_ns of the source file>", "error": null, "log": ["last lines"]}
  ```
  The engine builds into `data/tiles/vector/.staging-<name>-<ts>/` and swaps it in with os.replace; the old
  directory goes to `cleanup.move_to_trash()` (app/cleanup.py) + `cleanup.purge_async()`.
- Static assets baked into the ENGINE image (not the volume): `/opt/vector-assets/fonts/<fontstack>/<range>.pbf`
  (protomaps/basemaps-assets, pinned commit 028c18f713baecad011301ff7a69acc39bcc2ae7: "Noto Sans Regular",
  "Noto Sans Medium", "Noto Sans Italic" — include Arabic 1536-1791), `/opt/vector-assets/sprites/v4/{light,dark}{,@2x}.{json,png}`,
  `/opt/vector-assets/styles/protomaps-{light,dark}-{en,ar}.json` = layer arrays generated at image build by
  `@protomaps/basemaps@5.7.2` (`layers("protomaps", namedFlavor(flavor), {lang})`) in a node build stage.

## Borders source (data-platform)
- geoBoundaries gbOpen (CC BY 4.0) ADM0/ADM1/ADM2 for every country whose Natural Earth 10m polygon
  intersects the bbox (`https://www.geoboundaries.org/api/current/gbOpen/<ISO3>/<ADMn>/` → `gjDownloadURL`;
  prefer `simplifiedGeometryGeoJSON` only if the full one fails). Natural Earth 10m countries/states
  (public domain) downloaded once to `data/sources/naturalearth/` and used for: the country list, `name_ar`
  joins (NE `NAME_AR` / `name_ar`), and as the fallback for a country/level geoBoundaries lacks.
- Clipped to the bbox (`ogr2ogr -clipsrc`), written to `source.gpkg` tables `admin0`, `admin1`, `admin2`
  (MultiPolygon), fields: `name`, `name_en`, `name_ar` (may be null), `iso` (ISO3 / ISO 3166-2), `level` (int).
  Layer minzoom hints: admin0 0, admin1 3, admin2 6.

## Import (data-platform)
- Accepted: GeoPackage, Shapefile (.zip with .shp/.dbf/.shx/.prj), GeoJSON/GeoJSONSeq, KML/KMZ, FlatGeobuf,
  GeoParquet (if the image's GDAL has the driver — report what is supported from `ogrinfo --formats`), CSV with
  WKT or lon/lat columns. Upload `POST /api/vectors/import` (multipart: file, name, maxzoom optional) streamed to
  `data/incoming/` (max size = existing GIS_INGEST_MAX_BYTES), or JSON `{name, path}` for a file already in
  the allow-listed incoming dir (same rules as /api/ingest).
- Converted with `ogr2ogr -t_srs EPSG:4326 -nlt PROMOTE_TO_MULTI -makevalid` to `source.gpkg`, one table per source
  layer (sanitised ids `[a-z0-9_]`), bbox = data extent; `layers[]` filled from ogrinfo (geometry kind, feature count).

## Engine build rules
- Planetiler YAML generated per set from `vector.json.layers` + the GeoPackage fields (keep ≤ 24 string/number
  fields per layer; always keep name/name_en/name_ar/iso/level when present). Each polygon layer also gets a
  `<id>_label` point layer (point on surface) with the name fields, for labels. `--maxzoom` = set maxzoom (borders 13,
  import default 14), `--minzoom` 0, Java heap from setting `VECTOR_BUILD_MEM_GB` (default 4), threads from the
  existing `BUILD_MAX_WORKERS` setting if set.
- **Tile-size rule** (Planetiler does not thin): pick each layer's minzoom so the average features per tile at that
  zoom ≤ 2000 (density from features / bbox area), never above maxzoom; points get `min_size`-free thinning by
  minzoom only; after the build scan tile sizes and record `maxTileBytes`; a warning in build.json when any tile
  > 500 KB (gzip). Borders keep their minzoom hints.
- Basemap: `pmtiles` header → if tile compression is gzip copy bytes, else gzip them; write `z/x/y.pbf`; vector_layers from
  the pmtiles metadata.
- One build at a time (own queue/thread in the engine, independent of the DEM build lock); build.json is the state.
  At engine start: every `vector.json` with state `downloaded` and no `build.json` done for the same
  `sourceSignature` is queued (like autobuild).

## HTTP API

### Data-platform (127.0.0.1:5100, also under /fetch/ prefix — the router is mounted at both)
| method | path | body / result |
|---|---|---|
| GET | `/api/vectors/providers` | `{"providers":[{"id":"borders","kind":"borders","label","license","attribution","defaultMaxzoom":13,"levels":[0,1,2]},{"id":"protomaps","kind":"basemap","label","license":"ODbL","defaultMaxzoom":15,"build":"YYYYMMDD"|null},{"id":"import","kind":"import","formats":[...],"maxBytes":N}]}` |
| POST | `/api/vectors/jobs` | `{"name","provider":"borders"|"protomaps","bbox":[w,s,e,n],"minzoom"?,"maxzoom"?,"levels"?:[0,1,2]}` → 202 job snapshot (jobs.py kind `"vector"`, steps `("download","handoff")`) |
| POST | `/api/vectors/import` | multipart or JSON (above) → 202 job snapshot (steps `("convert","handoff")`) |
| GET | `/api/vectors` | `{"sets":[{...vector.json, "engine": <engine build status for it or null>, "urls":{"tilejson","style","arcgis"}}], "engine":{"running":bool}}` |
| POST | `/api/vectors/{name}/build` | re-hand-off → `{"state":"queued"|"engine-offline"}` |
| DELETE | `/api/vectors/{name}` | engine `DELETE /api/vector/{name}` (engine down → data-platform moves the tiles dir to the trash itself), then the source dir to the trash → `{"deleted":true,"message"}`; 409 while its download job runs |
Hand-off: `handoff.request("POST", "/api/vector/jobs", {"name": name})`; engine unreachable → vector.json stays
`downloaded` and the engine queues it when it starts.

### Engine — internal (engine:8787 only; nginx :5000 answers 403 for /api/vector/*)
| method | path | |
|---|---|---|
| POST | `/api/vector/jobs` | `{"name"}` → 202 `{"state":"queued"|"started","position":n}`; 404 unknown set; 409 source not downloaded |
| GET | `/api/vector/status` | `{"current":{"name","step","percent","elapsed","log":[...]}|null,"queue":[names],"sets":{name: build.json}}` |
| DELETE | `/api/vector/{name}` | cancel/dequeue, tiles dir → trash → `{"deleted":true}` |

### Engine — PUBLIC read-only (nginx :5000, also proxied by the viewer :3100)
| path | served by | |
|---|---|---|
| `GET /api/vectors` | FastAPI | `{"sets":[{"name","kind","label","bbox","minzoom","maxzoom","attribution","layers":[vector_layers],"tilejson","style","arcgis","updated"}]}` — built sets only, absolute URLs from the request host |
| `GET /tiles/vector-sets/{name}.json` | FastAPI | TileJSON 3.0.0: `tilejson, name, scheme:"xyz", tiles:[abs ".../tiles/vector-sets/{name}/{z}/{x}/{y}.pbf"], minzoom, maxzoom, bounds, center, vector_layers (with geometry_type), attribution` |
| `GET /tiles/vector-sets/{name}/style.json?lang=en|ar&flavor=light|dark` | FastAPI | MapLibre style v8, absolute `glyphs` = `.../tiles/vector-assets/fonts/{fontstack}/{range}.pbf`, `sprite` = `.../tiles/vector-assets/sprites/v4/<flavor>`, source id = the set name, `{"type":"vector","url": <TileJSON>}`. basemap → protomaps layers (source renamed); borders/import → generated overlay layers (lines per level / fill+outline / circles, labels from `name_ar` or `name`, font "Noto Sans Regular") |
| `GET /tiles/vector-sets/{name}/{z}/{x}/{y}.pbf` | **nginx file** | `Content-Type: application/x-protobuf`, `Content-Encoding: gzip`, CORS `*`, `Cache-Control: public, max-age=3600`; missing → **204** (no body, no Content-Encoding) |
| `GET /tiles/vector-assets/...` | **nginx file** from `/opt/vector-assets` | fonts (application/x-protobuf, NOT gzip-encoded unless the files are), sprites; CORS `*`, cache 1 day |
| `GET /arcgis/rest/services/{name}/VectorTileServer` (`?f=json`, `f=pjson`) | FastAPI | `{"currentVersion":11.1,"name","capabilities":"TilesOnly"` (flat tiles: NO "type":"indexedVector", NO "tileMap"), `"tiles":["tile/{z}/{y}/{x}.pbf"],"defaultStyles":"resources/styles","exportTilesAllowed":false,"initialExtent","fullExtent" (EPSG:3857 of bbox),"minScale","maxScale","tileInfo":{"rows":512,"cols":512,"dpi":96,"format":"pbf","origin":{"x":-20037508.342787,"y":20037508.342787},"spatialReference":{"wkid":102100,"latestWkid":3857},"lods":[0..maxzoom, 512-px resolutions]},"maxzoom","resourceInfo":{"styleVersion":8,"tileCompression":"gzip","cacheInfo":{"storageInfo":{"packetSize":128,"storageFormat":"compactV2"}}}}` |
| `GET /arcgis/rest/services/{name}/VectorTileServer/resources/styles/root.json` (+ `/resources/styles` → same) | FastAPI | the style.json with the source `{"type":"vector","url":"../../"}` (relative to root.json, ArcGIS convention) and absolute glyphs/sprite |
| `GET /arcgis/rest/services/{name}/VectorTileServer/tile/{z}/{y}/{x}.pbf` | **nginx file** `tiles/vector/{name}/{z}/{x}/{y}.pbf` | ArcGIS order level/row/col; same headers as above |
| `GET /arcgis/rest/services` | existing directory | also lists `{"name": set, "type": "VectorTileServer"}` |
The viewer's nginx (:3100) already proxies /api, /tiles, /arcgis → engine:80, GET only — no change needed there
beyond verifying.

## Viewers (gis-viewers)
- MapLibre: vector sets from `GET /api/vectors` (through the engine public port, like /api/imagery). UI "Vectors"
  panel: Basemap select (none | basemap sets) + Overlays checkboxes (borders/import sets) + Labels language
  (العربية / English). Basemap: style layers from its style.json inserted at the bottom (under hillshade; the
  colour-relief is hidden while a basemap is on, the hillshade stays as a multiply-like overlay); overlays above
  relief/imagery, below the outside-mask. `maplibregl.setRTLTextPlugin(<local asset from @mapbox/mapbox-gl-rtl-text@1.0.0>, true)`
  before the first map (no CDN).
- ArcGIS (4.34.8): `VectorTileLayer({url: set.arcgis})` (VectorTileServer) — basemap at the bottom of map.layers,
  overlays on top; drapes on the elevation in SceneView.
- Cesium (1.135, no native MVT): `src/cesiumVector.js` — an ImageryProvider that fetches the `.pbf` tiles,
  decodes them (`@mapbox/vector-tile` + `pbf`), and paints a simplified version of the set's style (fill/line/
  circle + canvas text labels; canvas shapes Arabic natively) on 512×512 canvases. Basemap at imagery index 1
  (above relief), overlays on top.
- Selection persisted in localStorage; same selection drives all three viewers.
