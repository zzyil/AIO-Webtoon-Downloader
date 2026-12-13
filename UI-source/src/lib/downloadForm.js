// ============================================================
// New-tab download form: defaults, sparse edits, and the format gates.
//
// The pure half of components/DownloadTab.jsx (SearchTab's dialog shares
// applyEdits). The args a New-tab download starts with are built by the app
// core since P2 (aio_core/recipe.py build_new_tab_args, kind "newTab"), from
// the form's sparse edits and the settings saved when the item STARTS, not
// when it was queued. DEFAULT_FORM here and recipe.DEFAULT_FORM are twins
// (tests/test_aio_core_argv.py test_default_form_twin_matches_the_renderer).
//
// THE EDITS MODEL. The form's state is a SPARSE object holding only the fields
// the user changed (`edits`). What the form shows is
// `{...formDefaults(settings), ...edits}`, so any field the user didn't change
// shows, and downloads with, the current Settings value. Keeping only the edits
// is also what defines "explicitly changed" for the queue: a waiting New-tab
// item pins exactly its edits and follows Settings for everything else
// (user rule 2026-10-17). applyEdits drops a key whose new value equals the
// current default, so toggling a field back counts as "not changed".
// ============================================================

import { platformDefault } from "./platform.js";

// ── DEFAULT VALUES ──
// Match aio-dl.py's defaults so you can start a basic download
// without changing anything.
//
// NOTE on quality=100 vs aio-dl.py's argparse default of 85:
// Phase G4 in aio-dl.py reads `_user_set_quality` from sys.argv; any explicit
// --quality < 100 disables the CBZ byte-preserving fast-path. A New-tab
// download always emits --quality from form state, so a default of 85 would force every
// CBZ download into the slow decode/re-encode path. Keep this at 100 unless you
// also revisit Phase G4. Direct CLI users still get aio-dl.py's argparse
// default of 85 — the divergence is intentional.

export const DEFAULT_FORM = {
  urls: "",
  format: "pdf",
  epubLayout: "vertical",
  quality: 100,
  scaling: 100,
  width: "",
  aspectRatio: "",
  chapters: "all",
  language: "en",
  noPartials: false,
  keepChapters: false,
  noFinalFile: false,
  keepImages: false,
  noProcessing: false,
  noCleanup: false,
  splitMode: "none",
  splitValue: "",
  group: "",
  excludeGroup: "",
  // "avoid" mirrors aio-dl.py's --mtl default: machine-translated versions
  // rank below every human one but are still used when they're the only
  // version of a chapter.
  mtl: "avoid",
  mixByUpvote: false,
  cookies: "",
  jobs: 1,
  imageWorkers: 3,
  httpTimeout: 30,
  httpMaxRetries: 6,
  httpBackoffBase: 1.0,
  httpBackoffCap: 45,
  netMinGap: 0.25,
  missedRetries: 2,
  noRetryMissedChapters: false,
  // Multi-source fallback (also exposed in Search tab; applies here for
  // direct-URL downloads). When enabled, aio-dl.py pre-fetches chapter
  // lists from cross-site alternatives so per-chapter download failures
  // can fall over to another source instead of aborting. Quality floor
  // gates which alternatives qualify (mirror of --multi-source-quality-min).
  multiSource: false,
  multiSourceQualityMin: 0.65,
  // Lazy-discovery modifier (--multi-source-lazy, 2026-07-02): defer the
  // cross-site discovery until a chapter fails. Opt-out nested in the
  // multi-source opt-in — DownloadTab's multiSource switch resets it to true
  // on enable, and consumers treat absent as on (`!== false`) so settings
  // dicts saved before the field existed stay lazy. The New-tab args forward
  // only an explicit false; the argv builder (aio_core/argv.py build_cli_args)
  // emits the flag whenever multiSource is on and this isn't false.
  multiSourceLazy: true,
  // CBZ byte-preservation (Phase F, 2026-05-07). True = use original wire
  // bytes when --format cbz with --scaling 100 and no --width/--quality
  // override. False emits --no-cbz-preserve-originals and forces the
  // legacy decode/recombine/re-encode path. Settings tab provides the
  // global default; the New tab has no per-job control for it.
  cbzPreserveOriginals: true,
  // LINE Webtoon WebP recompression (Phase 1, 2026-05-11). Re-encodes
  // each downloaded page from PNG/JPEG to lossy WebP at the chosen quality
  // before packaging. Only fires on webtoons.com (Python checks
  // handler.name === "linewebtoon"); silently no-ops elsewhere.
  webtoonRecompress: false,
  webtoonRecompressQuality: 85,
  webtoonRecompressMethod: 4,
  // Content-aware JXL/AVIF transcode (--modernize, CBZ-only). No New-tab
  // control: these come from settings.defaults via formDefaults().
  // The New-tab args carry them when recipe.py's modernize_allowed; aio_core/argv.py
  // build_cli_args maps modernize* → --modernize* and strips the family if the
  // CBZ fast-path is disabled. aio-dl.py: grep '--modernize compatibility checks'.
  modernize: false,
  // Fully-reversible archival preset — resolved by aio_core/argv.py build_cli_args
  // into the forced PAIR --modernize-format jxl + --modernize-distance 0
  // (auto + distance 0 is NOT reversible: color pages would still take the
  // always-lossy AVIF branch). SettingsTab owns the toggle.
  modernizeReversible: false,
  modernizeFormat: "auto",
  modernizeQuality: 90,
  modernizeDistance: 1.0,
  modernizeMinSaving: 0.92,
  // CPU<->size encoder knobs (no pixel change). INVERSE axes: higher JXL effort
  // = slower/smaller; higher AVIF speed = faster/larger. Defaults = sweet spot.
  modernizeEffort: 7,           // JXL effort 1-9 → --modernize-effort
  modernizeAvifSpeed: 6,        // AVIF speed 0-10 → --modernize-avif-speed
  // Komikku-compatible per-chapter CBZ output (2026-05-12, Komikku LocalSource format).
  // When on, Python force-coerces format=cbz / keep-chapters / no-final-file,
  // writes per-chapter ComicInfo.xml inside each CBZ, plus cover.jpg +
  // details.json at the series-folder root.
  komikku: false,
  // Chapters | Volumes switch (DownloadTab). JOB DATA, not a setting: it is
  // only valid for a URL on a site with native volumes, so it never belongs
  // in settings.defaults (SettingsTab has no control for it, and
  // formDefaults below forces it back to false whatever a saved dict holds).
  downloadVolumes: false,
};

// What an untouched New tab shows: the hardcoded form defaults under the
// user's saved download defaults (SettingsTab owns those). DEFAULT_FORM's
// format is desktop's; the platform's sits between (twin: aio_core/recipe.py
// form_defaults).
export function formDefaults(settings) {
  // downloadVolumes is job data (see DEFAULT_FORM); never inherited.
  return {
    ...DEFAULT_FORM,
    format: platformDefault(settings, "format", DEFAULT_FORM.format),
    ...(settings?.defaults || {}),
    downloadVolumes: false,
  };
}

// Value equality for form fields (strings, numbers, booleans; arrays/objects
// compare by content). Used to decide whether a write is an edit at all.
export function sameFormValue(a, b) {
  return JSON.stringify(a) === JSON.stringify(b);
}

// Apply `patch` to a sparse edits object against `baseline` (the values the
// form shows for unedited fields). A key whose new value equals the baseline is
// REMOVED, so it follows later Settings changes; any other value is kept as an
// edit. Returns a new object; `edits` is not mutated. Shared by the New tab
// (baseline = formDefaults(settings)) and SearchTab's download dialog
// (baseline = searchDialogInitial(...)).
export function applyEdits(edits, patch, baseline) {
  const next = { ...(edits || {}) };
  const base = baseline || {};
  for (const [k, v] of Object.entries(patch || {})) {
    if (sameFormValue(v, base[k])) delete next[k];
    else next[k] = v;
  }
  return next;
}

// --webtoon-recompress needs an archive to write the converted pages into,
// so aio-dl.py rejects it for --format pdf/none (hard error at startup,
// see the --webtoon-recompress validation block in aio-dl.py). --komikku
// coerces format→cbz BEFORE that check, so recompress stays valid when
// Komikku is on regardless of the selected format.
export function recompressAllowed(form) {
  return !!(form.komikku || form.format === "cbz" || form.format === "epub");
}

// recompressAllowed is DERIVED, never written into the form: the format buttons
// used to write webtoonRecompress = false, which under the edits model would
// have pinned "off" against Settings after a PDF→CBZ round trip. The --modernize
// gate is aio_core/recipe.py modernize_allowed (the New tab has no control for it).
