// Small, DOM-free MapLibre style evaluator for the CesiumJS vector drape
// (cesiumVector.js). Cesium has no native MVT support, so a SIMPLIFIED version
// of a vector set's MapLibre style is painted on canvases: fill / line /
// circle / symbol (text only) layers, literal or zoom-dependent paint values,
// and filters / values through the small expression evaluator below.
// Anything unsupported throws Unsupported internally and falls back to a
// default instead of breaking the tile.

export class Unsupported extends Error {}

const GEOMETRY_TYPES = {1: "Point", 2: "LineString", 3: "Polygon"};

/** Vector-tile feature type (1/2/3) -> MapLibre geometry-type name. */
export function geometryTypeName(type) {
  return GEOMETRY_TYPES[type] || "Unknown";
}

function isExpression(value) {
  return Array.isArray(value) && typeof value[0] === "string";
}

function getProperty(ctx, key) {
  if (key === "$type") return ctx.geometryType;
  if (key === "$id") return ctx.id;
  const value = ctx.properties?.[key];
  return value === undefined ? null : value;
}

function interpolateNumber(a, b, t) {
  return a + (b - a) * t;
}

// Stops are [input, output, input, output, ...]; outputs may be expressions.
function evaluateStops(type, input, stops, ctx, interp) {
  if (type === "step") {
    let output = stops[0];
    for (let i = 1; i < stops.length; i += 2) if (input >= stops[i]) output = stops[i + 1];
    return evaluate(output, ctx);
  }
  // interpolate: numbers are interpolated (exponential bases are approximated
  // by their exact formula), anything else (colours) takes the nearest stop.
  const pairs = [];
  for (let i = 0; i < stops.length; i += 2) pairs.push([stops[i], stops[i + 1]]);
  if (!pairs.length) throw new Unsupported("empty interpolate");
  if (input <= pairs[0][0]) return evaluate(pairs[0][1], ctx);
  if (input >= pairs.at(-1)[0]) return evaluate(pairs.at(-1)[1], ctx);
  for (let i = 0; i < pairs.length - 1; i += 1) {
    const [z0, v0] = pairs[i]; const [z1, v1] = pairs[i + 1];
    if (input < z0 || input > z1) continue;
    const a = evaluate(v0, ctx); const b = evaluate(v1, ctx);
    const base = interp?.[0] === "exponential" ? Number(interp[1]) || 1 : 1;
    const span = z1 - z0;
    const t = span === 0 ? 0 : base === 1 ? (input - z0) / span : (base ** (input - z0) - 1) / (base ** span - 1);
    if (typeof a === "number" && typeof b === "number") return interpolateNumber(a, b, t);
    if (Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every(Number.isFinite)) {
      return a.map((value, index) => interpolateNumber(value, b[index], t));
    }
    return t < 0.5 ? a : b;
  }
  return evaluate(pairs.at(-1)[1], ctx);
}

// Legacy (pre-expression) filters: ["==", "key", value], ["in", "key", a, b]...
function legacyFilter(filter, ctx) {
  const [op, key, ...values] = filter;
  const actual = getProperty(ctx, key);
  switch (op) {
    case "==": return actual === values[0];
    case "!=": return actual !== values[0];
    case "<": return actual != null && actual < values[0];
    case ">": return actual != null && actual > values[0];
    case "<=": return actual != null && actual <= values[0];
    case ">=": return actual != null && actual >= values[0];
    case "in": return values.includes(actual);
    case "!in": return !values.includes(actual);
    default: throw new Unsupported(op);
  }
}

const LEGACY_OPS = new Set(["==", "!=", "<", ">", "<=", ">=", "in", "!in"]);

function isLegacyFilter(expr) {
  // ["==", "kind", "x"] (legacy: a property KEY) vs ["==", ["get", "kind"], "x"]
  // (expression). A bare string first argument is always read as a key, as
  // generated styles never compare two string literals.
  return LEGACY_OPS.has(expr[0]) && typeof expr[1] === "string";
}

function compare(op, a, b) {
  switch (op) {
    case "==": return a === b;
    case "!=": return a !== b;
    case "<": return a != null && b != null && a < b;
    case ">": return a != null && b != null && a > b;
    case "<=": return a != null && b != null && a <= b;
    case ">=": return a != null && b != null && a >= b;
    default: throw new Unsupported(op);
  }
}

/**
 * Evaluate a MapLibre expression / literal for one feature.
 * ctx = {zoom, properties, geometryType ("Point"|"LineString"|"Polygon"), id}.
 * Throws Unsupported for operators this evaluator does not know.
 */
export function evaluate(expr, ctx = {}) {
  if (!Array.isArray(expr)) {
    if (expr && typeof expr === "object") {
      if (Array.isArray(expr.stops)) return evaluateLegacyFunction(expr, ctx);
      throw new Unsupported("object value");
    }
    return expr;
  }
  if (!isExpression(expr)) return expr;   // e.g. a numeric array (dasharray)
  if (isLegacyFilter(expr)) return legacyFilter(expr, ctx);
  const [op, ...args] = expr;
  switch (op) {
    case "literal": return args[0];
    case "get": {
      if (args.length > 1) throw new Unsupported("get from object");
      return getProperty(ctx, evaluate(args[0], ctx));
    }
    case "has": {
      if (args.length > 1) throw new Unsupported("has in object");
      const key = evaluate(args[0], ctx);
      if (key === "$type" || key === "$id") return true;
      return ctx.properties != null && Object.hasOwn(ctx.properties, key);
    }
    case "!has": return !evaluate(["has", ...args], ctx);
    case "!": return !evaluate(args[0], ctx);
    case "all": return args.every((arg) => evaluate(arg, ctx));
    case "any": return args.some((arg) => evaluate(arg, ctx));
    case "none": return !args.some((arg) => evaluate(arg, ctx));
    case "==": case "!=": case "<": case ">": case "<=": case ">=":
      return compare(op, evaluate(args[0], ctx), evaluate(args[1], ctx));
    case "in": case "!in": {
      const needle = evaluate(args[0], ctx);
      const haystack = evaluate(args[1], ctx);
      let found;
      if (Array.isArray(haystack)) found = haystack.includes(needle);
      else if (typeof haystack === "string") found = needle != null && haystack.includes(String(needle));
      else found = false;
      return op === "in" ? found : !found;
    }
    case "zoom": return ctx.zoom ?? 0;
    case "geometry-type": return ctx.geometryType;
    case "id": return ctx.id ?? null;
    case "coalesce": {
      for (const arg of args) {
        let value;
        try { value = evaluate(arg, ctx); } catch (error) { if (error instanceof Unsupported) continue; throw error; }
        if (value !== null && value !== undefined && value !== "") return value;
      }
      return null;
    }
    case "case": {
      for (let i = 0; i < args.length - 1; i += 2) if (evaluate(args[i], ctx)) return evaluate(args[i + 1], ctx);
      return evaluate(args.at(-1), ctx);
    }
    case "match": {
      const input = evaluate(args[0], ctx);
      for (let i = 1; i < args.length - 1; i += 2) {
        const labels = Array.isArray(args[i]) ? args[i] : [args[i]];
        if (labels.includes(input)) return evaluate(args[i + 1], ctx);
      }
      return evaluate(args.at(-1), ctx);
    }
    case "step": return evaluateStops("step", Number(evaluate(args[0], ctx)), args.slice(1), ctx);
    case "interpolate": case "interpolate-hcl": case "interpolate-lab":
      return evaluateStops("interpolate", Number(evaluate(args[1], ctx)), args.slice(2), ctx, args[0]);
    case "to-string": { const v = evaluate(args[0], ctx); return v == null ? "" : String(v); }
    case "to-number": { for (const arg of args) { const n = Number(evaluate(arg, ctx)); if (Number.isFinite(n)) return n; } return 0; }
    case "to-boolean": return Boolean(evaluate(args[0], ctx));
    // Canvas text (and MapLibre with the RTL plugin) handles every script used here.
    case "is-supported-script": return true;
    case "length": { const v = evaluate(args[0], ctx); return v == null ? 0 : v.length ?? String(v).length; }
    case "string": case "number": case "boolean": case "to-color": return evaluate(args[0], ctx);
    case "concat": return args.map((arg) => { const v = evaluate(arg, ctx); return v == null ? "" : String(v); }).join("");
    case "downcase": return String(evaluate(args[0], ctx) ?? "").toLowerCase();
    case "upcase": return String(evaluate(args[0], ctx) ?? "").toUpperCase();
    case "format": {
      // ["format", text, {options}, text, {options}...] -> plain text.
      const parts = [];
      for (const arg of args) {
        if (arg && typeof arg === "object" && !Array.isArray(arg)) continue;
        const value = evaluate(arg, ctx);
        if (value != null && value !== "") parts.push(String(value));
      }
      return parts.join("\n");
    }
    case "+": return args.reduce((sum, arg) => sum + Number(evaluate(arg, ctx)), 0);
    case "*": return args.reduce((product, arg) => product * Number(evaluate(arg, ctx)), 1);
    case "-": return args.length === 1 ? -evaluate(args[0], ctx) : evaluate(args[0], ctx) - evaluate(args[1], ctx);
    case "/": return evaluate(args[0], ctx) / evaluate(args[1], ctx);
    case "min": return Math.min(...args.map((arg) => evaluate(arg, ctx)));
    case "max": return Math.max(...args.map((arg) => evaluate(arg, ctx)));
    default: throw new Unsupported(op);
  }
}

// Legacy functions: {stops: [[zoom, value], ...], base, property?}
function evaluateLegacyFunction(fn, ctx) {
  const input = fn.property ? getProperty(ctx, fn.property) : ctx.zoom ?? 0;
  const stops = fn.stops;
  if (!stops.length) throw new Unsupported("empty stops");
  if (fn.type === "categorical") {
    const hit = stops.find(([key]) => key === input);
    if (hit) return hit[1];
    if (fn.default !== undefined) return fn.default;
    throw new Unsupported("categorical miss");
  }
  const flat = stops.flatMap(([key, value]) => [key, value]);
  if (fn.type === "interval") return evaluateStops("step", Number(input), [stops[0][1], ...flat], ctx);
  return evaluateStops("interpolate", Number(input), flat, ctx, ["exponential", fn.base ?? 1]);
}

/** Filter test; an unsupported filter keeps the feature out (never throws). */
export function filterMatches(filter, ctx) {
  if (filter === undefined || filter === null || filter === true) return true;
  try {
    return Boolean(evaluate(filter, ctx));
  } catch (error) {
    if (error instanceof Unsupported) return false;
    throw error;
  }
}

/** Evaluate a paint/layout value, falling back on unsupported expressions. */
export function valueOr(value, ctx, fallback) {
  if (value === undefined || value === null) return fallback;
  try {
    const result = evaluate(value, ctx);
    return result === undefined || result === null ? fallback : result;
  } catch (error) {
    if (error instanceof Unsupported) return fallback;
    throw error;
  }
}

export const DEFAULTS = {
  fillColor: "#7f8c9a", lineColor: "#5b6b7d", circleColor: "#d04f4f", textColor: "#1f2933",
  haloColor: "rgba(255,255,255,0.85)", lineWidth: 1, circleRadius: 4, textSize: 13,
};

// Label property per language (Natural Earth / OSM / Protomaps naming).
const NAME_KEYS = {
  ar: ["name_ar", "name:ar", "name"],
  en: ["name_en", "name:en", "name"],
};

/** Plain label for a feature in `lang` (fallback when text-field fails). */
export function labelFor(properties, lang = "en") {
  for (const key of NAME_KEYS[lang === "ar" ? "ar" : "en"]) {
    const value = properties?.[key];
    if (value !== undefined && value !== null && String(value).trim()) return String(value);
  }
  return "";
}

// "{name}" token strings (legacy text-field).
function expandTokens(text, properties) {
  return text.replace(/\{([^}]+)\}/g, (_, key) => {
    const value = properties?.[key];
    return value == null ? "" : String(value);
  });
}

/** Text of a symbol layer for a feature: the style's text-field, else a name per language. */
export function textFor(textField, ctx, lang = "en") {
  if (textField === undefined || textField === null) return labelFor(ctx.properties, lang);
  if (typeof textField === "string") return expandTokens(textField, ctx.properties).trim();
  const value = valueOr(textField, ctx, null);
  if (value === null || value === undefined) return labelFor(ctx.properties, lang);
  return String(value).trim();
}

const RTL = /[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]/;

/** True when a string contains Arabic/Hebrew characters (draw it right-to-left). */
export function isRtl(text) {
  return RTL.test(String(text ?? ""));
}

const DRAWN_TYPES = new Set(["fill", "line", "circle", "symbol"]);

/**
 * Reduce a MapLibre style to the layers the Cesium canvas painter draws:
 * [{id, type, sourceLayer, minzoom, maxzoom, filter, paint, layout}], in
 * style order. Only layers of `sourceId` (default: the style's first vector
 * source); background / raster / fill-extrusion / heatmap... are dropped, as
 * are hidden layers and symbol layers without text.
 */
export function simplifyStyle(style, sourceId) {
  const sources = style?.sources || {};
  const source = sourceId ?? Object.keys(sources).find((id) => sources[id]?.type === "vector");
  const layers = Array.isArray(style?.layers) ? style.layers : [];
  return layers.filter((layer) => layer && DRAWN_TYPES.has(layer.type) && layer.source === source
      && layer["source-layer"] && layer.layout?.visibility !== "none"
      && !(layer.type === "symbol" && layer.layout?.["text-field"] === undefined))
    .map((layer) => ({
      id: String(layer.id),
      type: layer.type,
      sourceLayer: layer["source-layer"],
      minzoom: Number.isFinite(layer.minzoom) ? layer.minzoom : 0,
      maxzoom: Number.isFinite(layer.maxzoom) ? layer.maxzoom : 24,
      filter: layer.filter,
      paint: layer.paint || {},
      layout: layer.layout || {},
    }));
}

/** True when a simplified layer is drawn at `zoom` (MapLibre: minzoom <= z < maxzoom). */
export function layerVisibleAt(layer, zoom) {
  return zoom >= layer.minzoom && zoom < layer.maxzoom;
}

/**
 * Resolved paint for one feature: numbers / colours ready for a 2D canvas.
 * Unsupported values fall back to DEFAULTS.
 */
export function resolvePaint(layer, ctx) {
  const p = layer.paint; const l = layer.layout;
  switch (layer.type) {
    case "fill": return {
      color: valueOr(p["fill-color"], ctx, DEFAULTS.fillColor),
      opacity: clamp01(valueOr(p["fill-opacity"], ctx, 1)),
      outline: valueOr(p["fill-outline-color"], ctx, null),
    };
    case "line": {
      const dash = valueOr(p["line-dasharray"], ctx, null);
      return {
        color: valueOr(p["line-color"], ctx, DEFAULTS.lineColor),
        opacity: clamp01(valueOr(p["line-opacity"], ctx, 1)),
        width: positive(valueOr(p["line-width"], ctx, DEFAULTS.lineWidth), DEFAULTS.lineWidth),
        dash: Array.isArray(dash) && dash.every(Number.isFinite) ? dash : null,
        cap: valueOr(l["line-cap"], ctx, "butt"),
        join: valueOr(l["line-join"], ctx, "miter"),
      };
    }
    case "circle": return {
      color: valueOr(p["circle-color"], ctx, DEFAULTS.circleColor),
      opacity: clamp01(valueOr(p["circle-opacity"], ctx, 1)),
      radius: positive(valueOr(p["circle-radius"], ctx, DEFAULTS.circleRadius), DEFAULTS.circleRadius),
      strokeColor: valueOr(p["circle-stroke-color"], ctx, null),
      strokeWidth: positive(valueOr(p["circle-stroke-width"], ctx, 0), 0),
    };
    case "symbol": return {
      color: valueOr(p["text-color"], ctx, DEFAULTS.textColor),
      opacity: clamp01(valueOr(p["text-opacity"], ctx, 1)),
      haloColor: valueOr(p["text-halo-color"], ctx, DEFAULTS.haloColor),
      haloWidth: positive(valueOr(p["text-halo-width"], ctx, 1), 0),
      size: positive(valueOr(l["text-size"], ctx, DEFAULTS.textSize), DEFAULTS.textSize),
      transform: valueOr(l["text-transform"], ctx, "none"),
    };
    default: return {};
  }
}

function clamp01(value) {
  const n = Number(value);
  return Number.isFinite(n) ? Math.max(0, Math.min(1, n)) : 1;
}

function positive(value, fallback) {
  const n = Number(value);
  return Number.isFinite(n) && n >= 0 ? n : fallback;
}
