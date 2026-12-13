// ============================================================
// shared/series-identity.js: the small, synchronous series-identity and
// chapter-label rules Device Sync (electron/sync/) needs on the main
// process, where it cannot wait on the app core for every comparison.
//
// What it owns:
//   - normalizeSeriesUrl / seriesIdentityKey: when two folders, ledgers or
//     device copies are the SAME SERIES (site+hid first, then the URL; never
//     the title).
//   - KOMIKKU_CH_RE: what a Komikku-style chapter filename looks like
//     (sync/chapter-labels.js recognition parity with the library scan).
//   - compareChapterLabels: numeric label order, non-numeric labels last.
//
// History: these lived in library.js, series-merge.js and series-ledger.js
// until P3 S6 moved the library to the app core (aio_core/library/) and
// deleted those files (plan sync-temp/plans/android-shared-ui.md §15.7, D-8:
// the pure helpers stay JS with Python twins). The code is unchanged from
// git 1d8e8b5.
//
// Twins (change both sides together; tests/test_series_identity_twins.py runs
// this file under node against the Python and against the 1d8e8b5 originals):
//   normalizeSeriesUrl  ↔ aio_core/library/scan.py normalize_series_url
//                         (also aio-dl.py _normalize_series_url,
//                         library_state.py normalize_series_url)
//   seriesIdentityKey   ↔ aio_core/library/scan.py series_identity_key
//                         (also library_state.py series_identity_key)
//   KOMIKKU_CH_RE       ↔ aio_core/library/chapters.py KOMIKKU_CH_RE
//   compareChapterLabels ↔ aio_core/library/ledger_view.py compare_item_labels
//
// Read by: sync/service.js, planner.js, pc-inventory.js, naming.js,
// chapter-labels.js. Stdlib-free on purpose.
// ============================================================
"use strict";

// Match a Komikku-style chapter filename. Anchored at start, so a legacy
// "<title> Ch <num>" file never trips this (the title prefix wouldn't be
// "Vol.XX " or empty). The number capture allows integer + optional
// decimal + optional single alphabetic suffix, e.g. "005", "005.5",
// "005a", "005.5a". The leading volume prefix is permissive (`\S+`) so
// non-numeric volume labels (only hit by Python's str-fallback branch in
// aio-dl.py _komikku_chapter_filename) still parse.
const KOMIKKU_CH_RE = /^(?:Vol\.\S+\s+)?Ch\.(\d+(?:\.\d+)?[a-z]?)/i;

/**
 * Comparable form of a stored series URL; "" when there isn't one.
 *
 * A list is reduced to its first element (args.comic_url is a list until
 * aio-dl.py main() collapses it, and older metadata could hold either shape),
 * scheme/host are case-folded, a leading www. and a trailing slash are
 * dropped. The PATH is left alone: plenty of sites serve case-sensitive slugs.
 */
function normalizeSeriesUrl(value) {
  const raw = Array.isArray(value) ? value[0] : value;
  const text = String(raw || "").trim().replace(/\/+$/, "");
  if (!text) return "";
  const m = text.match(/^(https?:\/\/)(?:www\.)?([^/]+)(.*)$/i);
  if (!m) return text.toLowerCase();
  return m[1].toLowerCase() + m[2].toLowerCase() + m[3];
}

/**
 * Grouping key for a series, or null when the metadata can't identify one.
 *
 * site+hid first because it survives a URL changing (domain rotation), URL
 * second because it survives a site changing its id scheme. A folder with
 * neither is ungroupable and stays on its own: never fall back to the title,
 * which is the exact signal that proved untrustworthy (a site renaming a
 * series used to fork a second folder; tests/test_series_folder_identity.py).
 *
 * @param {object|null} seriesMeta - parsed .aio_series.json
 * @returns {string|null}
 */
function seriesIdentityKey(seriesMeta) {
  if (!seriesMeta || typeof seriesMeta !== "object") return null;
  const site = String(seriesMeta.site || "").trim();
  const hid = String(seriesMeta.hid || "").trim();
  if (site && hid) return `hid:${site}:${hid}`;
  const url = normalizeSeriesUrl(seriesMeta.url);
  return url ? `url:${url}` : null;
}

/**
 * Array#sort comparator for chapter labels: by parseFloat, with non-numeric
 * labels sorted last among themselves rather than poisoning the comparator
 * with NaN (which makes Array#sort order-dependent). "5.1" and "5.10" compare
 * equal here; sync/chapter-labels.js tie-breaks with a collator.
 */
function compareChapterLabels(a, b) {
  const fa = parseFloat(a);
  const fb = parseFloat(b);
  if (Number.isNaN(fa) || Number.isNaN(fb)) {
    if (Number.isNaN(fa) && Number.isNaN(fb)) return a < b ? -1 : a > b ? 1 : 0;
    return Number.isNaN(fa) ? 1 : -1;
  }
  return fa - fb;
}

module.exports = { KOMIKKU_CH_RE, normalizeSeriesUrl, seriesIdentityKey, compareChapterLabels };
