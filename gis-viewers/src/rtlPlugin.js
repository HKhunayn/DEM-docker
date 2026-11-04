// MapLibre's setRTLTextPlugin(url) loads a CLASSIC script in its workers
// (importScripts) and waits up to 5 s for it to call
// self.registerRTLTextPlugin({applyArabicShaping, processBidirectionalText,
// processStyledBidirectionalText}). @mapbox/mapbox-gl-rtl-text@1.0.0 ships
// an ES module (src/rtl.js: createRTL(fetch(wasm))) + the ICU wasm instead of
// the old UMD build, so the viewer builds that classic script itself from the
// package's own files, served locally by Vite (no CDN).

const EXPORT = "export async function createRTL(";

/**
 * Classic worker script source: the package's createRTL() + a registration
 * that fetches the (absolute) wasm URL. Throws when the package layout no
 * longer matches, so a dependency bump fails loudly in the tests.
 */
export function rtlPluginSource(rtlModuleSource, wasmUrl) {
  const source = String(rtlModuleSource || "");
  if (!source.includes(EXPORT)) throw new Error("Unexpected @mapbox/mapbox-gl-rtl-text layout: createRTL export not found");
  if (/^\s*(import|export)\s/m.test(source.replace(EXPORT, "async function createRTL("))) {
    throw new Error("Unexpected @mapbox/mapbox-gl-rtl-text layout: extra imports/exports in rtl.js");
  }
  const body = source.replace(EXPORT, "async function createRTL(");
  return `(function () {\n${body}\n` +
    `createRTL(fetch(${JSON.stringify(String(wasmUrl))})).then(function (plugin) { self.registerRTLTextPlugin(plugin); },\n` +
    `  function (error) { console.error("RTL text plugin failed to load", error); });\n})();\n`;
}
