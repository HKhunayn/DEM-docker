function asUrl(value, baseUrl) {
  if (!value) return null;
  try {
    return new URL(value, baseUrl).href;
  } catch {
    return null;
  }
}

export const REQUEST_TIMEOUT_MS = 15000;

export function resolveApiUrl(value, platformUrl) {
  return asUrl(value, `${platformUrl.replace(/\/$/, "")}/`);
}

export function catalogItems(payload) {
  if (Array.isArray(payload?.items)) return payload.items;
  if (Array.isArray(payload?.features)) return payload.features;
  return [];
}

export function areaItems(payload) {
  if (Array.isArray(payload?.areas)) return payload.areas;
  return [];
}

function itemKey(item) {
  return item?.id || item?.name || JSON.stringify(item?.bbox ?? item?.title ?? "");
}

// The viewer is read-only against the platform: saved areas from the fetch page
// and catalog items are one selection list, deduplicated by id.
//
// Merge rule for a duplicate id: the SAVED AREA wins field-by-field, layered
// over the catalog entry ({...catalogItem, ...area}). The area is what the
// fetch page last wrote for a built dataset, so its bbox, zooms, kind and
// dataset.{state,service} are the freshest and drive selection, framing and
// the ArcGIS service lookup; catalog-only fields (links, assets, properties)
// are kept because the area does not carry them. Order: areas first, then
// catalog-only items.
export function mergeItems(areas, catalog) {
  const merged = new Map();
  for (const area of areaItems(areas)) merged.set(itemKey(area), area);
  for (const item of catalogItems(catalog)) {
    const key = itemKey(item);
    const area = merged.get(key);
    merged.set(key, area ? {...item, ...area} : item);
  }
  return [...merged.values()];
}

export function itemBounds(item) {
  const candidates = [
    item?.bbox,
    item?.geometry?.bbox,
    item?.properties?.bbox,
    item?.properties?.extent?.bbox,
  ];
  return candidates.find((bbox) => Array.isArray(bbox) && bbox.length >= 4 && bbox.every(Number.isFinite)) || null;
}

export function tileUrls(tileJson, sourceUrl) {
  const templates = Array.isArray(tileJson?.tiles) ? tileJson.tiles : [];
  return templates.map((template) => asUrl(template, sourceUrl)?.replaceAll("%7B", "{").replaceAll("%7D", "}")).filter(Boolean);
}

// Platform imagery sets publish an XYZ template ({z}/{x}/{y}). ArcGIS
// WebTileLayer wants {level}/{col}/{row}; MapLibre/Cesium take it as-is.
export function imageryTemplate(set, platformUrl, flavor = "xyz") {
  const raw = Array.isArray(set?.tiles) ? set.tiles[0] : null;
  if (!raw) return null;
  const url = resolveApiUrl(raw, platformUrl)?.replaceAll("%7B", "{").replaceAll("%7D", "}");
  if (!url || flavor !== "arcgis") return url;
  return url.replace("{z}", "{level}").replace("{x}", "{col}").replace("{y}", "{row}");
}

// ArcGIS tiled MapServer of an imagery set (same tiles; TileLayer({url})).
export function imageryMapServer(set, platformUrl) {
  return typeof set?.arcgis === "string" && set.arcgis ? resolveApiUrl(set.arcgis, platformUrl) : null;
}

export function imagerySets(payload) {
  return Array.isArray(payload?.sets) ? payload.sets.filter((set) => set?.name && Array.isArray(set.tiles)) : [];
}

// ---- vector sets (GET /api/vectors on the engine's public port) ------------
// {sets: [{name, kind: "basemap"|"borders"|"import", label, bbox, minzoom,
// maxzoom, attribution, layers, tilejson, style, arcgis, updated}]}

export const VECTOR_KINDS = ["basemap", "borders", "import"];

/** Usable vector sets from the /api/vectors payload (built sets with a style). */
export function vectorSets(payload) {
  const sets = Array.isArray(payload?.sets) ? payload.sets : [];
  return sets.filter((set) => set?.name && typeof set.style === "string" && set.style && VECTOR_KINDS.includes(set.kind));
}

/** {basemaps, overlays}: basemap sets go to the Basemap select, the rest are overlays. */
export function vectorRoles(sets) {
  const list = Array.isArray(sets) ? sets : [];
  return {basemaps: list.filter((set) => set.kind === "basemap"), overlays: list.filter((set) => set.kind !== "basemap")};
}

/** style.json URL of a set for a label language (ar|en) and flavour (light|dark). */
export function vectorStyleUrl(set, platformUrl, {lang = "en", flavor = "light"} = {}) {
  const href = typeof set?.style === "string" && set.style ? resolveApiUrl(set.style, platformUrl) : null;
  if (!href) return null;
  const url = new URL(href);
  url.searchParams.set("lang", lang === "ar" ? "ar" : "en");
  url.searchParams.set("flavor", flavor === "dark" ? "dark" : "light");
  return url.href;
}

/** ArcGIS VectorTileServer of a set (VectorTileLayer({url})). */
export function vectorArcgisUrl(set, platformUrl) {
  return typeof set?.arcgis === "string" && set.arcgis ? resolveApiUrl(set.arcgis, platformUrl) : null;
}

/**
 * ArcGIS style of a set in a label language: the VectorTileServer's
 * resources/styles/root.json (same layer ids as style.json; its source points
 * back at the service). VectorTileLayer({url}) takes a style URL too.
 */
export function vectorArcgisStyleUrl(set, platformUrl, {lang = "en", flavor = "light"} = {}) {
  const service = vectorArcgisUrl(set, platformUrl);
  if (!service) return null;
  const url = new URL(`${service.split("?")[0].replace(/\/+$/, "")}/resources/styles/root.json`);
  url.searchParams.set("lang", lang === "ar" ? "ar" : "en");
  url.searchParams.set("flavor", flavor === "dark" ? "dark" : "light");
  return url.href;
}

/** XYZ .pbf template of a set (from its TileJSON or the contract's fixed path). */
export function vectorTileTemplate(set, tileJson, platformUrl) {
  const fromJson = tileUrls(tileJson, vectorTilejsonUrl(set, platformUrl) || platformUrl)[0];
  if (fromJson) return fromJson;
  if (!set?.name) return null;
  return resolveApiUrl(`/tiles/vector-sets/${encodeURIComponent(set.name)}/{z}/{x}/{y}.pbf`, platformUrl)
    .replaceAll("%7B", "{").replaceAll("%7D", "}");
}

export function vectorTilejsonUrl(set, platformUrl) {
  if (typeof set?.tilejson === "string" && set.tilejson) return resolveApiUrl(set.tilejson, platformUrl);
  return set?.name ? resolveApiUrl(`/tiles/vector-sets/${encodeURIComponent(set.name)}.json`, platformUrl) : null;
}

/** Default label language: Arabic when the browser language starts with "ar". */
export function defaultLabelLang(language) {
  return /^ar\b/i.test(String(language || "")) ? "ar" : "en";
}

/**
 * The persisted vector selection, cleaned against the available sets:
 * {basemap: name|"", overlays: [names], lang: "ar"|"en"}.
 */
export function cleanVectorSelection(saved, sets, language) {
  const {basemaps, overlays} = vectorRoles(sets);
  const lang = saved?.lang === "ar" || saved?.lang === "en" ? saved.lang : defaultLabelLang(language);
  const basemap = basemaps.some((set) => set.name === saved?.basemap) ? saved.basemap : "";
  const wanted = new Set(Array.isArray(saved?.overlays) ? saved.overlays : []);
  return {basemap, overlays: overlays.filter((set) => wanted.has(set.name)).map((set) => set.name), lang};
}

export function formatError(error) {
  if (error instanceof Error) return error.message;
  if (error && typeof error === "object" && typeof error.message === "string") return error.message;
  return String(error);
}

function timeoutSignal(ms) {
  return typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function" ? AbortSignal.timeout(ms) : undefined;
}

// Parts of the platform state. Only catalog + areas are required: without them
// there is nothing to select. The others degrade to a per-part warning.
const STATE_PARTS = [
  {part: "catalog", path: "/api/catalog", label: "Catalog request", required: true},
  {part: "areas", path: "/api/areas", label: "Saved areas request", required: true},
  {part: "services", path: "/api/services", label: "ArcGIS services request", fallback: {services: []}},
  {part: "terrain", path: "/tiles/terrain.json", label: "Terrain TileJSON request", fallback: null},
  // An older platform without /api/imagery (404) is not worth a warning.
  {part: "imagery", path: "/api/imagery", label: "Imagery sets request", fallback: {sets: []}, quietStatus: 404},
  // Vector sets: an engine without them answers 404 (or 403 from the
  // public-port allow-list) - also not worth a warning.
  {part: "vectors", path: "/api/vectors", label: "Vector sets request", fallback: {sets: []}, quietStatus: [403, 404]},
];

export class PlatformApi {
  constructor(platformUrl, fetchImpl = globalThis.fetch?.bind(globalThis), {timeoutMs = REQUEST_TIMEOUT_MS} = {}) {
    this.platformUrl = platformUrl.replace(/\/$/, "");
    this.timeoutMs = timeoutMs;
    // window.fetch rejects a non-Window `this`, so bind it (or wrap the caller)
    // instead of storing the raw reference and calling it as a method.
    this.fetch = typeof fetchImpl === "function"
      ? (...args) => fetchImpl(...args)
      : globalThis.fetch.bind(globalThis);
  }

  url(path) {
    return resolveApiUrl(path, this.platformUrl);
  }

  async getJson(path, label, {timeoutMs = this.timeoutMs} = {}) {
    let response;
    try {
      response = await this.fetch(this.url(path), {headers: {accept: "application/json"}, cache: "no-store", signal: timeoutSignal(timeoutMs)});
    } catch (error) {
      if (error?.name === "TimeoutError" || error?.name === "AbortError") {
        const timeout = new Error(`${label} timed out after ${Math.round(timeoutMs / 1000)} s`);
        timeout.name = "TimeoutError";
        throw timeout;
      }
      throw new Error(`${label} failed: ${formatError(error)}`);
    }
    if (!response.ok) {
      const failure = new Error(`${label} failed (${response.status})`);
      failure.status = response.status;
      throw failure;
    }
    return response.json();
  }

  /**
   * One snapshot of the platform's catalog, saved areas and delivery metadata.
   * Rejects only when a required part (catalog, areas) fails; optional parts
   * fall back to an empty value and are reported in `warnings`
   * ([{part, message}]).
   */
  async loadState() {
    const results = await Promise.allSettled(STATE_PARTS.map(({path, label}) => this.getJson(path, label)));
    const values = {}; const warnings = []; const failures = [];
    results.forEach((result, index) => {
      const spec = STATE_PARTS[index];
      if (result.status === "fulfilled") { values[spec.part] = result.value; return; }
      const message = formatError(result.reason);
      if (spec.required) failures.push(message);
      else {
        values[spec.part] = spec.fallback;
        const quiet = spec.quietStatus !== undefined && [spec.quietStatus].flat().includes(result.reason?.status);
        if (!quiet) warnings.push({part: spec.part, message});
      }
    });
    if (failures.length) throw new Error(failures.join("; "));
    const {catalog, areas, services, terrain, imagery, vectors} = values;
    return {catalog, areas, services, terrain, imagery: imagerySets(imagery), vectors: vectorSets(vectors),
            items: mergeItems(areas, catalog), warnings};
  }

  /** Vector sets only (GET /api/vectors), e.g. for a refresh of the Vectors panel. */
  async vectorSets() {
    return vectorSets(await this.getJson("/api/vectors", "Vector sets request"));
  }

  /** A set's MapLibre style.json for a label language / flavour. */
  async vectorStyle(set, options = {}) {
    const url = vectorStyleUrl(set, this.platformUrl, options);
    if (!url) throw new Error(`Vector set ${set?.name ?? "?"} has no style URL`);
    return this.getJson(url, `Style of vector set ${set.name}`);
  }
}
