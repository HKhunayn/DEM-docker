// Minimal Mapbox Vector Tile (spec v2) encoder for test fixtures and the dev
// mock engine (scripts/mock-vector-engine.mjs). Not used by the app.
import {PbfWriter} from "pbf";

const zigzag = (n) => (n << 1) ^ (n >> 31);
const command = (id, count) => (id & 7) | (count << 3);

function encodeGeometry(type, rings) {
  const out = []; let cx = 0; let cy = 0;
  const point = ([x, y]) => { out.push(zigzag(x - cx), zigzag(y - cy)); cx = x; cy = y; };
  for (const ring of rings) {
    if (type === 1) { out.push(command(1, ring.length)); ring.forEach(point); continue; }
    out.push(command(1, 1)); point(ring[0]);
    const rest = type === 3 ? ring.slice(1, -1) : ring.slice(1);
    out.push(command(2, rest.length)); rest.forEach(point);
    if (type === 3) out.push(command(7, 1));
  }
  return out;
}

/**
 * layers: [{name, extent?, features: [{type: 1|2|3, properties, rings: [[[x, y], ...]]}]}]
 * (tile coordinates; polygon rings closed, outer ring clockwise in screen space).
 */
export function encodeTile(layers) {
  const pbf = new PbfWriter();
  for (const layer of layers) {
    pbf.writeMessage(3, (l, w) => {
      w.writeVarintField(15, 2);
      w.writeStringField(1, l.name);
      const keys = []; const values = [];
      for (const feature of l.features) {
        const tags = [];
        for (const [key, value] of Object.entries(feature.properties || {})) {
          if (!keys.includes(key)) keys.push(key);
          if (!values.includes(value)) values.push(value);
          tags.push(keys.indexOf(key), values.indexOf(value));
        }
        w.writeMessage(2, (f, fw) => {
          fw.writePackedVarint(2, tags);
          fw.writeVarintField(3, f.type);
          fw.writePackedVarint(4, encodeGeometry(f.type, f.rings));
        }, feature);
      }
      keys.forEach((key) => w.writeStringField(3, key));
      values.forEach((value) => w.writeMessage(4, (v, vw) => {
        if (typeof v === "string") vw.writeStringField(1, v); else vw.writeDoubleField(3, v);
      }, value));
      w.writeVarintField(5, l.extent || 4096);
    }, layer);
  }
  return pbf.finish();
}

