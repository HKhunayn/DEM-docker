// Canvas painter for decoded vector tiles (no Cesium / DOM dependency, so
// it is unit-tested in node with a recording 2D context). Used by the
// CesiumJS vector drape (cesiumVector.js).
import {filterMatches, geometryTypeName, isRtl, layerVisibleAt, resolvePaint, textFor, valueOr} from "./vectorStyle.js";

export const TILE_SIZE = 512;
const FONT_FAMILY = "\"Noto Sans\", \"Noto Sans Arabic\", \"Segoe UI\", Tahoma, Arial, sans-serif";

/** Tile bytes -> Uint8Array; gunzips if a server sent gzip WITHOUT Content-Encoding. */
export async function tileBytes(buffer) {
  if (!buffer || !buffer.byteLength) return null;    // 204 / empty tile
  const bytes = new Uint8Array(buffer);
  if (bytes[0] !== 0x1f || bytes[1] !== 0x8b || typeof DecompressionStream === "undefined") return bytes;
  const stream = new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"));
  return new Uint8Array(await new Response(stream).arrayBuffer());
}

function tracePath(ctx, rings, scale, close) {
  ctx.beginPath();
  for (const ring of rings) {
    if (!ring.length) continue;
    ctx.moveTo(ring[0].x * scale, ring[0].y * scale);
    for (let i = 1; i < ring.length; i += 1) ctx.lineTo(ring[i].x * scale, ring[i].y * scale);
    if (close) ctx.closePath();
  }
}

function fontWeight(layer) {
  const fonts = layer.layout?.["text-font"];
  const name = Array.isArray(fonts) && typeof fonts[0] === "string" ? fonts[0] : "";
  return /bold|semibold|medium/i.test(name) ? 600 : /italic/i.test(name) ? "italic 400" : 400;
}

/**
 * Paint one decoded tile. layers = simplifyStyle() output, z = tile zoom
 * (style zoom of a 512 px tile), lang = "ar" | "en" for label fallbacks.
 */
export function paintTile(ctx, tile, z, layers, {lang = "en", size = TILE_SIZE} = {}) {
  const labels = [];
  for (const layer of layers) {
    if (!layerVisibleAt(layer, z)) continue;
    const source = tile.layers[layer.sourceLayer];
    if (!source) continue;
    const scale = size / source.extent;
    for (let i = 0; i < source.length; i += 1) {
      const feature = source.feature(i);
      const fctx = {zoom: z, properties: feature.properties, geometryType: geometryTypeName(feature.type), id: feature.id};
      if (!filterMatches(layer.filter, fctx)) continue;
      const paint = resolvePaint(layer, fctx);
      if (layer.type === "fill") {
        if (feature.type !== 3) continue;
        const rings = feature.loadGeometry();
        ctx.globalAlpha = paint.opacity;
        ctx.fillStyle = paint.color;
        tracePath(ctx, rings, scale, true);
        ctx.fill("evenodd");
        if (paint.outline) { ctx.lineWidth = 1; ctx.strokeStyle = paint.outline; ctx.stroke(); }
      } else if (layer.type === "line") {
        if (feature.type === 1) continue;
        const rings = feature.loadGeometry();
        ctx.globalAlpha = paint.opacity;
        ctx.strokeStyle = paint.color;
        ctx.lineWidth = paint.width;
        ctx.lineCap = paint.cap === "round" || paint.cap === "square" ? paint.cap : "butt";
        ctx.lineJoin = paint.join === "round" || paint.join === "bevel" ? paint.join : "miter";
        ctx.setLineDash(paint.dash ? paint.dash.map((value) => value * Math.max(1, paint.width)) : []);
        tracePath(ctx, rings, scale, feature.type === 3);
        ctx.stroke();
        ctx.setLineDash([]);
      } else if (layer.type === "circle") {
        if (feature.type !== 1) continue;
        ctx.globalAlpha = paint.opacity;
        for (const ring of feature.loadGeometry()) {
          for (const point of ring) {
            ctx.beginPath();
            ctx.arc(point.x * scale, point.y * scale, paint.radius, 0, Math.PI * 2);
            ctx.fillStyle = paint.color;
            ctx.fill();
            if (paint.strokeColor && paint.strokeWidth > 0) { ctx.lineWidth = paint.strokeWidth; ctx.strokeStyle = paint.strokeColor; ctx.stroke(); }
          }
        }
      } else if (layer.type === "symbol") {
        // Point labels only (borders/imports carry <layer>_label points);
        // line-placed labels are not drawn in this simplified renderer.
        if (feature.type !== 1) continue;
        let text = textFor(layer.layout["text-field"], fctx, lang);
        if (!text) continue;
        if (paint.transform === "uppercase") text = text.toUpperCase();
        else if (paint.transform === "lowercase") text = text.toLowerCase();
        const point = feature.loadGeometry()[0]?.[0];
        if (point) labels.push({text, x: point.x * scale, y: point.y * scale, paint, weight: fontWeight(layer), placement: placement(layer, fctx)});
      }
    }
  }
  ctx.globalAlpha = 1;
  drawLabels(ctx, labels, size);
}

// text-anchor + text-offset (ems) -> shift of the label box centre, in ems.
const ANCHORS = {center: [0, 0], top: [0, 0.5], bottom: [0, -0.5], left: [0.5, 0], right: [-0.5, 0],
  "top-left": [0.5, 0.5], "top-right": [-0.5, 0.5], "bottom-left": [0.5, -0.5], "bottom-right": [-0.5, -0.5]};

function placement(layer, fctx) {
  const anchor = valueOr(layer.layout["text-anchor"], fctx, "center");
  const offset = valueOr(layer.layout["text-offset"], fctx, null);
  return {anchor: ANCHORS[anchor] ? anchor : "center",
          offset: Array.isArray(offset) && offset.length === 2 && offset.every(Number.isFinite) ? offset : [0, 0]};
}

// Each label is drawn by exactly ONE tile, complete: the tile that contains
// its anchor point (points in the tile buffer belong to the neighbour), and
// the box is nudged inside the tile instead of being cut at the tile edge
// (tiles are painted independently; nothing can draw the other half).
function clampCentre(centre, extent, size) {
  if (extent >= size) return size / 2;
  return Math.min(size - extent / 2, Math.max(extent / 2, centre));
}

function drawLabels(ctx, labels, size = TILE_SIZE) {
  const placed = [];
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.lineJoin = "round";
  for (const label of labels) {
    if (label.x < 0 || label.y < 0 || label.x >= size || label.y >= size) continue;
    const {paint} = label;
    const lines = label.text.split("\n").filter(Boolean);
    ctx.font = `${label.weight} ${Math.round(paint.size)}px ${FONT_FAMILY}`;
    const lineHeight = paint.size * 1.2;
    const width = Math.max(...lines.map((line) => ctx.measureText(line).width));
    const height = lineHeight * lines.length;
    // Box centre: anchor point + text-offset (ems) + half the box towards the anchor side.
    const [ax, ay] = ANCHORS[label.placement?.anchor] || ANCHORS.center;
    const [ox, oy] = label.placement?.offset || [0, 0];
    const cx = clampCentre(label.x + ox * paint.size + ax * width, width + 4, size);
    const cy = clampCentre(label.y + oy * paint.size + ay * height, height + 4, size);
    const box = [cx - width / 2 - 2, cy - height / 2 - 2, cx + width / 2 + 2, cy + height / 2 + 2];
    // Simple collision test against already placed labels (style order wins).
    if (placed.some((other) => box[0] < other[2] && box[2] > other[0] && box[1] < other[3] && box[3] > other[1])) continue;
    placed.push(box);
    ctx.globalAlpha = paint.opacity;
    lines.forEach((line, index) => {
      const y = cy - height / 2 + lineHeight * (index + 0.5);
      // Canvas text shapes Arabic itself; rtl keeps punctuation/digits in place.
      ctx.direction = isRtl(line) ? "rtl" : "ltr";
      if (paint.haloWidth > 0 && paint.haloColor) {
        ctx.lineWidth = paint.haloWidth * 2;
        ctx.strokeStyle = paint.haloColor;
        ctx.strokeText(line, cx, y);
      }
      ctx.fillStyle = paint.color;
      ctx.fillText(line, cx, y);
    });
  }
  ctx.globalAlpha = 1;
  ctx.direction = "ltr";
}

