// What the Search tab's "Download settings" dialog (SearchTab.jsx:
// SearchDownloadOptionsDialog) shows before any edit. The dialog keeps only the
// fields the user changed (lib/downloadForm.js:applyEdits, baseline =
// searchDialogInitial); a queued search item stores those edits in its recipe
// and the app core builds the args when it STARTS, from the settings saved then
// (aio_core/recipe.py, kind "search"; its search_dialog_initial is this
// function's twin, compared by tests/test_aio_core_search_dialog_twin.py).

import { platformDefault } from "./platform.js";

// Komikku's per-chapter output cannot hold volumes: aio-dl.py's --komikku
// coerces --download-volumes OFF, so "volumes 1-3" would quietly become
// chapters 1-3. Every volume path refuses with this text (twin:
// aio_core/recipe.py KOMIKKU_VOLUMES_MESSAGE).
export const KOMIKKU_VOLUMES_MESSAGE =
  "Volume downloads are off while Komikku mode is on (Komikku output is per chapter).";

// What the dialog shows before any edit. `multiSource` is the SEARCH's own
// flag, not a Setting: the prefetched alternatives only exist for that search
// (aio_core/recipe.py confirm_search_args), so it is job data and never follows
// Settings.
export function searchDialogInitial(settings, multiSource) {
  const d = settings?.defaults || {};
  return {
    format: d.format || platformDefault(settings, "format", "pdf"),
    epubLayout: d.epubLayout || "vertical",
    chapters: "all",
    group: d.group || "",
    language: d.language || settings?.searchOpts?.searchLanguage || "en",
    quality: d.quality ?? 100,
    keepChapters: !!d.keepChapters,
    keepImages: !!d.keepImages,
    noFinalFile: !!d.noFinalFile,
    // Follows settings.defaults.komikku like the New tab's toggle
    // (downloadForm.js:formDefaults). Python's --komikku coerces format→cbz,
    // keep-chapters and no-final-file itself, so the dialog leaves those alone.
    komikku: !!d.komikku,
    multiSource: !!multiSource,
    // Chapters | Volumes switch (ItemKindSwitch). Job data like the New tab's
    // (downloadForm.js DEFAULT_FORM.downloadVolumes): always starts on
    // chapters, never follows Settings.
    downloadVolumes: false,
  };
}
