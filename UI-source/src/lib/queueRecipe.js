// ============================================================
// Queue recipes: a waiting download stores HOW to build its args, not the args.
//
// Why: user rule (2026-10-17): every setting is resolved when the item STARTS;
// the only exception is a field the user explicitly changed in a per-download
// form (the New tab, or the Search tab's "Download settings" dialog), which
// keeps the user's value. A recipe is `{ kind, input }`: `input` holds only job
// data plus the form's sparse edits.
//
// Since P2 the app core resolves recipes (aio_core/recipe.py final_args, grep
// `def final_args`), at start time and for the Queue tab's badges; the renderer
// only BUILDS them and hands them to enqueueDownload. The recipe kinds and
// their inputs are documented in recipe.py's header. A recipe is persisted in
// download_queue.json, so changing an input shape there must keep reading the
// old one.
//
// This file keeps the one builder with logic of its own (libraryRecipe,
// consumer: components/LibraryTab.jsx). The other kinds are object literals at
// their call sites (grep `kind: "search"`, `kind: "newTab"`, `kind: "defaultsPlus"`).
// ============================================================

// Recipe for a library update download. Keeps only the three series fields
// aio_core/recipe.py's library kind reads, so a queued item doesn't carry (or
// persist) the whole .aio_series.json.
//
// kind "volume": `chapters` holds VOLUME labels, and format/language come from
// the ledger's "volumes" block (never the chapter format: series_ledger.py
// kind_view). A block without a format leaves it undefined, so the core falls
// back to the shared default format (user decision 2026-11-06: one format
// setting for both kinds). `kind` is only written for volumes, so a chapter
// recipe persists exactly as before.
export function libraryRecipe(meta, chapters, folderPath, kind = "chapter") {
  const m = meta || {};
  if (kind === "volume") {
    const v = m.volumes && typeof m.volumes === "object" && !Array.isArray(m.volumes) ? m.volumes : {};
    return {
      kind: "library",
      input: {
        meta: { format: v.format || undefined, language: v.language || m.language, site: m.site },
        chapters,
        folderPath: folderPath || undefined,
        kind: "volume",
      },
    };
  }
  return {
    kind: "library",
    input: {
      meta: { format: m.format, language: m.language, site: m.site },
      chapters,
      folderPath: folderPath || undefined,
    },
  };
}
