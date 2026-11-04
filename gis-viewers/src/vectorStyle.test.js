import test from "node:test";
import assert from "node:assert/strict";
import {
  DEFAULTS, evaluate, filterMatches, geometryTypeName, isRtl, labelFor, layerVisibleAt,
  resolvePaint, simplifyStyle, textFor, valueOr,
} from "./vectorStyle.js";

const ctx = (properties = {}, extra = {}) => ({zoom: 8, geometryType: "Polygon", properties, ...extra});

test("filters: comparison operators, expression and legacy forms", () => {
  const f = ctx({kind: "water", level: 1, name: "x"});
  assert.equal(filterMatches(["==", ["get", "kind"], "water"], f), true);
  assert.equal(filterMatches(["==", "kind", "water"], f), true, "legacy ==");
  assert.equal(filterMatches(["!=", "kind", "water"], f), false, "legacy !=");
  assert.equal(filterMatches(["!=", ["get", "kind"], "earth"], f), true);
  assert.equal(filterMatches(["<", ["get", "level"], 2], f), true);
  assert.equal(filterMatches([">", "level", 1], f), false);
  assert.equal(filterMatches(["<=", "level", 1], f), true);
  assert.equal(filterMatches([">=", ["get", "level"], 2], f), false);
  assert.equal(filterMatches(["<", ["get", "missing"], 2], f), false, "null never compares");
});

test("filters: in / !in (legacy lists and expression literals)", () => {
  const f = ctx({kind: "park"});
  assert.equal(filterMatches(["in", "kind", "park", "forest"], f), true);
  assert.equal(filterMatches(["!in", "kind", "park", "forest"], f), false);
  assert.equal(filterMatches(["in", ["get", "kind"], ["literal", ["park", "wood"]]], f), true);
  assert.equal(filterMatches(["!in", ["get", "kind"], ["literal", ["wood"]]], f), true);
  assert.equal(filterMatches(["!in", "missing", "a"], f), true);
});

test("filters: all / any / has / !has / $type / geometry-type / match", () => {
  const f = ctx({kind: "park", name: "حديقة"}, {geometryType: "Point"});
  assert.equal(filterMatches(["all", ["has", "name"], ["==", "$type", "Point"]], f), true);
  assert.equal(filterMatches(["any", ["!has", "name"], ["==", ["geometry-type"], "Polygon"]], f), false);
  assert.equal(filterMatches(["!has", "name_en"], f), true);
  assert.equal(filterMatches(["all"], f), true);
  assert.equal(filterMatches(["any"], f), false);
  assert.equal(filterMatches(["match", ["get", "kind"], ["park", "garden"], true, false], f), true);
  assert.equal(filterMatches(["!", ["has", "name"]], f), false);
  assert.equal(filterMatches(undefined, f), true);
});

test("filters: unsupported operators drop the feature instead of throwing", () => {
  assert.equal(filterMatches(["within", {type: "Polygon"}], ctx()), false);
  assert.equal(filterMatches(["all", ["==", "kind", "x"], ["distance", {}]], ctx({kind: "y"})), false);
});

test("zoom functions: interpolate, step and legacy stops", () => {
  assert.equal(evaluate(["interpolate", ["linear"], ["zoom"], 4, 1, 8, 3], {zoom: 6}), 2);
  assert.equal(evaluate(["interpolate", ["linear"], ["zoom"], 4, 1, 8, 3], {zoom: 2}), 1, "clamped below");
  assert.equal(evaluate(["interpolate", ["linear"], ["zoom"], 4, 1, 8, 3], {zoom: 12}), 3, "clamped above");
  const exp = evaluate(["interpolate", ["exponential", 2], ["zoom"], 0, 0, 2, 3], {zoom: 1});
  assert.equal(exp, 1, "exponential base 2 at the middle = (2^1-1)/(2^2-1)");
  assert.equal(evaluate(["step", ["zoom"], "a", 5, "b", 10, "c"], {zoom: 7}), "b");
  assert.equal(evaluate(["step", ["zoom"], "a", 5, "b"], {zoom: 3}), "a");
  assert.equal(evaluate({stops: [[4, 1], [8, 5]]}, {zoom: 6}), 3);
  assert.equal(evaluate({base: 1, stops: [[4, "#000"], [8, "#fff"]]}, {zoom: 7}), "#fff", "colours: nearest stop");
  assert.equal(evaluate(["interpolate", ["linear"], ["zoom"], 4, "#111", 8, "#999"], {zoom: 5}), "#111");
});

test("values: coalesce, case, concat, format, to-string, unsupported fallback", () => {
  const f = ctx({name: "Riyadh", name_ar: "الرياض", pop: 7});
  assert.equal(evaluate(["coalesce", ["get", "name_ar"], ["get", "name"]], f), "الرياض");
  assert.equal(evaluate(["coalesce", ["get", "name_xx"], ["get", "name"]], f), "Riyadh");
  assert.equal(evaluate(["case", [">", ["get", "pop"], 5], "big", "small"], f), "big");
  assert.equal(evaluate(["concat", ["get", "name"], " ", ["to-string", ["get", "pop"]]], f), "Riyadh 7");
  assert.equal(evaluate(["format", ["get", "name"], {"font-scale": 1.2}], f), "Riyadh");
  assert.equal(valueOr(["rgb-mystery", 1], f, "#abc"), "#abc");
  assert.equal(valueOr(undefined, f, 3), 3);
  assert.equal(valueOr("#ff0000", f, "#000"), "#ff0000");
  assert.deepEqual(valueOr([2, 1], f, null), [2, 1], "numeric arrays (dasharray) are literals");
  assert.equal(evaluate(["case", ["is-supported-script", ["get", "name"]], ["length", ["get", "name"]], 0], f), 6, "Protomaps label helpers");
  assert.equal(evaluate([">=", ["zoom"], ["+", ["get", "pop"], 1]], f), true);
});

test("labels: language fallbacks, tokens, RTL detection", () => {
  const props = {name: "Jeddah", name_ar: "جدة", "name:en": "Jeddah EN"};
  assert.equal(labelFor(props, "ar"), "جدة");
  assert.equal(labelFor(props, "en"), "Jeddah EN");
  assert.equal(labelFor({name: "Only"}, "ar"), "Only");
  assert.equal(labelFor({}, "ar"), "");
  assert.equal(textFor("{name} ({iso})", {properties: {name: "A", iso: "SAU"}}, "en"), "A (SAU)");
  assert.equal(textFor(["coalesce", ["get", "name_ar"], ["get", "name"]], ctx(props), "en"), "جدة");
  assert.equal(textFor(undefined, ctx(props), "ar"), "جدة");
  assert.equal(textFor(["weird-op"], ctx(props), "en"), "Jeddah EN", "unsupported -> name per language");
  assert.equal(isRtl("الرياض"), true);
  assert.equal(isRtl("Riyadh"), false);
  assert.equal(geometryTypeName(3), "Polygon");
});

const STYLE = {
  version: 8,
  sources: {sau_borders: {type: "vector", url: "http://x/tiles/vector-sets/sau_borders.json"}, other: {type: "raster"}},
  layers: [
    {id: "bg", type: "background", paint: {"background-color": "#fff"}},
    {id: "admin0-fill", type: "fill", source: "sau_borders", "source-layer": "admin0", paint: {"fill-color": "#eee", "fill-opacity": 0.4}},
    {id: "admin1-line", type: "line", source: "sau_borders", "source-layer": "admin1", minzoom: 3,
      paint: {"line-color": "#888", "line-width": ["interpolate", ["linear"], ["zoom"], 3, 0.5, 10, 2], "line-dasharray": [2, 1]}},
    {id: "hidden", type: "line", source: "sau_borders", "source-layer": "admin2", layout: {visibility: "none"}},
    {id: "extrude", type: "fill-extrusion", source: "sau_borders", "source-layer": "admin0"},
    {id: "raster", type: "raster", source: "other"},
    {id: "pts", type: "circle", source: "sau_borders", "source-layer": "pois", paint: {"circle-radius": 3}},
    {id: "admin0-label", type: "symbol", source: "sau_borders", "source-layer": "admin0_label", maxzoom: 9,
      layout: {"text-field": ["coalesce", ["get", "name_ar"], ["get", "name"]], "text-size": 14}, paint: {"text-color": "#222"}},
    {id: "icons-only", type: "symbol", source: "sau_borders", "source-layer": "pois", layout: {"icon-image": "x"}},
  ],
};

test("simplifyStyle keeps drawable layers of the set's source in order", () => {
  const layers = simplifyStyle(STYLE);
  assert.deepEqual(layers.map((l) => l.id), ["admin0-fill", "admin1-line", "pts", "admin0-label"]);
  assert.equal(layers[1].minzoom, 3);
  assert.equal(layers[3].maxzoom, 9);
  assert.equal(layers[0].sourceLayer, "admin0");
  assert.deepEqual(simplifyStyle(STYLE, "nope"), []);
  assert.deepEqual(simplifyStyle(null), []);
  assert.equal(layerVisibleAt(layers[1], 2), false);
  assert.equal(layerVisibleAt(layers[1], 3), true);
  assert.equal(layerVisibleAt(layers[3], 9), false, "maxzoom is exclusive");
});

test("resolvePaint evaluates paint per zoom and falls back to defaults", () => {
  const [fill, line, circle, label] = simplifyStyle(STYLE);
  assert.deepEqual(resolvePaint(fill, ctx()), {color: "#eee", opacity: 0.4, outline: null});
  const l = resolvePaint(line, {zoom: 10, properties: {}});
  assert.equal(l.width, 2); assert.deepEqual(l.dash, [2, 1]); assert.equal(l.color, "#888");
  const c = resolvePaint(circle, ctx());
  assert.equal(c.radius, 3); assert.equal(c.color, DEFAULTS.circleColor);
  const s = resolvePaint(label, ctx());
  assert.equal(s.size, 14); assert.equal(s.color, "#222");
  const broken = {type: "fill", paint: {"fill-color": ["unknown-op"], "fill-opacity": "x"}, layout: {}};
  assert.equal(resolvePaint(broken, ctx()).color, DEFAULTS.fillColor);
  assert.equal(resolvePaint(broken, ctx()).opacity, 1);
});
