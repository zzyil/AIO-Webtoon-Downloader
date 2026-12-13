// ============================================================
// LIBRARY HOST (desktop): the two things the app core's library scan asks
// the host for (aio_core/library/, plan sync-temp/plans/android-shared-ui.md §15.4).
//
//   host.collate {groups:[{options, strings}]} → per group, a dense rank per
//     string under `new Intl.Collator(undefined, options)`: equal under the
//     collator = equal rank. The core sorts by these ranks, which reproduces
//     the deleted library.js's (git 1d8e8b5) naturalCompare / localeCompare
//     order exactly (a collator is
//     a consistent order, so a stable sort by rank equals a stable sort by the
//     comparator). Asked of the host because ICU's order cannot be copied.
//   host.pdfThumb {pdfPath, outPath} → page 1 of the PDF as a 180 px JPEG at
//     outPath (was library.js generateThumbnail). mupdf (WASM) runs on main:
//     a worker cannot load it from the asar (hash-pool.js header), and one
//     PDF at a time keeps memory bounded (the core sends them one by one).
//     The file is written to a temp name and renamed.
//
// Used by: main.js (grep libraryHostMethods). Depends on: mupdf (ESM, lazy).
// ============================================================

const fs = require("fs");

const THUMB_WIDTH = 180;
const JPEG_QUALITY = 75;

function rankGroup(options, strings) {
  const compare = new Intl.Collator(undefined, options || {}).compare;
  const uniq = [...new Set(strings)].sort(compare);
  const rank = new Map();
  let r = -1;
  for (let i = 0; i < uniq.length; i++) {
    if (i === 0 || compare(uniq[i - 1], uniq[i]) !== 0) r++;
    rank.set(uniq[i], r);
  }
  return strings.map((s) => rank.get(s));
}

function collate(p) {
  if (!p || !Array.isArray(p.groups)) throw new Error("bad host.collate params");
  return p.groups.map((g) => rankGroup(g && g.options, Array.isArray(g && g.strings) ? g.strings.map(String) : []));
}

let mupdfModule = null;
async function loadMupdf() {
  if (!mupdfModule) mupdfModule = await import("mupdf");
  return mupdfModule;
}

// One render at a time, whoever asks: a 500 MB PDF is read whole into memory.
let chain = Promise.resolve();

function pdfThumb(p) {
  if (!p || typeof p.pdfPath !== "string" || typeof p.outPath !== "string") throw new Error("bad host.pdfThumb params");
  const run = chain.then(() => renderPdfThumb(p.pdfPath, p.outPath));
  chain = run.catch(() => {});
  return run;
}

async function renderPdfThumb(pdfPath, outPath) {
  if (fs.existsSync(outPath)) return { ok: true, existed: true };
  const mupdf = await loadMupdf();
  const fileData = fs.readFileSync(pdfPath);
  let doc = null;
  let page = null;
  let pixmap = null;
  try {
    doc = mupdf.Document.openDocument(fileData, "application/pdf");
    page = doc.loadPage(0);
    const bounds = page.getBounds();
    const scale = THUMB_WIDTH / (bounds[2] - bounds[0]);
    pixmap = page.toPixmap(mupdf.Matrix.scale(scale, scale), mupdf.ColorSpace.DeviceRGB, false);
    const tmp = `${outPath}.${process.pid}.tmp`;
    fs.writeFileSync(tmp, pixmap.asJPEG(JPEG_QUALITY));
    fs.renameSync(tmp, outPath);
    return { ok: true };
  } finally {
    // mupdf objects live in WASM memory: without destroy() each render leaks the PDF.
    if (pixmap) try { pixmap.destroy(); } catch {}
    if (page) try { page.destroy(); } catch {}
    if (doc) try { doc.destroy(); } catch {}
  }
}

function libraryHostMethods() {
  return { "host.collate": collate, "host.pdfThumb": pdfThumb };
}

module.exports = { libraryHostMethods, rankGroup };
