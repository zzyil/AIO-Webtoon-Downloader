// ============================================================
// useDownloader Hook — the renderer's view of downloads, plus app-wide state
//
// Since P2 (plan sync-temp/plans/android-shared-ui.md §14) the download queue,
// each item's recipe → argv, progress, history and restore-after-restart live
// in the app core (aio_core/queue.py + aio_core/downloads.py). This hook only:
//   - shows the core's downloads view: getDownloadsView on mount, then every
//     "downloads-changed" event (newest seq wins) plus "download-progress"
//     pushes between views (newest rev wins; grep progressOverlay);
//   - forwards the user's intents (enqueueDownload, resumeQueued,
//     startQueuedNow, removeQueued, clearFinishedDownloads; Stop goes to the
//     host's cancel-download so it works while the core restarts);
//   - shows the download log: the core keeps every line (aio_core/run_log.py)
//     and sends each as "download-log" with (epoch, seq), a run's end divider
//     included; on mount and on resync the kept lines are read back
//     (getDownloadLogTail) and joined by that order (lib/downloadsView.js
//     joinLogTail), so a reload keeps the log;
//   - on a finished run: a resumable rescan, a library rescan;
//   - and, unrelated to downloads: settings, the library entries, the
//     update-check sweep (useUpdateCheck) and search (useSearch).
// The returned shape is what it was before P2, so components did not change.
//
// STATE SHAPES (what each component expects):
//   activeDownloads: { [downloadId]: { url, displayUrl, args, status, progress,
//                     startedAt, queuedAt?, tmpDir?, result?, logs } }
//     (status: running | completed | failed | cancelled | error)
//   logs: [ { downloadId, line, level, timestamp }, ... ]  (+ "divider" entries)
//   queue: [ { id, type:"download"|"resume", url, displayUrl, queuedAt, restored?,
//             recipe? + display-only args? | args? | tmpDir?/format?/... }, ... ]
//   currentDownloadId: the core's anchor (the run whose end starts the next item)
//   resumable: [ { hid, tmpDir, params, cachedChapters, kind, url, title, format, epubLayout }, ... ]
// `progress` fields: aio_core/progress.py initial_state.
// ============================================================

import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { formatDuration } from "@/lib/utils";
import { useUpdateCheck } from "@/hooks/useUpdateCheck";
import { useSearch } from "@/hooks/useSearch";
// The ordering/merge rules for the core's view (epoch + seq/rev): pure, tested
// on their own (tests/test_aio_core_renderer_view.py).
import {
  EMPTY_VIEW, nextView, nextOverlay, mergeActive, capped, pruneTo,
  joinLogTail, newestLog, runLogsOf, isOrderedLog, logBefore,
} from "@/lib/downloadsView";

// When running with just `npm run dev` (Vite only, no Electron),
// window.electronAPI won't exist; the hook then shows an empty app.
const hasAPI = () => typeof window !== "undefined" && !!window.electronAPI;

// A log entry as the core sends it ({downloadId, line, level, t, seq, epoch};
// a divider adds status, title, duration ms) → what LogPanel renders. `t` is
// when the core got the line, so a reloaded log keeps the original times.
function toLogEntry(raw) {
  const r = raw || {};
  const timestamp = new Date(typeof r.t === "number" ? r.t : Date.now()).toLocaleTimeString("en-GB");
  const base = { downloadId: r.downloadId ?? null, level: r.level, timestamp, seq: r.seq, epoch: r.epoch };
  if (r.level !== "divider") return { ...base, line: r.line };
  const duration = r.duration ? formatDuration(r.duration) : "";
  const status = r.status || "completed";
  const title = r.title || "Download";
  return { ...base, status, title, duration, line: `${title} · ${status}${duration ? ` · ${duration}` : ""}` };
}

export function useDownloader() {
  // ── State ──
  const [view, setView] = useState(EMPTY_VIEW);
  // { [downloadId]: {progress, rev, epoch} } — runs.progress pushes newer than the view.
  const [progressOverlay, setProgressOverlay] = useState({});
  const [logs, setLogs] = useState([]);
  // Lines received since the last flush (the timer below), and the newest
  // ordered entry this page holds: a line not newer than it is a repeat.
  const pendingLogsRef = useRef([]);
  const logMarkRef = useRef(null);
  const [resumable, setResumable] = useState([]);
  // False until get-settings answered. Until then `settings` is the placeholder
  // below, and a save built on it would overwrite the stored settings.
  const settingsLoadedRef = useRef(!hasAPI());
  const [settingsLoaded, setSettingsLoaded] = useState(settingsLoadedRef.current);
  const [settings, setSettings] = useState({
    // Placeholders for the pre-load window so components don't crash; the real
    // values arrive from get-settings (SettingsTab.DEFAULT_SETTINGS and the
    // core's resolve_for_renderer own the defaults). Empty path placeholders on
    // purpose: an absolute default path would be created on other machines.
    pythonCmd: "python",
    scriptPath: "",
    workingDir: "",
    defaults: {},
    verboseAlways: true,
    collapseSplits: false,
    prefetchImageWorkers: -1,
    disabledSites: [],
  });

  // ── Library state ──
  // Lifted from LibraryTab.jsx so the entries survive tab switches without
  // re-running the manga/ folder walk + cover-cache lookup on every mount.
  // null = not yet loaded; [] = loaded but empty (no series).
  const [libraryEntries, setLibraryEntries] = useState(null);
  const [libraryLoading, setLibraryLoading] = useState(false);

  // ── "Check All" update-sweep state ──
  // Owned here (not LibraryTab) because the sweep runs in the app core and outlives the
  // tab; see hooks/useUpdateCheck.js. It writes fresh site metadata back
  // through setLibraryEntries, hence the injection.
  const updateCheck = useUpdateCheck({ setLibraryEntries });

  const libraryRefreshInFlightRef = useRef(false);
  const libraryRefreshPendingRef = useRef(false);
  // pendingThumbsRef: covers (folderPath → thumbPath) that arrived since the
  // last scan started. The core queues a scan's covers after its reply, but
  // main may forward a cover event before the invoke reply reaches this page,
  // so each scan result re-applies them to entries that still lack a picture.
  const pendingThumbsRef = useRef(new Map());

  // One library scan at a time; extra requests coalesce into one follow-up
  // (a batch finishing several runs must not trigger a library scan each).
  const refreshLibraryFromDisk = useCallback(async ({ showLoading = true } = {}) => {
    if (!hasAPI()) return;
    if (libraryRefreshInFlightRef.current) {
      libraryRefreshPendingRef.current = true;
      return;
    }
    libraryRefreshInFlightRef.current = true;
    if (showLoading) setLibraryLoading(true);
    try {
      do {
        libraryRefreshPendingRef.current = false;
        pendingThumbsRef.current = new Map();
        const data = await window.electronAPI.scanLibrary();
        const early = pendingThumbsRef.current;
        const list = Array.isArray(data) ? data : [];
        setLibraryEntries(early.size
          ? list.map((e) => (!e.thumbPath && early.has(e.folderPath) ? { ...e, thumbPath: early.get(e.folderPath) } : e))
          : list);
      } while (libraryRefreshPendingRef.current);
    } catch (err) {
      console.error("Failed to scan library:", err);
      // Keep prior entries; the next refresh or finished download retries.
    } finally {
      libraryRefreshInFlightRef.current = false;
      if (showLoading) setLibraryLoading(false);
    }
  }, []);

  const refreshResumable = useCallback(async () => {
    if (!hasAPI()) return;
    try {
      const r = await window.electronAPI.scanResumable();
      if (Array.isArray(r)) setResumable(r);
    } catch (err) {
      console.error("Failed to scan resumable downloads:", err);
    }
  }, []);

  // A view replaces the previous one only when newer: the mount call's reply
  // and the change events race, and a stale reply must not roll the queue back.
  const applyView = useCallback((v) => {
    if (!v || typeof v !== "object") return;
    setView((prev) => nextView(prev, v));
  }, []);

  // ── Mount: settings, resumable folders, the downloads view ──
  // The core restored the saved queue before this window opened (main.js
  // awaits the first core.runs.adopt), so there is nothing to replay here.
  useEffect(() => {
    if (!hasAPI()) return;
    const readSettings = () =>
      window.electronAPI
        .getSettings()
        .then((s) => {
          if (!s || settingsLoadedRef.current) return;
          settingsLoadedRef.current = true;
          setSettings(s);
          setSettingsLoaded(true);
        })
        .catch((err) => console.error("Failed to load settings:", err));
    readSettings();
    // A page that loaded while the core was down reads them once it is back.
    const unsubCoreState = window.electronAPI.onCoreState?.((m) => {
      if (m?.state === "ready" && !settingsLoadedRef.current) readSettings();
    });
    refreshResumable();
    const readView = () =>
      window.electronAPI
        .getDownloadsView()
        .then(applyView)
        .catch((err) => console.error("Failed to read the downloads:", err));
    // The lines the core kept, joined with whatever arrived meanwhile (pending
    // lines are folded in first, so the join sees every line this page has).
    const readLogTail = async () => {
      if (!window.electronAPI.getDownloadLogTail) return;
      try {
        const tail = await window.electronAPI.getDownloadLogTail();
        const entries = (Array.isArray(tail?.lines) ? tail.lines : []).map(toLogEntry);
        const pending = pendingLogsRef.current;
        pendingLogsRef.current = [];
        logMarkRef.current = newestLog(logMarkRef.current, entries);
        setLogs((prev) => joinLogTail(prev.concat(pending), entries));
      } catch (err) {
        console.error("Failed to read the download log:", err);
      }
    };
    readView();
    readLogTail();
    // Android only: the host dropped events while the app was in the background
    // (aio_core/transport_inproc.py Outbox). The view, the resumable list and
    // the kept log lines are snapshots, so reading them again is the whole repair.
    const unsubResync = window.electronAPI.onResync?.(() => {
      readView();
      refreshResumable();
      readLogTail();
    });
    return () => {
      unsubResync?.();
      unsubCoreState?.();
    };
  }, [applyView, refreshResumable]);

  // A run the pause stopped sends no completion event (it waits at the head of
  // the queue, aio_core/queue.py _requeue_paused), so its folder is re-read here.
  const pausedJobs = (view.queue || []).filter((q) => q.paused).map((q) => q.id).join();
  useEffect(() => {
    if (pausedJobs) refreshResumable();
  }, [pausedJobs, refreshResumable]);

  // ── Configurable: how often buffered log lines reach the UI ──
  // Settings → "Log Update Interval" (default 100 ms).
  const flushInterval = settings?.logUpdateInterval ?? 100;

  // Cross-site search state + actions (hooks/useSearch.js), re-exported below.
  const search = useSearch({ flushInterval });

  // ── Live events ──
  useEffect(() => {
    if (!hasAPI()) return;

    const unsubChanged = window.electronAPI.onDownloadsChanged?.((msg) => applyView(msg?.view));

    // Log lines: buffered, flushed by the timer below. A line the page already
    // holds (a tail read raced it) is dropped by its (epoch, seq).
    const unsubLog = window.electronAPI.onDownloadLog((raw) => {
      const entry = toLogEntry(raw);
      if (isOrderedLog(entry)) {
        if (logMarkRef.current && !logBefore(logMarkRef.current, entry)) return;
        logMarkRef.current = entry;
      }
      pendingLogsRef.current.push(entry);
    });

    // Progress between views. Kept only while newer than what we hold.
    const unsubProgress = window.electronAPI.onDownloadProgress((msg) => {
      if (msg && msg.downloadId) setProgressOverlay((prev) => nextOverlay(prev, msg));
    });

    // A run ended. Queue advance and history are the core's, and so is the log
    // divider that closes the run's lines (it arrives as a download-log line,
    // aio_core/run_log.py end); the renderer refreshes what the run changed on disk.
    const unsubComplete = window.electronAPI.onDownloadComplete(() => {
      refreshResumable();
      refreshLibraryFromDisk({ showLoading: false });
    });

    // Library thumbnail-ready stream (lifted from LibraryTab so a completion
    // while the tab is unmounted still lands).
    const unsubThumb = window.electronAPI.onThumbnailReady?.(({ folderPath, thumbPath }) => {
      pendingThumbsRef.current.set(folderPath, thumbPath);
      setLibraryEntries((prev) => {
        if (!Array.isArray(prev)) return prev;
        return prev.map((e) => (e.folderPath === folderPath ? { ...e, thumbPath } : e));
      });
    });

    return () => {
      if (unsubChanged) unsubChanged();
      unsubLog();
      unsubProgress();
      unsubComplete();
      if (unsubThumb) unsubThumb();
    };
  }, [applyView, refreshLibraryFromDisk, refreshResumable]);

  // ── Flush timer: buffered log lines → React state ──
  // Never paused when idle: a run's last stderr lines can land after it ended.
  useEffect(() => {
    const timer = setInterval(() => {
      const newLogs = pendingLogsRef.current;
      if (newLogs.length === 0) return;
      pendingLogsRef.current = [];
      setLogs((prev) => capped(prev.concat(newLogs)));
    }, flushInterval);
    return () => clearInterval(timer);
  }, [flushInterval]);

  // ── activeDownloads: the core's runs + newer progress + each run's log lines ──
  const runLogs = useMemo(() => runLogsOf(logs), [logs]);
  const activeDownloads = useMemo(
    () => mergeActive(view, progressOverlay, runLogs),
    [view, progressOverlay, runLogs],
  );

  // Drop overlay entries of runs no longer in the view (clear finished), so
  // they do not grow for the app's lifetime. (Log lines are capped by LOG_CAP.)
  useEffect(() => {
    const ids = view.runs || {};
    setProgressOverlay((prev) => pruneTo(prev, ids));
  }, [view]);

  // ── Intents ──

  // url: a string, or string[] (multi-URL batch with --jobs). The second
  // argument is { recipe } (lib/queueRecipe.js; every UI path) — the core
  // builds the args when the item STARTS, from the settings saved then — or
  // plain args, frozen now under the global settings. Rejects when the core
  // refuses (an unreadable recipe); Sync's FindSourcesSheet reports that.
  const queueDownload = useCallback(async (url, argsOrRecipe) => {
    if (!hasAPI()) return;
    const recipe =
      argsOrRecipe && typeof argsOrRecipe.recipe === "object" && argsOrRecipe.recipe
        ? argsOrRecipe.recipe
        : null;
    await window.electronAPI.enqueueDownload(url, recipe, recipe ? undefined : argsOrRecipe || {});
  }, []);

  // Stop: through the host (works while the core restarts). The card turns
  // "cancelled" when the core's view says so.
  const cancelDownload = useCallback(async (downloadId) => {
    if (!hasAPI()) return;
    await window.electronAPI.cancelDownload(downloadId);
  }, []);

  // item: { url, tmpDir, format?, epubLayout?, title?, cachedChapters?, params? }.
  // Returns { status }: started | queued | duplicate | noop (App.jsx jumps to
  // the Queue tab on started/queued).
  const resumeDownload = useCallback(async (item) => {
    if (!hasAPI() || !item?.url) return { status: "noop" };
    return window.electronAPI.resumeQueued(item);
  }, []);

  // Refused by the core while a run uses the folder, or for anything that is
  // not a tmp_/tmpvol_ folder in the working folder.
  const deleteTemp = useCallback(async (tmpDir) => {
    if (!hasAPI()) return;
    const r = await window.electronAPI.deleteTemp(tmpDir);
    if (r && r.ok === false) console.error("Could not delete the resumable folder:", r.error);
    await refreshResumable();
    return r;
  }, [refreshResumable]);

  // "Start alongside" (QueueTab ⚡): runs next to the anchor, or as the anchor
  // when nothing runs.
  const startQueuedNow = useCallback(async (id) => {
    if (!hasAPI()) return;
    await window.electronAPI.startQueuedNow(id);
  }, []);

  // A run that could not start (its result says canRetry): back into the queue.
  const retryDownload = useCallback(async (id) => {
    if (!hasAPI()) return;
    await window.electronAPI.retryDownload(id);
  }, []);

  // Pause queue (aio_core/queue.py set_paused): stops the running downloads,
  // which go back to the head of the queue, and starts nothing until resumed.
  const setQueuePaused = useCallback(async (paused) => {
    if (!hasAPI()) return;
    await window.electronAPI.setQueuePaused(!!paused);
  }, []);

  const removeFromQueue = useCallback(async (id) => {
    if (!hasAPI()) return;
    await window.electronAPI.removeQueued(id);
  }, []);

  const clearCompleted = useCallback(async () => {
    if (!hasAPI()) return;
    await window.electronAPI.clearFinishedDownloads();
  }, []);

  // Clears the core's kept lines too, or the next reload would bring them back.
  const clearLogs = useCallback(() => {
    pendingLogsRef.current = [];
    setLogs([]);
    window.electronAPI?.clearDownloadLog?.().catch((err) => console.error("Failed to clear the download log:", err));
  }, []);

  // Rejects, leaving `settings` as it was, when the change was not stored.
  const saveSettings = useCallback(async (newSettings) => {
    if (!settingsLoadedRef.current) throw new Error("the saved settings are not loaded yet");
    if (hasAPI()) {
      const r = await window.electronAPI.saveSettings(newSettings);
      if (r && r.ok === false) throw new Error(r.error || "the settings could not be saved");
    }
    setSettings((prev) => ({ ...prev, ...newSettings }));
  }, []);

  // For switches that save as they change and have no error place of their own.
  const saveSettingsNow = useCallback(
    (patch) => saveSettings(patch).catch((err) => console.error("Failed to save settings:", err)),
    [saveSettings],
  );

  // Always re-walks the library (core.library.scan). LibraryTab calls it on first
  // mount (libraryEntries null) and from its refresh button.
  const loadLibrary = useCallback(async () => {
    await refreshLibraryFromDisk({ showLoading: true });
  }, [refreshLibraryFromDisk]);

  return {
    // State
    activeDownloads,
    logs,
    resumable,
    settings,
    settingsLoaded,
    queue: view.queue || [],
    currentDownloadId: view.anchorId ?? null,
    queuePaused: !!view.paused,
    queuePausedReason: view.pausedReason ?? null,
    searchState: search.searchState,
    searchLogs: search.searchLogs,
    searchSiteHealth: search.searchSiteHealth,
    libraryEntries,
    libraryLoading,
    // { rows, scanState, scanStats, newChapterCounts, foundCount,
    //   start, cancel, resolveRows, setRowIgnored } — see hooks/useUpdateCheck.js
    updateCheck,

    // Actions
    queueDownload,
    cancelDownload,
    resumeDownload,
    deleteTemp,
    removeFromQueue,
    startQueuedNow,
    retryDownload,
    setQueuePaused,
    clearCompleted,
    clearLogs,
    saveSettings,
    saveSettingsNow,
    refreshResumable,
    runSearch: search.runSearch,
    cancelSearch: search.cancelSearch,
    clearSearchLogs: search.clearSearchLogs,
    loadLibrary,
  };
}
