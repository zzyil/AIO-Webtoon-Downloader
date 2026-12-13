// ============================================================
// useSearch — the Search tab's view of the core's search session.
//
// Owns nothing durable: the app core holds the session (aio_core/search.py:
// the current search's status/query/opts/results/error, the log feed and the
// rolling per-site health) and this hook mirrors it, so a renderer reload or a
// core restart under a running app shows the same search, log and health map.
// Called by hooks/useDownloader.js, which re-exports every name unchanged
// (App.jsx passes them to SearchTab; Settings reads searchSiteHealth).
// Depends on window.electronAPI.startSearch / cancelSearch / getSearchState /
// clearSearchLogs / onSearchProgress (aio_core/contract.py; the core merges
// settings.collapseSplits / disabledSites under the tab's opts and applies the
// Resource Limits cap, which this hook used to do with main.js).
//
// ONLY THE CURRENT SEARCH WRITES STATE. The core decides which search is
// current (a newer start replaces a running one and kills its process): its
// "started" event moves the current id, and lines/done events of any other id
// are dropped, so a replaced search's late answer can never replace the
// current one's results (the StrictMode double-start bug of 2026-10-18).
//
// ORDERING: every event carries the session's seq. Events that arrive before
// the startup snapshot resolves are buffered and replayed after it, skipping
// any the snapshot already holds (seq ≤ snapshot.seq). A "snapshot" event (a
// restarted core restoring the session; a running search shows interrupted) is
// adopted whatever its seq.
//
// Relative imports only: tools/_test_search_hook.js bundles this file with
// esbuild outside Vite.
// ============================================================

import { useState, useEffect, useCallback, useRef } from "react";

const hasAPI = () => typeof window !== "undefined" && !!window.electronAPI;

const IDLE = { status: "idle", query: "", opts: {}, results: null, error: null };

// One core log line → the LogPanel's shape (the time it reached the core).
const toLogLine = (l) => ({
  searchId: l.searchId,
  line: l.line,
  level: l.level,
  timestamp: new Date(l.ts || Date.now()).toLocaleTimeString("en-GB"),
});

// The core numbers searches "srch_<n>", increasing for the whole app session
// (persisted across core restarts), so a larger n is a newer search.
const idNum = (id) => {
  const m = typeof id === "string" ? /^srch_(\d+)$/.exec(id) : null;
  return m ? Number(m[1]) : 0;
};

const viewOf = (s) =>
  s && s.searchId
    ? {
        status: s.status || "idle",
        query: s.query || "",
        opts: s.opts || {},
        results: s.results ?? null,
        error: s.error ?? null,
      }
    : IDLE;

/**
 * @param {object} p
 * @param {number} p.flushInterval  ms between log-feed flushes (Settings →
 *   "Log Update Interval"); a change restarts the timer.
 */
export function useSearch({ flushInterval }) {
  // status: 'idle' | 'running' | 'done' | 'error' | 'cancelled'
  // results: parsed JSON from `aio-dl.py --search --search-json`, or null.
  const [searchState, setSearchState] = useState(IDLE);
  // stderr lines of the current search (and, once it ends, of the most recent
  // one), kept apart from download logs so the Search tab only shows search
  // progress. The core keeps the same ring (its LOG_CAP).
  const [searchLogs, setSearchLogs] = useState([]);
  const pendingSearchLogsRef = useRef([]);
  // Keyed by handler name → { strikes, lastStatus, lastReason, lastFanoutS,
  // lastProbeS, displayName, host, lastSeen } (aio_core/search.py
  // fold_site_health). NOT a saved setting: writing it to settings every
  // search would fire SettingsTab's hydration effect mid-edit and clobber the
  // user's unsaved draft; it lives in the core's session (a new app session
  // starts clean). The SearchTab callout and Settings "Search Sources" read it.
  const [searchSiteHealth, setSearchSiteHealth] = useState({});

  const currentIdRef = useRef(null); // the core's current searchId
  const seqRef = useRef(0); // last applied session seq
  // runSearch promises by searchId, and answers that arrived before their
  // start call returned (the done event can beat the reply).
  const waitersRef = useRef(new Map());
  const answeredRef = useRef(new Map());

  const settle = useCallback((searchId, value) => {
    const w = waitersRef.current.get(searchId);
    if (w) {
      waitersRef.current.delete(searchId);
      w(value);
    } else {
      answeredRef.current.set(searchId, value);
      if (answeredRef.current.size > 8) answeredRef.current.delete(answeredRef.current.keys().next().value);
    }
  }, []);

  // Every promise of an OLDER search resolves null (it was replaced).
  const settleOthers = useCallback((currentId) => {
    for (const [id, w] of [...waitersRef.current]) {
      if (idNum(id) >= idNum(currentId)) continue;
      waitersRef.current.delete(id);
      w(null);
    }
  }, []);

  const adoptSnapshot = useCallback((snap) => {
    if (!snap || typeof snap !== "object") return;
    seqRef.current = snap.seq || 0;
    const s = snap.search || {};
    currentIdRef.current = s.searchId || null;
    setSearchState(viewOf(s));
    pendingSearchLogsRef.current = [];
    setSearchLogs((snap.logs || []).map(toLogLine));
    setSearchSiteHealth(snap.siteHealth || {});
    if (s.searchId && s.status !== "running") settle(s.searchId, s.status === "done" ? s.results ?? null : null);
    settleOthers(s.searchId || null);
  }, [settle, settleOthers]);

  const applyEvent = useCallback((ev) => {
    if (!ev || typeof ev !== "object") return;
    if (ev.kind === "snapshot") {
      adoptSnapshot(ev.snapshot);
      return;
    }
    if (typeof ev.seq === "number") {
      if (ev.seq <= seqRef.current) return; // the snapshot already holds it
      seqRef.current = ev.seq;
    }
    switch (ev.kind) {
      case "started":
        currentIdRef.current = ev.searchId;
        settleOthers(ev.searchId);
        setSearchState({ status: "running", query: ev.query || "", opts: ev.opts || {}, results: null, error: null });
        // Fresh feed per search: runs are discrete.
        pendingSearchLogsRef.current = [];
        setSearchLogs([]);
        break;
      case "lines":
        if (ev.searchId !== currentIdRef.current) return;
        for (const l of ev.lines || []) pendingSearchLogsRef.current.push(toLogLine(l));
        break;
      case "done":
        if (ev.searchId !== currentIdRef.current) return;
        setSearchState((prev) => ({ ...prev, status: ev.status, results: ev.results ?? null, error: ev.error ?? null }));
        if (ev.siteHealth) setSearchSiteHealth(ev.siteHealth);
        settle(ev.searchId, ev.status === "done" ? ev.results ?? null : null);
        break;
      case "logsCleared":
        pendingSearchLogsRef.current = [];
        setSearchLogs([]);
        break;
      default:
        break;
    }
  }, [adoptSnapshot, settle, settleOthers]);

  // ── Subscribe + hydrate (once, for the app's lifetime) ──
  useEffect(() => {
    if (!hasAPI() || !window.electronAPI.onSearchProgress) return undefined;
    let disposed = false;
    let hydrated = false;
    const pending = [];
    const unsub = window.electronAPI.onSearchProgress((ev) => {
      if (disposed) return;
      if (!hydrated) pending.push(ev);
      else applyEvent(ev);
    });
    const drain = () => {
      hydrated = true;
      if (disposed) return;
      for (const ev of pending.splice(0, pending.length)) applyEvent(ev);
    };
    // Each hydrate has a generation: only the newest one adopts its snapshot
    // and ends the buffering, so two overlapping resyncs cannot let events in
    // between the first reply and an older second snapshot.
    let hydrateGen = 0;
    const hydrate = () => {
      const gen = ++hydrateGen;
      hydrated = false;
      return Promise.resolve(window.electronAPI.getSearchState?.())
        .then((snap) => {
          if (!disposed && snap && gen === hydrateGen) adoptSnapshot(snap);
        })
        .catch((err) => console.error("Search state hydration failed:", err))
        .finally(() => {
          if (gen === hydrateGen) drain();
        });
    };
    hydrate();
    // Android only: events were dropped while the app was in the background
    // (aio_core/transport_inproc.py Outbox); the session snapshot holds them all.
    // Buffered like the mount: an event newer than the snapshot can arrive
    // before the snapshot's reply, and adopting the snapshot after it would
    // roll the session back (seqRef, status) to the older state.
    const unsubResync = window.electronAPI.onResync?.(() => {
      hydrate();
    });
    return () => {
      disposed = true;
      unsub?.();
      unsubResync?.();
    };
  }, [applyEvent, adoptSnapshot]);

  // Push buffered lines into state on the app's log cadence. Runs even when
  // idle for the same reason as useDownloader's download flush: a search's
  // last stderr lines can land after it settled.
  useEffect(() => {
    const timer = setInterval(() => {
      const newLines = pendingSearchLogsRef.current;
      if (newLines.length === 0) return;
      pendingSearchLogsRef.current = [];
      setSearchLogs((prev) => {
        const combined = prev.concat(newLines);
        return combined.length > 500 ? combined.slice(-500) : combined;
      });
    }, flushInterval);
    return () => clearInterval(timer);
  }, [flushInterval]);

  // ── Public: run a cross-site search ──
  // opts: { multiSource, seededOnly, searchLanguage, multiSourceQualityMin,
  //         searchTimeout, searchMinMatch, searchParallelism, disabledSites }
  // Resolves with the parsed JSON, or null on failure / cancel / when a newer
  // search replaced this one. The UI reads searchState for status and error.
  const runSearch = useCallback(async (query, opts = {}) => {
    if (!hasAPI() || !query?.trim()) return null;
    // Immediate feedback; the core's "started" event follows with the merged opts.
    setSearchState({ status: "running", query, opts, results: null, error: null });
    pendingSearchLogsRef.current = [];
    setSearchLogs([]);
    let searchId;
    try {
      ({ searchId } = await window.electronAPI.startSearch(query, opts));
    } catch (err) {
      setSearchState((prev) => ({ ...prev, status: "error", error: err?.message || String(err) }));
      return null;
    }
    if (answeredRef.current.has(searchId)) {
      const v = answeredRef.current.get(searchId);
      answeredRef.current.delete(searchId);
      return v;
    }
    // A newer search started before this call returned: this one was replaced.
    if (idNum(currentIdRef.current) > idNum(searchId)) return null;
    return new Promise((resolve) => waitersRef.current.set(searchId, resolve));
  }, []);

  // ── Public: cancel the in-flight search ──
  // The current search then ends "cancelled" through its done event.
  const cancelSearch = useCallback(async () => {
    if (!hasAPI()) return;
    await window.electronAPI.cancelSearch();
  }, []);

  // ── Public: clear the search log feed (here and in the core's session) ──
  const clearSearchLogs = useCallback(() => {
    setSearchLogs([]);
    pendingSearchLogsRef.current = [];
    if (hasAPI()) window.electronAPI.clearSearchLogs?.().catch?.(() => {});
  }, []);

  return {
    searchState,
    searchLogs,
    searchSiteHealth,
    runSearch,
    cancelSearch,
    clearSearchLogs,
  };
}
