// ============================================================
// downloadsView — the pure rules hooks/useDownloader.js applies to the core's
// downloads view (no React, no IPC; tests/test_aio_core_renderer_view.py
// imports this module under Node).
//
// The core (aio_core/queue.py view/run_view, aio_core/downloads.py events)
// sends whole views on "downloads-changed" and per-run progress pushes on
// "download-progress" between them. Both are ordered by (epoch, n): epoch =
// the core process's start time, n = the view's seq or the run's rev. A
// restarted core counts from 0 again under a newer epoch, so n alone would
// freeze the cards after a core crash.
// ============================================================

export const LOG_CAP = 5000;
export const EMPTY_VIEW = Object.freeze({ seq: -1, epoch: -1, anchorId: null, paused: false, pausedReason: null, queue: [], runs: {} });

/** (epoch, n) is at least as new as (prevEpoch, prevN). Missing n counts as newest. */
export function isNewer(epoch, n, prevEpoch, prevN) {
  const e = typeof epoch === "number" ? epoch : 0;
  const pe = typeof prevEpoch === "number" ? prevEpoch : 0;
  if (e !== pe) return e > pe;
  return typeof n !== "number" || n >= prevN;
}

/** The view to keep: the incoming one unless it is older (a stale call reply). */
export function nextView(prev, v) {
  if (!v || typeof v !== "object") return prev;
  return isNewer(v.epoch, v.seq, prev.epoch, prev.seq) ? v : prev;
}

/** Overlay after a progress push: kept only when strictly newer than the held push. */
export function nextOverlay(prev, { downloadId, progress, rev, epoch }) {
  const cur = prev[downloadId];
  if (cur && !isNewer(epoch, rev, cur.epoch, cur.rev + 1)) return prev;
  return { ...prev, [downloadId]: { progress, rev: typeof rev === "number" ? rev : Infinity, epoch } };
}

/**
 * activeDownloads as components read it: each view run, its progress replaced
 * by a push strictly newer than the view's copy, plus its local log lines.
 */
export function mergeActive(view, overlay, runLogs) {
  const out = {};
  for (const [id, run] of Object.entries(view.runs || {})) {
    const o = overlay[id];
    const progress = o && isNewer(o.epoch, o.rev, view.epoch, (run.rev ?? -1) + 1) ? o.progress : run.progress;
    out[id] = { ...run, progress, logs: runLogs[id] || [] };
  }
  return out;
}

export function capped(arr) {
  return arr.length > LOG_CAP ? arr.slice(-LOG_CAP) : arr;
}

// ── The download log (aio_core/run_log.py) ──
// The core keeps every log line and sends each with (epoch, seq). A page that
// mounts or resyncs reads the kept lines (getDownloadLogTail) while new ones
// keep arriving, so the two are joined by that pair: each line once, in the
// core's order. Lines without seq (desktop's runs-host while the core is
// down) cannot be placed and go last, in arrival order.

/** a strictly before b, both ordered entries. */
export function logBefore(a, b) {
  return a.epoch !== b.epoch ? a.epoch < b.epoch : a.seq < b.seq;
}

/** An entry the core ordered (carries epoch + seq). */
export function isOrderedLog(e) {
  return !!e && typeof e.seq === "number" && typeof e.epoch === "number";
}

/** held (what the page shows, plus lines not yet flushed) ∪ tail, each line once, capped. */
export function joinLogTail(held, tail) {
  const byKey = new Map();
  const loose = [];
  for (const e of [...tail, ...held]) {
    if (isOrderedLog(e)) byKey.set(`${e.epoch}:${e.seq}`, e);
    else loose.push(e);
  }
  const ordered = [...byKey.values()].sort((a, b) => (logBefore(a, b) ? -1 : logBefore(b, a) ? 1 : 0));
  return capped(ordered.concat(loose));
}

/** The newest ordered entry of `entries` that is newer than `mark` (or mark). */
export function newestLog(mark, entries) {
  let m = mark;
  for (const e of entries) if (isOrderedLog(e) && (!m || logBefore(m, e))) m = e;
  return m;
}

/** Per-run log lists for the cards, from the one log (dividers and core lines about no run left out). */
export function runLogsOf(logs) {
  const out = {};
  for (const e of logs) {
    if (!e.downloadId || e.level === "divider") continue;
    (out[e.downloadId] ||= []).push(e);
  }
  return out;
}

/** Keep only keys present in `keep` (runs cleared from the view); same object when nothing goes. */
export function pruneTo(map, keep) {
  let changed = false;
  const next = {};
  for (const [k, v] of Object.entries(map)) {
    if (k in keep) next[k] = v;
    else changed = true;
  }
  return changed ? next : map;
}
