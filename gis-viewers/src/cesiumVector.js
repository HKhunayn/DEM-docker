// CesiumJS has no native Mapbox Vector Tile support: this ImageryProvider
// fetches a vector set's .pbf tiles (gzip MVT; the browser undoes the
// Content-Encoding), decodes them with @mapbox/vector-tile + pbf and paints a
// SIMPLIFIED version of the set's MapLibre style (vectorStyle.js) on 512 px
// canvases: fill / line / circle + canvas text labels (the canvas shapes
// Arabic itself; Arabic strings are drawn with direction = "rtl").
// Levels deeper than the set's maxzoom are upsampled by Cesium.
import * as Cesium from "cesium";
import {VectorTile} from "@mapbox/vector-tile";
import {PbfReader} from "pbf";
import {TILE_SIZE, paintTile, tileBytes} from "./vectorPaint.js";

function makeCanvas(width, height) {
  if (typeof OffscreenCanvas !== "undefined") return new OffscreenCanvas(width, height);
  const canvas = document.createElement("canvas");
  canvas.width = width; canvas.height = height;
  return canvas;
}

function isCancelled(request) {
  return request?.state === Cesium.RequestState.CANCELLED;
}

// One shared transparent tile for "nothing here" answers (204, errors).
// Its 2D context MUST be created: a canvas that never had a context is
// uploaded by WebGL as OPAQUE BLACK (seen as black bands at the set's edges).
let empty = null;
function emptyTile() {
  if (!empty) {
    empty = makeCanvas(1, 1);
    empty.getContext("2d").clearRect(0, 0, 1, 1);
  }
  return empty;
}

function tileUrl(template, z, x, y) {
  return template.replace("{z}", z).replace("{x}", x).replace("{y}", y);
}

/**
 * Cesium ImageryProvider for one vector set.
 * Options: template (XYZ .pbf URL), bounds [w,s,e,n], minzoom, maxzoom,
 * layers (simplifyStyle() output), lang, credit, onError(error) (tile
 * failures; the tile is left transparent instead of retried forever).
 */
export class VectorImageryProvider {
  constructor(options = {}) {
    if (!options.template) throw new Error("Vector drape needs a tile URL template");
    this._template = options.template;
    this._layers = Array.isArray(options.layers) ? options.layers : [];
    this._lang = options.lang === "ar" ? "ar" : "en";
    this._onError = typeof options.onError === "function" ? options.onError : null;
    this._tilingScheme = new Cesium.WebMercatorTilingScheme();
    const b = options.bounds;
    const valid = Array.isArray(b) && b.length === 4 && b.every(Number.isFinite);
    // Web Mercator stops at +-85.0511 deg; clamp so the rectangle stays inside
    // the scheme. Cesium requests no tile outside it.
    this._rectangle = valid
      ? Cesium.Rectangle.fromDegrees(b[0], Math.max(b[1], -85.05112878), b[2], Math.min(b[3], 85.05112878))
      : this._tilingScheme.rectangle;
    this._minimumLevel = Number.isFinite(options.minzoom) ? Math.max(0, options.minzoom) : 0;
    this._maximumLevel = Number.isFinite(options.maxzoom) ? options.maxzoom : 14;
    this._errorEvent = new Cesium.Event();
    this._credit = options.credit ? new Cesium.Credit(options.credit) : undefined;
  }

  get tileWidth() { return TILE_SIZE; }
  get tileHeight() { return TILE_SIZE; }
  get maximumLevel() { return this._maximumLevel; }
  // Cesium requests level 0 first regardless; below the set's minzoom the
  // tiles are simply empty (204) and drawn transparent.
  get minimumLevel() { return 0; }
  get tilingScheme() { return this._tilingScheme; }
  get rectangle() { return this._rectangle; }
  get tileDiscardPolicy() { return undefined; }
  get errorEvent() { return this._errorEvent; }
  get credit() { return this._credit; }
  get proxy() { return undefined; }
  get hasAlphaChannel() { return true; }

  getTileCredits() { return undefined; }
  pickFeatures() { return undefined; }

  async _render(buffer, level) {
    const bytes = await tileBytes(buffer);
    if (!bytes || level < this._minimumLevel) return emptyTile();
    const canvas = makeCanvas(TILE_SIZE, TILE_SIZE);
    const tile = new VectorTile(new PbfReader(bytes));
    paintTile(canvas.getContext("2d"), tile, level, this._layers, {lang: this._lang});
    return canvas;
  }

  requestImage(x, y, level, request) {
    const url = tileUrl(this._template, level, x, y);
    const fetched = new Cesium.Resource({url, request}).fetchArrayBuffer();
    if (!fetched) return undefined;   // throttled by Cesium's RequestScheduler
    return fetched.then(
      (buffer) => this._render(buffer, level).catch((error) => {
        this._onError?.(new Error(`tile ${level}/${x}/${y} could not be decoded: ${error?.message || error}`));
        return emptyTile();
      }),
      (error) => {
        if (isCancelled(request)) throw error;   // Cesium re-requests when needed
        // 204 has no body (handled above); 404 / network errors: leave the
        // tile transparent instead of an endless error loop.
        if (error?.statusCode !== 404) this._onError?.(new Error(`tile ${level}/${x}/${y} failed${error?.statusCode ? ` (${error.statusCode})` : ""}`));
        return emptyTile();
      },
    );
  }
}
