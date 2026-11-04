import test from "node:test";
import assert from "node:assert/strict";
import {readFile} from "node:fs/promises";
import vm from "node:vm";
import {rtlPluginSource} from "./rtlPlugin.js";

const PACKAGE = new URL("../node_modules/@mapbox/mapbox-gl-rtl-text/", import.meta.url);

test("rtlPluginSource rejects an unexpected package layout", () => {
  assert.throws(() => rtlPluginSource("export default 1", "/x.wasm"), /createRTL export not found/);
  assert.throws(() => rtlPluginSource("import x from 'y';\nexport async function createRTL(s) {}", "/x.wasm"), /extra imports/);
});

test("the generated classic script registers a working RTL plugin (real wasm)", async () => {
  const source = await readFile(new URL("src/rtl.js", PACKAGE), "utf8");
  const wasm = await readFile(new URL("dist/mapbox-gl-rtl-text.wasm", PACKAGE));
  const script = rtlPluginSource(source, "http://viewer.test/assets/rtl.wasm");
  const fetched = [];
  const registered = new Promise((resolve, reject) => {
    const context = vm.createContext({
      self: {registerRTLTextPlugin: resolve},
      fetch: async (url) => { fetched.push(url); return new Response(wasm, {headers: {"content-type": "application/wasm"}}); },
      WebAssembly, TextDecoder, Uint16Array, Int32Array, console: {error: reject},
    });
    new vm.Script(script).runInContext(context);   // classic script: no import/export
  });
  const plugin = await registered;
  assert.deepEqual(fetched, ["http://viewer.test/assets/rtl.wasm"]);
  const shaped = plugin.applyArabicShaping("سلام");
  assert.notEqual(shaped, "سلام", "Arabic letters become presentation forms");
  const [line] = plugin.processBidirectionalText(shaped, []);
  assert.equal([...line].length, [...shaped].length);
  assert.equal(line, [...shaped].reverse().join(""), "visual order is right-to-left");
  assert.equal(typeof plugin.processStyledBidirectionalText, "function");
});
