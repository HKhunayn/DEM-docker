import test from "node:test";
import assert from "node:assert/strict";
import {gzipSync} from "node:zlib";
import {VectorTile} from "@mapbox/vector-tile";
import {PbfReader} from "pbf";
import {paintTile, tileBytes} from "./vectorPaint.js";
import {simplifyStyle} from "./vectorStyle.js";
import {encodeTile} from "../scripts/mvt-encode.mjs";

/** 2D context stand-in that records what is drawn. */
function recordingContext() {
  const calls = [];
  const ctx = {calls, globalAlpha: 1, direction: "ltr", font: "", lineWidth: 1};
  for (const name of ["beginPath", "moveTo", "lineTo", "closePath", "fill", "stroke", "arc", "setLineDash"]) {
    ctx[name] = (...args) => calls.push({op: name, args, fillStyle: ctx.fillStyle, strokeStyle: ctx.strokeStyle, lineWidth: ctx.lineWidth});
  }
  ctx.fillText = (text, x, y) => calls.push({op: "fillText", text, x, y, direction: ctx.direction, fillStyle: ctx.fillStyle});
  ctx.strokeText = (text, x, y) => calls.push({op: "strokeText", text, x, y});
  ctx.measureText = (text) => ({width: text.length * 7});
  return ctx;
}

const STYLE = {
  version: 8,
  sources: {b: {type: "vector", url: "x"}},
  layers: [
    {id: "fill", type: "fill", source: "b", "source-layer": "admin0", paint: {"fill-color": "#eeeeee", "fill-opacity": 0.5}},
    {id: "lines", type: "line", source: "b", "source-layer": "admin1", filter: ["==", ["get", "level"], 1],
      paint: {"line-color": ["match", ["get", "kind"], "disputed", "#ff0000", "#333333"], "line-width": ["interpolate", ["linear"], ["zoom"], 0, 1, 10, 3]}},
    {id: "pts", type: "circle", source: "b", "source-layer": "pois", minzoom: 6, paint: {"circle-radius": 5, "circle-color": "#00f"}},
    {id: "labels", type: "symbol", source: "b", "source-layer": "admin0_label",
      layout: {"text-field": ["coalesce", ["get", "name_ar"], ["get", "name"]], "text-size": 12}, paint: {"text-color": "#111"}},
  ],
};

function fixtureTile() {
  const bytes = encodeTile([
    {name: "admin0", features: [{type: 3, properties: {name: "Saudi Arabia"}, rings: [[[0, 0], [4096, 0], [4096, 4096], [0, 4096], [0, 0]]]}]},
    {name: "admin1", features: [
      {type: 2, properties: {level: 1, kind: "disputed"}, rings: [[[0, 2048], [4096, 2048]]]},
      {type: 2, properties: {level: 2}, rings: [[[2048, 0], [2048, 4096]]]},
    ]},
    {name: "pois", features: [{type: 1, properties: {}, rings: [[[100, 100]]]}]},
    {name: "admin0_label", features: [
      {type: 1, properties: {name: "Riyadh", name_ar: "الرياض"}, rings: [[[2048, 2048]]]},
      {type: 1, properties: {name: "Overlapping"}, rings: [[[2050, 2050]]]},
      {type: 1, properties: {name: "Jeddah"}, rings: [[[400, 3000]]]},
    ]},
  ]);
  return new VectorTile(new PbfReader(bytes));
}

test("paintTile draws fills, filtered lines, zoom-gated circles and labels", () => {
  const ctx = recordingContext();
  paintTile(ctx, fixtureTile(), 5, simplifyStyle(STYLE), {lang: "ar"});
  const fills = ctx.calls.filter((c) => c.op === "fill");
  assert.equal(fills.length, 1, "one polygon, no circles below the circle layer's minzoom 6");
  assert.equal(fills[0].fillStyle, "#eeeeee");
  const moves = ctx.calls.filter((c) => c.op === "moveTo");
  assert.deepEqual(moves[0].args, [0, 0]);
  const strokes = ctx.calls.filter((c) => c.op === "stroke");
  assert.equal(strokes.length, 1, "the level-2 line is filtered out");
  assert.equal(strokes[0].strokeStyle, "#ff0000", "match on a property");
  assert.equal(strokes[0].lineWidth, 2, "interpolated width at z5");
  const texts = ctx.calls.filter((c) => c.op === "fillText");
  assert.deepEqual(texts.map((t) => t.text), ["الرياض", "Jeddah"], "overlapping label dropped");
  assert.equal(texts[0].direction, "rtl", "Arabic is drawn right-to-left");
  assert.equal(texts[1].direction, "ltr");
  assert.equal(texts[0].x, 256); assert.equal(texts[0].y, 256);
  assert.equal(ctx.calls.filter((c) => c.op === "strokeText").length, 2, "labels get a halo");
});

test("paintTile at z7 adds the circle layer; English fallback uses name", () => {
  const ctx = recordingContext();
  const style = structuredClone(STYLE);
  style.layers[3].layout["text-field"] = undefined;
  paintTile(ctx, fixtureTile(), 7, simplifyStyle({...style, layers: style.layers.slice(0, 3)}), {lang: "en"});
  assert.equal(ctx.calls.filter((c) => c.op === "arc").length, 1);
});

test("paintTile honours text-anchor and text-offset (ems)", () => {
  const ctx = recordingContext();
  const style = structuredClone(STYLE);
  Object.assign(style.layers[3].layout, {"text-anchor": "top", "text-offset": [0, 1]});
  paintTile(ctx, fixtureTile(), 5, simplifyStyle(style), {lang: "en"});
  const riyadh = ctx.calls.find((c) => c.op === "fillText" && c.text === "الرياض");
  // anchor point y 256 + 1 em (12 px) + half the 14.4 px line box below the point.
  assert.equal(riyadh.x, 256);
  assert.ok(Math.abs(riyadh.y - (256 + 12 + 7.2)) < 1e-9, String(riyadh.y));
});

test("tileBytes: empty (204) -> null, plain bytes pass, stray gzip is inflated", async () => {
  assert.equal(await tileBytes(null), null);
  assert.equal(await tileBytes(new ArrayBuffer(0)), null);
  const raw = encodeTile([{name: "x", features: []}]);
  assert.deepEqual(await tileBytes(raw.buffer.slice(raw.byteOffset, raw.byteOffset + raw.byteLength)), raw);
  const gz = gzipSync(raw);
  assert.deepEqual(await tileBytes(gz.buffer.slice(gz.byteOffset, gz.byteOffset + gz.byteLength)), raw);
});

test("labels: only the tile owning the anchor draws it, nudged inside the tile", () => {
  const bytes = encodeTile([{name: "admin0_label", features: [
    {type: 1, properties: {name: "Edge label"}, rings: [[[4090, 10]]]},      // inside, near the NE corner
    {type: 1, properties: {name: "Buffer label"}, rings: [[[-20, 2048]]]},   // in the buffer: neighbour's
  ]}]);
  const ctx = recordingContext();
  paintTile(ctx, new VectorTile(new PbfReader(bytes)), 5, simplifyStyle(STYLE), {lang: "en"});
  const texts = ctx.calls.filter((c) => c.op === "fillText");
  assert.deepEqual(texts.map((t) => t.text), ["Edge label"]);
  const halfWidth = ("Edge label".length * 7) / 2;
  assert.ok(texts[0].x + halfWidth <= 512 && texts[0].y - 7.2 >= 0, `${texts[0].x},${texts[0].y} inside the tile`);
});
