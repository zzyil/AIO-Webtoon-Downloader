// ============================================================
// useUpdateCheck — "Check All" sweep state, held ABOVE the tab switch
//
// WHY THIS FILE EXISTS: App.jsx renders tab bodies conditionally
// ({activeTab === "library" && <LibraryTab/>}), so LibraryTab UNMOUNTS the
// moment the user clicks Queue. All of this state used to be useState inside
// LibraryTab, so a tab switch wiped the rows, the progress counter and the
// grid's "+N new" badges, and dropped the onUpdateCheckProgress subscription
// so everything the still-running sweep emitted while away went nowhere.
// Coming back showed a pristine "Check All" button, and pressing it restarted
// a scan that was already 20 series deep. Living in useDownloader (mounted
// once, for the app's lifetime) is what fixes that — same reason
// libraryEntries and the thumbnail stream were lifted there.
//
// STATE OWNERSHIP: the app core is the record (aio_core/updates.py
// SweepRecord), this hook is the live mirror. Rows arrive fully derived on
// `event.row` — there is no second copy of the "is this found / uptodate /
// error" reducer here, nor of the row patches a cross-out or a queue/dismiss
// makes (the core applies those and sends the row as an "updated" event), which
// is what lets a getUpdateCheckState snapshot and a live event agree.
//
// STARTUP ORDERING: the snapshot IPC and the event stream race, so events
// that arrive before the snapshot resolves are BUFFERED and drained after it
// (grep `hydrated` in the subscribe effect). Snapshot-then-events is the only
// ordering where both sources compose without any merge rules — which is why
// adoptSnapshot can be a plain overwrite.
//
// QUEUE / DISMISS vs CROSS-OUT: resolveRows (queue / dismiss) is recorded in
// the core's sweep record only — it survives a reload and a core restart but
// not the next sweep, because "I've seen this" is not the same claim as "never
// offer me this". setRowIgnored writes .aio_series.json, so a crossed-out
// chapter stays crossed out in every future sweep.
//
// A CORE RESTART: the core restores its record and sends it as a "snapshot"
// event (a sweep that was running shows as interrupted), adopted like the
// startup snapshot.
//
// Cross-file:
//   - aio_core/updates.py — the sweep, its record, the row patches
//   - aio_core/contract.py — checkAllUpdates / getUpdateCheckState /
//                         cancelCheckAllUpdates / resolveUpdateRows, and the
//                         event kinds on onUpdateCheckProgress
//   - hooks/useDownloader.js — instantiates this and re-exports it as
//                         `updateCheck`
//   - components/LibraryTab.jsx — consumes it; owns only the panel's
//                         open/closed flag
//   - components/UpdatesCenter.jsx — renders the rows
// ============================================================

import { useState, useEffect, useCallback, useMemo, useRef } from "react";
import { novelNew } from "../lib/novel";

const hasAPI = () => typeof window !== "undefined" && !!window.electronAPI;

// Frozen because it is handed straight to setScanStats as a value (not a
// copy) on every reset — a mutation would corrupt the reset itself.
const IDLE_STATS = Object.freeze({ completed: 0, total: 0, durationMs: 0, aborted: false, error: null });

// What a row's "+N new" badge counts: new chapters plus new volumes (a
// series that tracks volumes reports them as row.newVolumes; aio_core/library/
// update_check.py result_row). One definition so the sweep, the snapshot and a
// cross-out can't disagree.
export function rowNewCount(row) {
  return row && row.state === "found"
    ? (row.newChapters?.length || 0) + (row.newVolumes?.length || 0) + novelNew(row.novel)
    : 0;
}

export function useUpdateCheck({ setLibraryEntries }) {
  // Map<folderPath, row>. Rows are stored verbatim as the core built them; see
  // aio_core/contract.py onUpdateCheckProgress for the shape. Immutable-on-write (a
  // fresh Map per event) because UpdatesCenter memoizes its grouping on the
  // Map identity — the previous ref+version-counter dance copied the whole
  // Map on every bump anyway, so this costs the same and reads honestly.
  const [rows, setRows] = useState(() => new Map());
  const [scanState, setScanState] = useState("idle"); // "idle" | "running" | "done"
  const [scanStats, setScanStats] = useState(IDLE_STATS);
  // folderPath → new-chapter count. Drives the orange "+N new" badge on the
  // grid cards, so it has to survive the tab switch alongside the rows.
  const [newChapterCounts, setNewChapterCounts] = useState({});

  // runId of the sweep we're mirroring. 0 = none seen yet. A different id on
  // an incoming event means the core started a new sweep, so the previous run's
  // rows are dropped wholesale.
  const runIdRef = useRef(0);
  const scanStateRef = useRef(scanState);
  scanStateRef.current = scanState;
  // Keeps applyEvent's identity stable while still reaching the current
  // library setter (the splice below writes fresh site metadata into it).
  const setLibraryEntriesRef = useRef(setLibraryEntries);
  setLibraryEntriesRef.current = setLibraryEntries;

  // ── Snapshot adoption ──
  // Plain overwrite, never a merge: the buffering below guarantees no live
  // event has been applied yet when this runs, so there is nothing newer to
  // preserve.
  const adoptSnapshot = useCallback((snap) => {
    if (!snap || typeof snap !== "object") return;
    runIdRef.current = snap.runId || 0;
    const map = new Map();
    const counts = {};
    for (const row of snap.rows || []) {
      if (!row || !row.folderPath) continue;
      map.set(row.folderPath, row);
      const n = rowNewCount(row);
      if (n > 0) counts[row.folderPath] = n;
    }
    setRows(map);
    setNewChapterCounts(counts);
    setScanState(snap.state === "running" ? "running" : "done");
    setScanStats({
      completed: snap.completed || 0,
      total: snap.total || 0,
      durationMs: snap.durationMs || 0,
      aborted: !!snap.aborted,
      error: snap.error || null,
    });
  }, []);

  // The badge for one row: set when it offers something new, dropped when not.
  // The DELETE branch matters as much as the set: badges survive tab switches,
  // so a series that was "+3 new" and is up to date now has to lose its badge.
  const applyBadge = useCallback((row) => {
    setNewChapterCounts((prev) => {
      const n = rowNewCount(row);
      if (n > 0) {
        return prev[row.folderPath] === n ? prev : { ...prev, [row.folderPath]: n };
      }
      if (!(row.folderPath in prev)) return prev;
      const next = { ...prev };
      delete next[row.folderPath];
      return next;
    });
  }, []);

  const applyEvent = useCallback((event) => {
    if (!event || typeof event !== "object") return;

    // A restored record (the core restarted): the same plain overwrite as the
    // startup snapshot.
    if (event.kind === "snapshot") {
      if (event.snapshot) adoptSnapshot(event.snapshot);
      return;
    }
    // A row the core patched (cross-out, queue/dismiss). Only for the run on
    // screen: it must never start a new run the way an unknown runId does below.
    if (event.kind === "updated") {
      const row = event.row;
      if (event.runId !== runIdRef.current || !row || !row.folderPath) return;
      setRows((prev) => new Map(prev).set(row.folderPath, row));
      applyBadge(row);
      return;
    }

    // A runId we haven't seen = a sweep started (by us, or by a Rescan that
    // preempted the previous one). Drop the old run's rows so a 30-series
    // scan doesn't render on top of the 12 rows of the one it replaced.
    // Badges deliberately survive: a series stays "+N new" until this run
    // proves otherwise on its own "completed" event.
    if (typeof event.runId === "number" && event.runId !== runIdRef.current) {
      runIdRef.current = event.runId;
      setRows(new Map());
      setScanState("running");
      setScanStats({ ...IDLE_STATS, total: event.total || 0 });
    }

    if (event.kind === "done") {
      setScanState("done");
      setScanStats({
        completed: event.completed || 0,
        total: event.total || 0,
        durationMs: event.durationMs || 0,
        aborted: !!event.aborted,
        error: event.error || null, // the library could not be read: nothing was checked
      });
      return;
    }

    const row = event.row;
    if (!row || !row.folderPath) return;
    setRows((prev) => new Map(prev).set(row.folderPath, row));

    if (typeof event.completed === "number") {
      setScanStats((s) => ({
        ...s,
        completed: event.completed,
        total: typeof event.total === "number" ? event.total : s.total,
      }));
    }

    if (event.kind !== "completed") return;

    applyBadge(row);

    // Splice fresh site metadata (status / authors / cover / genres) into
    // the library entries so the grid card + detail view reflect the live
    // check without a manual Refresh. Only overwrite fields the check
    // actually populated — never drop chapters_downloaded etc.
    const updatedMeta = event.updatedMeta;
    if (updatedMeta && setLibraryEntriesRef.current) {
      setLibraryEntriesRef.current((entries) => {
        if (!Array.isArray(entries)) return entries;
        return entries.map((e) => {
          if (e.folderPath !== row.folderPath) return e;
          const merged = { ...e.seriesMeta };
          for (const [k, v] of Object.entries(updatedMeta)) {
            if (v !== undefined && v !== null) merged[k] = v;
          }
          return { ...e, seriesMeta: merged };
        });
      });
    }
  }, [adoptSnapshot, applyBadge]);

  // ── Subscribe + hydrate (once, for the app's lifetime) ──
  useEffect(() => {
    if (!hasAPI() || !window.electronAPI.onUpdateCheckProgress) return undefined;

    let disposed = false;
    let hydrated = false;
    const pending = [];

    const unsub = window.electronAPI.onUpdateCheckProgress((event) => {
      if (disposed) return;
      if (!hydrated) {
        pending.push(event);
        return;
      }
      applyEvent(event);
    });

    const drain = () => {
      hydrated = true;
      if (disposed) return;
      const queued = pending.splice(0, pending.length);
      for (const event of queued) applyEvent(event);
    };

    // Adopt a sweep this renderer never saw start. Null result = no sweep
    // has run in this app session. Each hydrate has a generation: only the
    // newest adopts its snapshot and ends the buffering (two overlapping
    // resyncs must not let events in before an older snapshot lands).
    let hydrateGen = 0;
    const hydrate = () => {
      const gen = ++hydrateGen;
      hydrated = false;
      Promise.resolve(window.electronAPI.getUpdateCheckState?.())
        .then((snap) => {
          if (!disposed && snap && gen === hydrateGen) adoptSnapshot(snap);
        })
        .catch((err) => console.error("Update-check state hydration failed:", err))
        .finally(() => {
          if (gen === hydrateGen) drain();
        });
    };
    hydrate();

    // Android only: sweep events were dropped while the app was in the
    // background (aio_core/transport_inproc.py Outbox); the record holds every row.
    // Buffered like the mount (snapshot, then the events that came meanwhile):
    // an event applied before an older snapshot's reply would be rolled back.
    const unsubResync = window.electronAPI.onResync?.(() => {
      hydrate();
    });

    return () => {
      disposed = true;
      if (unsub) unsub();
      unsubResync?.();
    };
  }, [applyEvent, adoptSnapshot]);

  // ── Start a sweep ──
  // `force` is the explicit-rescan gesture (the panel's Rescan button). Any
  // other caller gets a no-op while a sweep is live — restarting a scan the
  // user can watch running is never what they meant by clicking a button
  // that says "Check All".
  const start = useCallback(async ({ force = false } = {}) => {
    if (!hasAPI() || !window.electronAPI.checkAllUpdates) return null;
    if (!force && scanStateRef.current === "running") {
      return { status: "already-running" };
    }
    // Optimistic reset so the panel switches to "preparing scan…" on the
    // click rather than after the library scan the core does first.
    runIdRef.current = 0;
    setRows(new Map());
    setScanState("running");
    setScanStats(IDLE_STATS);
    try {
      // Answers at once ({status:"started", runId}); rows follow as events.
      const result = await window.electronAPI.checkAllUpdates({ force });
      // The core refused because a sweep is already live (our local guard can
      // miss it: another window, or a run started before this renderer).
      // Its snapshot is the truth — adopt it instead of showing an empty
      // "preparing scan…" forever.
      if (result?.status === "already-running" && result.snapshot) {
        adoptSnapshot(result.snapshot);
      }
      return result;
    } catch (err) {
      console.error("Check all updates failed:", err);
      setScanState("done");
      return null;
    }
  }, [adoptSnapshot]);

  const cancel = useCallback(async () => {
    if (!hasAPI() || !window.electronAPI.cancelCheckAllUpdates) return;
    try {
      await window.electronAPI.cancelCheckAllUpdates();
    } catch (err) {
      console.error("Cancel check-all failed:", err);
    }
  }, []);

  // ── Mark rows the user has actioned (queued or dismissed) ──
  // The row drops to "uptodate" rather than vanishing, so the Updates Found
  // section shrinks while the series still shows the action took effect. The
  // core records it (so a reload keeps it) and sends the rows back as
  // "updated" events; nothing is patched here.
  const resolveRows = useCallback((folderPaths) => {
    const paths = Array.isArray(folderPaths) ? folderPaths : [folderPaths];
    if (paths.length === 0) return;
    // Badges are this hook's own state and cover series the record may not hold
    // (a single check's result sets one too): cleared here, at once, for every path.
    setNewChapterCounts((prev) => {
      let changed = false;
      const next = { ...prev };
      for (const p of paths) {
        if (p in next) {
          delete next[p];
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    if (!hasAPI() || !window.electronAPI.resolveUpdateRows) return;
    window.electronAPI.resolveUpdateRows(paths).catch((err) => {
      console.error("Resolve update rows failed:", err);
    });
  }, []);

  // ── Cross out / restore individual chapters ──
  // Persists to .aio_series.json:chapters_ignored through the core (which does
  // the read-modify-write as a delta, so two fast clicks can't clobber each
  // other); the core then moves the chapters on the sweep's row and sends it
  // as an "updated" event — never optimistic, so a row never shows a chapter
  // struck through that the file deciding the NEXT check does not hold.
  //
  // `kind` "volume" crosses out VOLUMES: it writes volumes.ignored and the row's
  // newVolumes / ignoredVolumes move instead. The chapter lists are never
  // touched by a volume call, and vice versa. `kind` "novel": the items are chapter
  // uids, kept in the novel's own index; its library entry holds nothing to mirror.
  const setRowIgnored = useCallback(async (folderPath, chapters, ignored, kind = "chapter") => {
    if (!hasAPI() || !window.electronAPI.setChaptersIgnored) return { ok: false };
    const list = (Array.isArray(chapters) ? chapters : [chapters]).map(String);
    if (list.length === 0) return { ok: true };
    const isVolume = kind === "volume";

    let res;
    try {
      res = await window.electronAPI.setChaptersIgnored(folderPath, list, !!ignored, kind);
    } catch (err) {
      console.error("Cross out chapters failed:", err);
      return { ok: false, error: err?.message };
    }
    if (!res?.ok) return res || { ok: false };

    // Mirror onto the library entry so the detail view's own update-check
    // agrees with the panel without a library rescan. The core returned the
    // full new list, so this is an assignment, not another merge — but only
    // when it actually sent one: treating a missing field as "the list is now
    // empty" would wipe the entry's cross-outs.
    if (isVolume && setLibraryEntriesRef.current && Array.isArray(res.ignoredItems)) {
      setLibraryEntriesRef.current((entries) => {
        if (!Array.isArray(entries)) return entries;
        return entries.map((e) => {
          if (e.folderPath !== folderPath) return e;
          // Same rule as the core's write (ledger_view.py apply_ignored): an
          // empty list never creates the block, which would mean "tracks
          // volumes".
          if (!e.seriesMeta?.volumes && res.ignoredItems.length === 0) return e;
          const meta = { ...e.seriesMeta };
          const block = { ...(meta.volumes || { schema: 1, downloaded: [] }) };
          if (res.ignoredItems.length > 0) block.ignored = res.ignoredItems;
          else delete block.ignored;
          meta.volumes = block;
          return { ...e, seriesMeta: meta };
        });
      });
    } else if (!isVolume && setLibraryEntriesRef.current && Array.isArray(res.chaptersIgnored)) {
      setLibraryEntriesRef.current((entries) => {
        if (!Array.isArray(entries)) return entries;
        return entries.map((e) => {
          if (e.folderPath !== folderPath) return e;
          const meta = { ...e.seriesMeta };
          if (res.chaptersIgnored.length > 0) meta.chapters_ignored = res.chaptersIgnored;
          else delete meta.chapters_ignored;
          return { ...e, seriesMeta: meta };
        });
      });
    }

    return res;
  }, []);

  const foundCount = useMemo(() => {
    let n = 0;
    for (const row of rows.values()) if (row.state === "found") n += 1;
    return n;
  }, [rows]);

  return useMemo(
    () => ({
      rows,
      scanState,
      scanStats,
      newChapterCounts,
      foundCount,
      start,
      cancel,
      resolveRows,
      setRowIgnored,
    }),
    [
      rows, scanState, scanStats, newChapterCounts, foundCount,
      start, cancel, resolveRows, setRowIgnored,
    ]
  );
}

export default useUpdateCheck;
