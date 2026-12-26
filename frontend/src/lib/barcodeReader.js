// One barcode engine for both apps: the phone's own BarcodeDetector when it
// reads our formats, otherwise (iPhone, most Androids) zxing-wasm, the same
// engine, with its .wasm self-hosted at /assets/logistics_portal/.
let zx = null;
let zxFailed = false; // the library keeps a failed .wasm load for good: drop it
async function zxingClass() {
  if (!zx || zxFailed) {
    const m = await import("barcode-detector/ponyfill");
    if (zxFailed) { m.purgeZXingModule(); zxFailed = false; }
    m.setZXingModuleOverrides({
      locateFile: (path, prefix) => (path.endsWith(".wasm") ? "/assets/logistics_portal/zxing_reader.wasm" : prefix + path),
    });
    zx = m.BarcodeDetector;
  }
  return zx;
}

/** A reader for `formats`, or null when nothing on this phone reads them.
 *  `detect(source)` returns the detector's own results and never throws;
 *  `dead()` is true once the engine itself does not work (its .wasm did not
 *  load), which would otherwise look like a camera that sees no barcode. */
export async function makeReader(formats) {
  let native = false;
  let det = null;
  if (window.BarcodeDetector) {
    try {
      const have = await window.BarcodeDetector.getSupportedFormats();
      const ok = formats.filter((f) => have.includes(f));
      if (ok.length) { det = new window.BarcodeDetector({ formats: ok }); native = true; }
    } catch (_) { /* fall through to zxing */ }
  }
  if (!det) {
    try { det = new (await zxingClass())({ formats }); } catch (_) { return null; }
  }
  let failed = 0;
  return {
    dead: () => !native && failed >= 8,
    async detect(source) {
      try {
        const found = await det.detect(source);
        failed = 0;
        return found || [];
      } catch (e) {
        // Some Androids list the formats and then refuse every frame (the
        // Play Services part is missing). Four in a row is not a bad frame.
        failed++;
        if (!native && failed >= 8) zxFailed = true;
        if (native && failed >= 4) {
          native = false;
          failed = 0;
          try { det = new (await zxingClass())({ formats }); } catch (_) { failed = 8; }
        }
        return [];
      }
    },
  };
}
