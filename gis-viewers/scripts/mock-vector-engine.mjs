// Dev-only mock of the engine's PUBLIC vector API (docs/vector-contract.md),
// for checking the viewers before the engine ships vector sets:
//   GET /api/vectors, /tiles/vector-sets/{name}.json, .../style.json?lang&flavor,
//   /tiles/vector-sets/{name}/{z}/{x}/{y}.pbf (gzip MVT, 204 when empty),
//   /tiles/vector-assets/{fonts,sprites}/... (fetched once from
//   protomaps.github.io/basemaps-assets, like the engine image bakes them),
//   /arcgis/rest/services/{name}/VectorTileServer (+ root.json, tile/z/y/x.pbf).
// Everything else is proxied (GET/HEAD only) to the real engine.
//
//   node scripts/mock-vector-engine.mjs            (port 5099, upstream :5000)
//   MOCK_PORT=5099 MOCK_UPSTREAM=http://127.0.0.1:5000 MOCK_PROTOMAPS_DIR=<dir with
//   protomaps-light-{en,ar}.json from @protomaps/basemaps layers()> node ...
//   then: VITE_PLATFORM_URL=http://127.0.0.1:5099 npx vite
import http from "node:http";
import {gzipSync} from "node:zlib";
import {readFileSync, existsSync} from "node:fs";
import {join} from "node:path";
import {encodeTile} from "./mvt-encode.mjs";

const PORT = Number(process.env.MOCK_PORT || 5099);
const UPSTREAM = (process.env.MOCK_UPSTREAM || "http://127.0.0.1:5000").replace(/\/$/, "");
const PROTOMAPS_DIR = process.env.MOCK_PROTOMAPS_DIR || "";
const ASSETS = "https://protomaps.github.io/basemaps-assets";
const EXTENT = 4096; const BUFFER = 64;

// ---- fixture data (lon/lat, outer rings counter-clockwise) ---------------
const box = (w, s, e, n) => [[[w, s], [e, s], [e, n], [w, n], [w, s]]];
const RIYADH = [46.4, 24.4, 47.1, 25.0];
const SETS = {
  mock_osm: {
    kind: "basemap", label: "Mock OSM basemap (Riyadh)", bbox: RIYADH, minzoom: 0, maxzoom: 14,
    attribution: "© OpenStreetMap (mock)",
    // Protomaps v4 tile schema (the style references all of them).
    vector_layers: ["boundaries", "buildings", "earth", "landcover", "landuse", "places", "pois", "roads", "transit", "water"]
      .map((id) => ({id, fields: {}})),
    layers: {
      earth: [{type: 3, props: {kind: "earth"}, coords: box(40, 20, 52, 30)}],
      water: [{type: 3, props: {kind: "lake", name: "Mock Lake", "name:ar": "بحيرة تجريبية"}, coords: box(46.55, 24.55, 46.62, 24.6)}],
      landuse: [{type: 3, props: {kind: "park", name: "King Abdullah Park", "name:ar": "حديقة الملك عبدالله"}, coords: box(46.7, 24.65, 46.76, 24.69)}],
      roads: [
        {type: 2, props: {kind: "highway", name: "King Fahd Road", "name:ar": "طريق الملك فهد", min_zoom: 5}, coords: [[[46.62, 24.5], [46.66, 24.7], [46.70, 24.9]]]},
        {type: 2, props: {kind: "major_road", name: "Olaya Street", "name:ar": "شارع العليا", min_zoom: 8}, coords: [[[46.6, 24.69], [46.8, 24.71]]]},
        {type: 2, props: {kind: "minor_road", name: "Side St", min_zoom: 12}, coords: [[[46.68, 24.66], [46.69, 24.72]]]},
      ],
      places: [
        {type: 1, props: {kind: "locality", name: "الرياض", "name:ar": "الرياض", "name:en": "Riyadh", min_zoom: 3, population_rank: 15, capital: "yes"}, coords: [[[46.7167, 24.6877]]]},
        {type: 1, props: {kind: "locality", name: "الدرعية", "name:ar": "الدرعية", "name:en": "Diriyah", min_zoom: 6, population_rank: 9}, coords: [[[46.5742, 24.7339]]]},
        {type: 1, props: {kind: "locality", name: "الخرج", "name:ar": "الخرج", "name:en": "Al Kharj", min_zoom: 5, population_rank: 10}, coords: [[[46.85, 24.45]]]},
      ],
      boundaries: [{type: 2, props: {kind: "region", kind_detail: 4}, coords: [[[46.4, 24.8], [47.1, 24.8]]]}],
    },
  },
  mock_borders: {
    kind: "borders", label: "Borders — mock geoBoundaries", bbox: [44, 22, 50, 27], minzoom: 0, maxzoom: 13,
    attribution: "geoBoundaries (CC BY 4.0) mock",
    layers: {
      admin0: [{type: 3, props: {name: "Saudi Arabia", name_en: "Saudi Arabia", name_ar: "السعودية", iso: "SAU", level: 0}, coords: box(44, 22, 50, 27)}],
      admin1: [
        {type: 3, props: {name: "Riyadh Region", name_en: "Riyadh Region", name_ar: "منطقة الرياض", iso: "SA-01", level: 1}, coords: box(44, 22, 47, 27)},
        {type: 3, props: {name: "Eastern Province", name_en: "Eastern Province", name_ar: "المنطقة الشرقية", iso: "SA-04", level: 1}, coords: box(47, 22, 50, 27)},
      ],
      admin0_label: [{type: 1, props: {name: "Saudi Arabia", name_en: "Saudi Arabia", name_ar: "السعودية"}, coords: [[[46.0, 23.2]]]}],
      admin1_label: [
        {type: 1, props: {name: "Riyadh Region", name_en: "Riyadh Region", name_ar: "منطقة الرياض"}, coords: [[[46.3, 24.95]]]},
        {type: 1, props: {name: "Eastern Province", name_en: "Eastern Province", name_ar: "المنطقة الشرقية"}, coords: [[[47.6, 24.95]]]},
      ],
    },
    vector_layers: [
      {id: "admin0", fields: {name: "String", name_en: "String", name_ar: "String", iso: "String", level: "Number"}, minzoom: 0, geometry_type: "polygon"},
      {id: "admin1", fields: {name: "String", name_en: "String", name_ar: "String", iso: "String", level: "Number"}, minzoom: 3, geometry_type: "polygon"},
      {id: "admin0_label", fields: {name: "String", name_en: "String", name_ar: "String"}, minzoom: 0, geometry_type: "point"},
      {id: "admin1_label", fields: {name: "String", name_en: "String", name_ar: "String"}, minzoom: 3, geometry_type: "point"},
    ],
  },
  mock_import: {
    kind: "import", label: "Imported wells (mock)", bbox: [46.5, 24.5, 46.9, 24.9], minzoom: 0, maxzoom: 14,
    attribution: "user import (mock)",
    layers: {
      wells: [
        {type: 1, props: {name: "Well A", name_ar: "بئر أ"}, coords: [[[46.6, 24.6]]]},
        {type: 1, props: {name: "Well B", name_ar: "بئر ب"}, coords: [[[46.8, 24.8]]]},
        {type: 1, props: {name: "Well C", name_ar: "بئر ج"}, coords: [[[46.7, 24.75]]]},
      ],
      tracks: [{type: 2, props: {name: "Desert track", name_ar: "مسار صحراوي"}, coords: [[[46.55, 24.55], [46.65, 24.62], [46.75, 24.6], [46.85, 24.85]]]}],
    },
    vector_layers: [
      {id: "wells", fields: {name: "String", name_ar: "String"}, minzoom: 0, geometry_type: "point"},
      {id: "tracks", fields: {name: "String", name_ar: "String"}, minzoom: 0, geometry_type: "line"},
    ],
  },
};
// A deliberately broken set (style 500, no VectorTileServer) to check the
// viewers' error feedback; MOCK_BROKEN=0 hides it.
if (process.env.MOCK_BROKEN !== "0") {
  SETS.mock_broken = {kind: "import", label: "Broken set (mock error)", bbox: [46.5, 24.5, 46.6, 24.6], minzoom: 0, maxzoom: 10,
    attribution: "", broken: true, layers: {}, vector_layers: []};
}
const UPDATED = new Date().toISOString();

// ---- tiles ----------------------------------------------------------------
function project(lon, lat, z, x, y) {
  const n = 2 ** z;
  const px = ((lon + 180) / 360) * n;
  const r = (lat * Math.PI) / 180;
  const py = ((1 - Math.log(Math.tan(r) + 1 / Math.cos(r)) / Math.PI) / 2) * n;
  return [Math.round((px - x) * EXTENT), Math.round((py - y) * EXTENT)];
}

// Sutherland-Hodgman against the buffered tile square.
function clipRing(ring) {
  const lo = -BUFFER; const hi = EXTENT + BUFFER;
  const edges = [
    [(p) => p[0] >= lo, (a, b) => [lo, a[1] + ((b[1] - a[1]) * (lo - a[0])) / (b[0] - a[0])]],
    [(p) => p[0] <= hi, (a, b) => [hi, a[1] + ((b[1] - a[1]) * (hi - a[0])) / (b[0] - a[0])]],
    [(p) => p[1] >= lo, (a, b) => [a[0] + ((b[0] - a[0]) * (lo - a[1])) / (b[1] - a[1]), lo]],
    [(p) => p[1] <= hi, (a, b) => [a[0] + ((b[0] - a[0]) * (hi - a[1])) / (b[1] - a[1]), hi]],
  ];
  let out = ring.slice(0, -1);
  for (const [inside, cut] of edges) {
    const input = out; out = [];
    for (let i = 0; i < input.length; i += 1) {
      const cur = input[i]; const prev = input[(i + input.length - 1) % input.length];
      if (inside(cur)) { if (!inside(prev)) out.push(cut(prev, cur)); out.push(cur); }
      else if (inside(prev)) out.push(cut(prev, cur));
    }
    if (!out.length) return null;
  }
  out = out.map(([a, b]) => [Math.round(a), Math.round(b)]);
  return out.length >= 3 ? [...out, out[0]] : null;
}

function makeTile(set, z, x, y) {
  const layers = [];
  for (const [name, features] of Object.entries(set.layers)) {
    const out = [];
    for (const f of features) {
      const rings = f.coords.map((ring) => ring.map(([lon, lat]) => project(lon, lat, z, x, y)));
      const xs = rings.flat().map((p) => p[0]); const ys = rings.flat().map((p) => p[1]);
      if (Math.max(...xs) < -BUFFER || Math.min(...xs) > EXTENT + BUFFER || Math.max(...ys) < -BUFFER || Math.min(...ys) > EXTENT + BUFFER) continue;
      if (f.type === 3) {
        const clipped = rings.map(clipRing).filter(Boolean);
        if (clipped.length) out.push({type: 3, properties: f.props, rings: clipped});
      } else {
        out.push({type: f.type, properties: f.props, rings});
      }
    }
    if (out.length) layers.push({name, features: out});
  }
  return layers.length ? gzipSync(encodeTile(layers)) : null;
}

// ---- styles (mirrors gis-data-platform/app/vector_serve.py overlay_layers) -----
function textField(fields, lang) {
  const order = lang === "ar" ? ["name_ar", "name", "name_en"] : ["name_en", "name", "name_ar"];
  const present = order.filter((f) => f in fields);
  if (!present.length) return null;
  return present.length === 1 ? ["get", present[0]] : ["coalesce", ...present.map((f) => ["get", f])];
}

function overlayLayers(sid, set, lang) {
  const out = []; const symbols = [];
  const palette = ["#d7263d", "#1b998b", "#2e86ab", "#f46036"];
  set.vector_layers.forEach((layer, i) => {
    const color = palette[i % palette.length];
    const sym = (id, text, minzoom, size, extra = {}) => ({id, type: "symbol", source: sid, "source-layer": layer.id, minzoom,
      layout: {"text-field": text, "text-font": ["Noto Sans Regular"], "text-size": size, "text-max-width": 8, ...extra},
      paint: {"text-color": "#3b1d4f", "text-halo-color": "#ffffff", "text-halo-width": 1.5}});
    if (layer.id.endsWith("_label")) {
      const text = textField(layer.fields, lang);
      if (text) symbols.push(sym(`${sid}-${layer.id}`, text, layer.minzoom, ["interpolate", ["linear"], ["zoom"], 2, 11, 6, 16]));
      return;
    }
    const level = /^admin(\d)$/.exec(layer.id)?.[1];
    if (set.kind === "borders" && level !== undefined) {
      if (level === "0") out.push({id: `${sid}-${layer.id}-casing`, type: "line", source: sid, "source-layer": layer.id, minzoom: layer.minzoom,
        layout: {"line-join": "round", "line-cap": "round"}, paint: {"line-color": "#ffffff", "line-opacity": 0.6, "line-width": ["interpolate", ["linear"], ["zoom"], 0, 2, 6, 4, 12, 6.5]}});
      const line = {id: `${sid}-${layer.id}`, type: "line", source: sid, "source-layer": layer.id, minzoom: layer.minzoom,
        layout: {"line-join": "round", "line-cap": "round"}, paint: {"line-color": level === "0" ? "#6b2d8f" : "#8a5a9e", "line-width": ["interpolate", ["linear"], ["zoom"], 0, 0.8, 6, 2, 12, 3.5]}};
      if (level !== "0") { line.layout["line-cap"] = "butt"; line.paint["line-dasharray"] = [3, 2]; }
      out.push(line);
      return;
    }
    if (layer.geometry_type === "line") {
      out.push({id: `${sid}-${layer.id}`, type: "line", source: sid, "source-layer": layer.id, minzoom: layer.minzoom,
        layout: {"line-join": "round", "line-cap": "round"}, paint: {"line-color": color, "line-width": ["interpolate", ["linear"], ["zoom"], 0, 1, 16, 3]}});
    } else if (layer.geometry_type === "point") {
      out.push({id: `${sid}-${layer.id}`, type: "circle", source: sid, "source-layer": layer.id, minzoom: layer.minzoom,
        paint: {"circle-color": color, "circle-radius": 4, "circle-stroke-color": "#ffffff", "circle-stroke-width": 1}});
      const text = textField(layer.fields, lang);
      if (text) symbols.push(sym(`${sid}-${layer.id}-label`, text, Math.max(layer.minzoom, 8), 12, {"text-offset": [0, 1.1], "text-anchor": "top"}));
    }
  });
  return [...out, ...symbols];
}

function basemapLayers(sid, lang) {
  const file = join(PROTOMAPS_DIR, `protomaps-light-${lang}.json`);
  if (!PROTOMAPS_DIR || !existsSync(file)) throw new Error(`set MOCK_PROTOMAPS_DIR (missing ${file})`);
  return JSON.parse(readFileSync(file, "utf8")).map((layer) => ({...layer, id: `${sid}-${layer.id}`, ...(layer.source ? {source: sid} : {})}));
}

function style(name, base, lang, sourceId, sourceUrl) {
  const set = SETS[name]; const sid = sourceId || name;
  const layers = (set.kind === "basemap" ? basemapLayers(sid, lang) : overlayLayers(sid, set, lang))
    .map((layer) => (sourceId ? {...layer, id: `${name}-${layer.id.slice(sid.length + 1)}`} : layer));
  return {version: 8, name: set.label, metadata: {"gis:set": name, "gis:kind": set.kind, "gis:lang": lang, "gis:flavor": "light"},
    glyphs: `${base}/tiles/vector-assets/fonts/{fontstack}/{range}.pbf`,
    sprite: `${base}/tiles/vector-assets/sprites/v4/light`,
    sources: {[sid]: {type: "vector", url: sourceUrl || `${base}/tiles/vector-sets/${name}.json`, minzoom: set.minzoom, maxzoom: set.maxzoom, attribution: set.attribution}},
    layers};
}

function tilejson(name, base) {
  const set = SETS[name]; const [w, s, e, n] = set.bbox;
  return {tilejson: "3.0.0", name: set.label, scheme: "xyz", tiles: [`${base}/tiles/vector-sets/${name}/{z}/{x}/{y}.pbf`],
    minzoom: set.minzoom, maxzoom: set.maxzoom, bounds: set.bbox, center: [(w + e) / 2, (s + n) / 2, 8],
    vector_layers: set.vector_layers || Object.keys(set.layers).map((id) => ({id, fields: {}})), attribution: set.attribution};
}

function vectorTileServer(name) {
  const set = SETS[name]; const R = 6378137; const merc = (lon, lat) => [lon * Math.PI / 180 * R, Math.log(Math.tan(Math.PI / 4 + lat * Math.PI / 360)) * R];
  const [xmin, ymin] = merc(set.bbox[0], set.bbox[1]); const [xmax, ymax] = merc(set.bbox[2], set.bbox[3]);
  const sr = {wkid: 102100, latestWkid: 3857}; const extent = {xmin, ymin, xmax, ymax, spatialReference: sr};
  const res0 = (2 * Math.PI * R) / 512;
  return {currentVersion: 11.1, name, copyrightText: set.attribution, capabilities: "TilesOnly", tiles: ["tile/{z}/{y}/{x}.pbf"],
    defaultStyles: "resources/styles", exportTilesAllowed: false, initialExtent: extent, fullExtent: extent, minScale: 0, maxScale: 0,
    tileInfo: {rows: 512, cols: 512, dpi: 96, format: "pbf", origin: {x: -20037508.342787, y: 20037508.342787}, spatialReference: sr,
      lods: Array.from({length: set.maxzoom + 1}, (_, z) => ({level: z, resolution: res0 / 2 ** z, scale: (res0 / 2 ** z) * 96 / 0.0254}))},
    maxzoom: set.maxzoom, minLOD: set.minzoom, maxLOD: set.maxzoom,
    resourceInfo: {styleVersion: 8, tileCompression: "gzip", cacheInfo: {storageInfo: {packetSize: 128, storageFormat: "compactV2"}}}};
}

// ---- server -----------------------------------------------------------------
const assetCache = new Map();
const CORS = {"Access-Control-Allow-Origin": "*"};
const stats = {tiles: 0, styles: 0, proxied: 0};

function send(res, status, body, headers = {}) {
  res.writeHead(status, {...CORS, ...headers});
  res.end(body);
}
const json = (res, data) => send(res, 200, JSON.stringify(data), {"Content-Type": "application/json", "Cache-Control": "no-store"});

async function asset(res, path) {
  if (!assetCache.has(path)) {
    const response = await fetch(`${ASSETS}/${path}`);
    if (!response.ok) { send(res, response.status, ""); return; }
    assetCache.set(path, {type: response.headers.get("content-type") || "application/octet-stream", body: Buffer.from(await response.arrayBuffer())});
  }
  const hit = assetCache.get(path);
  send(res, 200, hit.body, {"Content-Type": hit.type, "Cache-Control": "public, max-age=86400"});
}

function tile(res, name, z, x, y) {
  stats.tiles += 1;
  const body = makeTile(SETS[name], z, x, y);
  if (!body) { send(res, 204, null, {"Cache-Control": "public, max-age=3600"}); return; }
  send(res, 200, body, {"Content-Type": "application/x-protobuf", "Content-Encoding": "gzip", "Cache-Control": "public, max-age=3600"});
}

async function proxy(req, res) {
  stats.proxied += 1;
  if (!["GET", "HEAD", "OPTIONS"].includes(req.method)) { send(res, 403, "read-only mock"); return; }
  const upstream = await fetch(`${UPSTREAM}${req.url}`, {method: req.method === "HEAD" ? "HEAD" : "GET", headers: {accept: req.headers.accept || "*/*"}});
  const headers = {};
  for (const key of ["content-type", "cache-control"]) if (upstream.headers.get(key)) headers[key] = upstream.headers.get(key);
  // fetch() already decoded any Content-Encoding: send plain bytes.
  send(res, upstream.status, req.method === "HEAD" ? null : Buffer.from(await upstream.arrayBuffer()), headers);
}

http.createServer(async (req, res) => {
  try {
    const url = new URL(req.url, `http://${req.headers.host}`);
    const base = `http://${req.headers.host}`;
    const p = decodeURIComponent(url.pathname);
    const lang = url.searchParams.get("lang") === "ar" ? "ar" : "en";
    let m;
    if (p === "/api/vectors") {
      return json(res, {sets: Object.entries(SETS).map(([name, set]) => ({name, kind: set.kind, label: set.label, bbox: set.bbox,
        minzoom: set.minzoom, maxzoom: set.maxzoom, attribution: set.attribution, layers: tilejson(name, base).vector_layers,
        tilejson: `${base}/tiles/vector-sets/${name}.json`, style: `${base}/tiles/vector-sets/${name}/style.json`,
        arcgis: `${base}/arcgis/rest/services/${name}/VectorTileServer`, updated: UPDATED}))});
    }
    if (p === "/mock/stats") return json(res, stats);
    const broken = /^\/(?:tiles\/vector-sets|arcgis\/rest\/services)\/mock_broken[/.]/.test(p);
    if (broken) return send(res, 500, "mock failure", {"Content-Type": "text/plain"});
    if ((m = /^\/tiles\/vector-sets\/([\w-]+)\.json$/.exec(p)) && SETS[m[1]]) return json(res, tilejson(m[1], base));
    if ((m = /^\/tiles\/vector-sets\/([\w-]+)\/style\.json$/.exec(p)) && SETS[m[1]]) { stats.styles += 1; return json(res, style(m[1], base, lang)); }
    if ((m = /^\/tiles\/vector-sets\/([\w-]+)\/(\d+)\/(\d+)\/(\d+)\.pbf$/.exec(p)) && SETS[m[1]]) return tile(res, m[1], +m[2], +m[3], +m[4]);
    if ((m = /^\/tiles\/vector-assets\/((?:fonts|sprites)\/.+)$/.exec(p))) return asset(res, m[1]);
    if ((m = /^\/arcgis\/rest\/services\/([\w-]+)\/VectorTileServer\/?$/.exec(p)) && SETS[m[1]]) return json(res, vectorTileServer(m[1]));
    if ((m = /^\/arcgis\/rest\/services\/([\w-]+)\/VectorTileServer\/resources\/styles(?:\/root\.json)?\/?$/.exec(p)) && SETS[m[1]]) {
      const data = style(m[1], base, lang, "esri", "../../");
      data.sources.esri = {type: "vector", url: "../../"};
      return json(res, data);
    }
    if ((m = /^\/arcgis\/rest\/services\/([\w-]+)\/VectorTileServer\/tile\/(\d+)\/(\d+)\/(\d+)(?:\.pbf)?$/.exec(p)) && SETS[m[1]]) return tile(res, m[1], +m[2], +m[4], +m[3]);
    return await proxy(req, res);
  } catch (error) {
    send(res, 502, String(error?.message || error), {"Content-Type": "text/plain"});
  }
}).listen(PORT, "127.0.0.1", () => console.log(`mock vector engine on http://127.0.0.1:${PORT} (upstream ${UPSTREAM})`));
