"""Chapter update checks: the single-series check, the "Check All" sweep, and
the sweep record the Updates panel shows (was main.js's check-for-updates /
check-all-updates handlers and electron/update-check-record.js before P3 S4;
that file was deleted in P3 and lives at git 1d8e8b5, the tests' oracle).

What runs where:
- the CHECK (aio_core/library/update_check.py) reads the ledgers, decides the
  `--list-chapters` runs and diffs their output; this module drives it;
- every listing is one engine op (aio_core/engine.py), lane "interactive"
  for a single check and "sweep" for the sweep, so browser-profile sites
  serialize across both (and with comix sign-in) and the sweep's site-aware
  picking is the scheduler's (the old worker pool's claimNext, ported there);
- the RECORD (SweepRecord) is the authority for the panel, here because the
  sweep outlives the Library tab and, since S4, the renderer itself: a reload
  re-reads it (core.updates.state), queue/dismiss and cross-outs patch it
  (closing useUpdateCheck.js's old KNOWN LIMIT), and it is persisted so a core
  restart under a running app shows the sweep as interrupted instead of
  forgetting it (a new app session drops it, plan §15.6).

Invariants (from update-check-record.js, kept):
  1. ONE reducer: rows are derived here (update_check.result_row and the row
     patches) and shipped whole on `updates.progress`; the renderer stores them.
  2. ONE live run: every emission carries its runId and is dropped once the
     run is superseded (a forced rescan preempts the old run's ops; their late
     results must not land in the new run's rows).
  3. A plain start while a sweep runs is refused and answered with the snapshot;
     only opts.force preempts.

Threading: one "updates" thread owns the record and runs every prepare and
diff (ledger reads, small directory listings). Engine callbacks and the
cross-out hook only post to it, which is also what makes a cross-out that
races a completing check come out right: both are applied in one order, and
the row patch is idempotent (update_check.patch_row_ignored).
The sweep's library scan runs on its own thread (it takes seconds).

Events: `updates.progress` → renderer channel update-check-progress, kinds
queued / running / completed / done (as before), plus `updated` (a row patched
by a cross-out or queue/dismiss) and `snapshot` (a restored record after a core
restart); `updates.sweep {running}` is host-only (main: Device Sync's
isCheckAllRunning, grep coreSweepRunning).

Read by: aio_core/service.py. Depends on: engine.py, library/update_check.py,
library/service.py (scan, host collator), store/jsonfile.py.
"""

from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

from . import jsval
from .engine import Engine, Op
from .library import update_check as U
from .ops import LongOps
from .store import jsonfile

STATE_FILE = "update_check_state.json"
PERSIST_DEBOUNCE_S = 0.3
SWEEP_OWNER = "sweep"
CHECK_OWNER = "check"


def _now_ms() -> int:
    return int(time.time() * 1000)


# ── the record (was electron/update-check-record.js) ──

class SweepRecord:
    """The current / most recent sweep: runId, state, counters, rows by folder.
    Touched only on the updates thread."""

    def __init__(self, notify: Callable[[str, Any], None], persist: Callable[[bool], None],
                 now_ms: Callable[[], int] = _now_ms):
        self._notify = notify
        self._persist = persist  # persist(now: bool)
        self._now = now_ms
        self.run: Optional[dict] = None
        self.seq = 0  # last runId handed out; persisted so ids never repeat in an app session

    def is_running(self) -> bool:
        return self.run is not None and self.run["state"] == "running"

    def run_id(self) -> int:
        return self.run["runId"] if self.run else 0

    def snapshot(self) -> Optional[dict]:
        r = self.run
        if r is None:
            return None
        snap = {k: r[k] for k in ("runId", "state", "completed", "total", "durationMs", "aborted", "startedAt")}
        for k in ("interrupted", "error"):
            if r.get(k):
                snap[k] = r[k]
        snap["rows"] = list(r["rows"].values())
        return snap

    def begin(self, total: int) -> tuple[int, int]:
        self.seq += 1
        self.run = {"runId": self.seq, "state": "running", "startedAt": self._now(), "durationMs": 0,
                    "aborted": False, "completed": 0, "total": int(total or 0), "rows": {}}
        # At once, not debounced: a core that dies right after must not hand
        # out this runId again (the renderer would merge two runs' rows).
        self._persist(True)
        return self.seq, self.run["startedAt"]

    def emit(self, run_id: int, event: dict) -> bool:
        """Fold one event into the record and send it tagged with its runId;
        False (and nothing sent) when it belongs to a superseded run."""
        r = self.run
        if r is None or r["runId"] != run_id or not event:
            return False
        row = event.get("row")
        if isinstance(row, dict) and row.get("folderPath"):
            r["rows"][row["folderPath"]] = row
        if isinstance(event.get("completed"), int):
            r["completed"] = event["completed"]
        if isinstance(event.get("total"), int):
            r["total"] = event["total"]
        if event.get("kind") == "done":
            r["state"] = "done"
            r["durationMs"] = event.get("durationMs") or 0
            r["aborted"] = bool(event.get("aborted"))
            if event.get("error"):
                r["error"] = event["error"]
        self._notify("updates.progress", {**event, "runId": run_id})
        self._persist(event.get("kind") == "done")
        return True

    def row_for(self, run_id: int, folder: str) -> Optional[dict]:
        r = self.run
        if r is None or r["runId"] != run_id:
            return None
        return r["rows"].get(folder)

    def patch(self, folders: list, fn: Callable[[dict], Optional[dict]]) -> int:
        """Apply fn to the current run's rows for these folders (fn returns the
        new row or None to leave it) and emit each change as kind "updated"."""
        r = self.run
        if r is None:
            return 0
        n = 0
        for folder in folders:
            row = r["rows"].get(folder)
            new = fn(row) if row is not None else None
            if new is not None:
                self.emit(r["runId"], {"kind": "updated", "row": new})
                n += 1
        return n

    # ── persistence ──
    def to_json(self) -> dict:
        r = self.run
        run = None if r is None else {**{k: v for k, v in r.items() if k != "rows"}, "rows": list(r["rows"].values())}
        return {"v": 1, "seq": self.seq, "run": run}

    def restore(self, data: Any) -> bool:
        """Adopt a record a previous core of this app session persisted. A run
        that was still going is closed as interrupted: its ops died with that
        core (main kills every engine op when the core goes away), and its
        unfinished rows say so instead of spinning forever. True if a run came back."""
        if not isinstance(data, dict):
            return False
        self.seq = max(self.seq, int(data.get("seq") or 0))
        run = data.get("run")
        if not isinstance(run, dict) or not isinstance(run.get("rows"), list):
            return False
        rows = {}
        for row in run["rows"]:
            if isinstance(row, dict) and row.get("folderPath"):
                rows[row["folderPath"]] = row
        r = {**run, "rows": rows}
        if r.get("state") == "running":
            r.update(state="done", aborted=True, interrupted=True,
                     durationMs=max(0, _now_ms() - int(r.get("startedAt") or 0)))
            for folder, row in rows.items():
                if row.get("state") in ("queued", "running"):
                    rows[folder] = {**row, "state": "error", "error": "interrupted",
                                    "errorMessage": "interrupted: the app core restarted"}
        self.run = r
        return True


# ── one check (prepare → 1-2 listings → diff) ──

class _Check:
    """Drives one series check through the engine. Every method runs on the
    updates thread; engine callbacks are posted there.

    on_start(): the first listing was granted (the sweep's "checking" row).
    on_result(r): r is the check result ({ok…} or {error…}), or None when the
    check was cancelled before any listing ran (the sweep reports nothing for
    it, as the old pool never claimed such a job)."""

    def __init__(self, svc: "Updates", folder: str, *, lane: str, owner: str, peers: Any = None,
                 include_volumes: bool = False, cancelled: Callable[[], bool] = lambda: False,
                 on_start: Callable[[], None] = lambda: None,
                 on_result: Callable[[Optional[dict]], None] = lambda r: None):
        self._svc = svc
        self.folder = folder
        self._lane, self._owner = lane, owner
        self._peers = peers
        self._include_volumes = include_volumes
        self._cancelled = cancelled
        self._on_start = on_start
        self._on_result = on_result
        self._prepared: Optional[dict] = None
        self._listing: Any = None
        self._volume_list: Any = None
        self._volumes_error: Optional[str] = None
        self._file_based = False
        self._started = False
        self.units: Optional[list] = None  # a novel's: what is in no book (U.diff_novel)

    def start(self) -> None:
        try:
            settings = self._svc.settings()
            self._file_based = jsval.truthy(settings.get("useFileBasedChapterCheck"))
            prepared = U.prepare(self.folder, peer_folders=self._peers, include_volumes=self._include_volumes,
                                 collapse_splits=settings.get("collapseSplits") is True)
        except Exception as e:  # noqa: BLE001 - one odd ledger must not stop a sweep
            prepared = {"error": "check_failed", "message": str(e) or type(e).__name__}
        if "error" in prepared:
            self._begin()
            self._on_result(prepared)
            return
        self._prepared = prepared
        self._submit(0)

    def _begin(self) -> None:
        if not self._started:
            self._started = True
            self._on_start()

    def _submit(self, i: int) -> None:
        post = self._svc.post
        if i > 0 and self._cancelled():
            # The cancel came between the two listings, with no op left to kill.
            return self._fail("aborted")
        argv = self._prepared["runs"][i][1]
        if isinstance(argv, Exception):  # what Node's spawn threw for a non-text argument
            return self._ran(i, {"spawnThrew": str(argv)}, False)
        site = jsval.get(self._prepared["meta"], "site")
        op = Op(op_id=self._svc.engine.new_id("list"), lane=self._lane, kind="list", owner=self._owner,
                argv=argv, timeout_ms=self._prepared.get("timeoutMs", U.LIST_TIMEOUT_MS),
                site=site if isinstance(site, str) and site else None, novel=self._prepared["plan"] == "novel")
        op.on_start = lambda: post(self._begin)
        # op.state is still "queued" when a cancel removed it before it ran.
        def on_done(reply: dict) -> None:
            never_ran = op.state == "queued"
            post(lambda: self._ran(i, reply, never_ran))
        op.on_done = on_done
        self._svc.engine.submit(op, front=i > 0)

    def _fail(self, err: str) -> None:
        self._begin()
        self._on_result({"error": "aborted"} if err == "aborted" else {"error": "check_failed", "message": err})

    def _ran(self, i: int, reply: dict, never_ran: bool) -> None:
        plan = self._prepared["plan"]
        if never_ran:
            if i == 0:
                self._on_result(None)
            else:
                self._fail("aborted")
            return
        spawn = reply.get("spawnError") or ""
        if spawn.startswith("script not found: "):
            self._begin()
            self._on_result({"error": "no_script",
                             "message": "aio-dl.py not found at " + spawn[len("script not found: "):]})
            return
        blocked = U.listing_needs_check(reply)
        if blocked is not None and not (plan == "split" and i == 1):
            self._begin()
            self._on_result(blocked)
            return
        err = reply["spawnThrew"] if "spawnThrew" in reply else \
            U.run_error(reply, self._prepared.get("timeoutMs", U.LIST_TIMEOUT_MS))
        if blocked is not None:
            err = blocked["message"]
        parsed = None
        if err is None:
            parsed = U.parse_listing(reply.get("stdout") or "")
            if parsed is None:
                err = "No JSON output from --list-chapters"
        if plan == "split" and i == 1:
            # The volume half of a two-language series: its failure is reported
            # beside the chapter result, unless the whole check was cancelled.
            if err == "aborted":
                return self._fail(err)
            if err is not None:
                self._volumes_error = err or "Couldn't list volumes"
            else:
                self._volume_list = jsval.or_(jsval.get(parsed, "volumes"), [])
            return self._finish()
        if err is not None:
            return self._fail(err)
        self._listing = parsed
        if plan != "novel" and jsval.get(parsed, "kind") == "novel":
            # Its chapter list is empty on purpose, which would read as "up to date".
            return self._fail("This link leads to a novel. Download it from the Search or New tab.")
        if plan == "volumes":
            self._volume_list = jsval.or_(jsval.get(parsed, "volumes"), [])
        elif plan == "with-volumes":
            # --with-volumes reports volumes:null when listing them raised and
            # still returns the chapter half (aio-dl.py _series_listing_head).
            vols = jsval.get(parsed, "volumes")
            if isinstance(vols, list):
                self._volume_list = vols
            else:
                self._volumes_error = "Couldn't list volumes"
        if plan == "split":
            return self._submit(1)
        self._finish()

    def _finish(self) -> None:
        try:
            if self._prepared["plan"] == "novel":
                r, self.units = U.diff_novel(self._prepared, self._listing)
            else:
                r = U.diff(self._prepared, self._listing, self._volume_list, self._volumes_error,
                           file_based=self._file_based)
            check = jsval.get(self._listing, "check_pending")
            if jsval.truthy(check) and U.result_row({}, r)["state"] == "uptodate":
                # Nothing new in a list that may be short: not known to be up to date.
                r = U.needs_check(check)
        except Exception as e:  # noqa: BLE001 - the old handler's catch → check_failed
            r = {"error": "check_failed", "message": str(e) or type(e).__name__}
        self._begin()
        self._on_result(r)


# ── the service ──

class Updates:
    def __init__(self, data_dir: str, engine: Engine, library: Any, settings: Callable[[], dict],
                 notify: Callable[[str, Any], None]):
        self.engine = engine
        self._library = library
        self.settings = settings
        self._notify = notify
        self._long = LongOps(notify)
        self._path = os.path.join(data_dir, STATE_FILE)
        self._ex = ThreadPoolExecutor(1, thread_name_prefix="aio-core-updates")
        self._timer: Optional[threading.Timer] = None
        self.host_session = ""
        self.record = SweepRecord(notify, self._persist)
        self._sweep: Optional[dict] = None  # the live sweep's driver state
        # Folder -> the novel's chapters that are in no book, for a cross-out of one the
        # row does not name. Not in the record: 3,000 chapters each, written and sent
        # with every snapshot.
        self._novel_units: dict = {}

    def methods(self) -> dict[str, Callable[[dict], Any]]:
        return {
            "core.updates.check": self._check_call,
            "core.updates.startSweep": lambda p: self._ex.submit(self._start_sweep, p),
            "core.updates.state": lambda p: self._ex.submit(self.record.snapshot),
            "core.updates.cancelSweep": lambda p: self._ex.submit(self._cancel_sweep),
            "core.updates.resolveRows": lambda p: self._ex.submit(self._resolve_rows, p),
        }

    def post(self, fn: Callable[[], Any]) -> None:
        def job():
            try:
                fn()
            except Exception:  # noqa: BLE001 - the updates thread must carry on
                print(f"[updates] job failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
        try:
            self._ex.submit(job)
        except RuntimeError:
            pass  # shut down: late engine callbacks after core.shutdown

    def flush(self, timeout: float = 5.0) -> None:
        """Write a pending debounced record now (Android's onStop: the system
        may end a stopped app's process without core.shutdown). Waits on this
        thread; a busy thread past `timeout` is left to its own timer."""
        f: Future = Future()

        def job() -> None:
            try:
                if self._timer is not None:
                    self._write()
            finally:
                f.set_result(None)
        try:
            self._ex.submit(job)
            f.result(timeout)
        except Exception:  # noqa: BLE001 - shut down, or busy past the wait
            pass

    def stop(self) -> None:
        f = Future()
        try:
            self._ex.submit(lambda: (self._write(), f.set_result(None)))
            f.result(5)
        except Exception:  # noqa: BLE001
            pass
        self._ex.shutdown(wait=False)

    # ── hooks from the rest of the core ──
    def adopted(self, host_session: str) -> None:
        """core.runs.adopt arrived (aio_core/downloads.py): restore a record the
        previous core of this same app session left, else start empty."""
        self.post(lambda: self._adopted(host_session))

    def _adopted(self, host_session: str) -> None:
        self.host_session = host_session
        data, problem = jsonfile.load(self._path, None)
        if problem or not isinstance(data, dict) or not host_session or data.get("hostSession") != host_session:
            return
        if self.record.run is not None:
            # A sweep already began in this core (a start raced the adopt): it
            # wins over the old record; only keep ids from repeating.
            self.record.seq = max(self.record.seq, int(data.get("seq") or 0))
            self._write()
            return
        if self.record.restore(data):
            self._notify("updates.progress", {"kind": "snapshot", "runId": self.record.run_id(),
                                              "snapshot": self.record.snapshot()})
            self._write()

    def ignored_changed(self, p: dict, result: dict) -> None:
        """A cross-out was written (library/writes.py set_ignored): move the
        labels on the sweep's row too (was useUpdateCheck.js setRowIgnored's patch)."""
        items = p.get("chapters")
        labels = [jsval.string(c) for c in (items if isinstance(items, list) else [items])]
        kind = p.get("kind") or "chapter"
        ignored = jsval.truthy(p.get("ignored"))
        if kind == "novel":
            folder = p.get("folderPath")
            self.post(lambda: self.record.patch([folder], lambda row: U.patch_novel_ignored(
                row, self._novel_units.get(folder), result["ignoredItems"], ignored)))
            return
        self.post(lambda: self.record.patch([p.get("folderPath")],
                                            lambda row: U.patch_row_ignored(row, labels, ignored, kind)))

    # ── single check (long: the result is ops.done) ──
    def _check_call(self, p: dict) -> dict:
        op_id = LongOps.op_id(p)
        folder = p.get("folderPath")
        if not isinstance(folder, str) or not folder:
            raise ValueError("folderPath must be a non-empty string")
        opts = p.get("opts") if isinstance(p.get("opts"), dict) else {}
        check = _Check(self, folder, lane="interactive", owner=CHECK_OWNER,
                       include_volumes=jsval.truthy(opts.get("includeVolumes")),
                       on_result=lambda r: self._long.ok(op_id, r if r is not None else {"error": "aborted"}))
        self.post(check.start)
        return {"accepted": True}

    # ── the sweep ──
    def _start_sweep(self, p: dict) -> dict:
        opts = p.get("opts") if isinstance(p.get("opts"), dict) else {}
        force = jsval.truthy(opts.get("force"))
        if self.record.is_running() and not force:
            return {"status": "already-running", "runId": self.record.run_id(), "snapshot": self.record.snapshot()}
        if self._sweep is not None:
            self._sweep["cancelled"] = True  # superseded: its late events are dropped by runId
            self.engine.cancel_owner(SWEEP_OWNER)
        run_id, started_at = self.record.begin(0)
        sweep = {"runId": run_id, "startedAt": started_at, "cancelled": False, "launched": False,
                 "outstanding": 0, "completed": 0, "total": 0}
        self._sweep = sweep
        self.engine.set_flag("sweep_active", True)
        self._notify("updates.sweep", {"running": True})
        settings = self.settings()
        n = jsval.number(settings.get("checkAllConcurrency"))
        n = 4 if (n != n or n == 0) else n
        self.engine.set_limit("sweep", int(max(1, min(8, n))))
        threading.Thread(target=self._sweep_scan, args=(sweep, settings), name="aio-core-sweep-scan",
                         daemon=True).start()
        return {"status": "started", "runId": run_id}

    def _sweep_scan(self, sweep: dict, settings: dict) -> None:
        """Off the updates thread: scan the library (no cover side effects) and
        group it into one job per series."""
        try:
            entries = self._library.scan()
            include_completed = settings.get("checkAllIncludeCompleted") is not False

            def checkable(e: dict) -> bool:
                meta = e.get("seriesMeta")
                if jsval.falsy(jsval.get(meta, "url")):
                    return False
                if include_completed:
                    return True
                novel = jsval.get(meta, "novel")
                if any(jsval.truthy(jsval.get(novel, k)) for k in ("locked", "missing", "unproven")):
                    return True  # the author is done, the site's copy is not
                status = jsval.get(meta, "status")
                return jsval.falsy(status) or status in ("Ongoing", "Releasing")
            groups = U.group_entries_by_series([e for e in entries if checkable(e)], self._library.collate)
            jobs = [{"entry": g["primary"],
                     "peers": [m["folderPath"] for m in g["members"] if m is not g["primary"]]} for g in groups]
        except Exception as e:  # noqa: BLE001 - reported on the done event
            print(f"[updates] sweep scan failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            msg = str(e) or type(e).__name__  # bound now: `e` is unset once the except block ends
            self.post(lambda: self._sweep_launch(sweep, None, msg))
            return
        self.post(lambda: self._sweep_launch(sweep, jobs, None))

    @staticmethod
    def _base(job: dict, site: Any, enqueued_at: Any) -> dict:
        e = job["entry"]
        meta = e.get("seriesMeta")
        base = {"folderPath": e["folderPath"], "title": e.get("title"),
                "cover": jsval.or_(jsval.get(meta, "cover"), None), "site": site, "enqueuedAt": enqueued_at}
        if job["peers"]:
            base["memberFolders"] = job["peers"]
        return base

    def _sweep_launch(self, sweep: dict, jobs: Optional[list], error: Optional[str]) -> None:
        run_id = sweep["runId"]
        if sweep is not self._sweep:
            return  # superseded during its scan
        if jobs is None or sweep["cancelled"] or not jobs:
            # An empty library reports 0 ms, as before; a failed or cancelled scan its time.
            took = 0 if jobs == [] and not sweep["cancelled"] else _now_ms() - sweep["startedAt"]
            done = {"kind": "done", "completed": 0, "total": 0, "durationMs": took,
                    "aborted": bool(sweep["cancelled"])}
            if error:
                done["error"] = error
            self._sweep_closed(sweep)
            self.record.emit(run_id, done)
            return
        total = len(jobs)
        sweep.update(launched=True, outstanding=total, total=total)
        # One "queued" row per series up front (one shared instant: the panel's
        # FIFO order is the record's insertion order).
        for job in jobs:
            meta = job["entry"].get("seriesMeta")
            # site is null here but "_" on later rows, as the old handler had it.
            row = {**self._base(job, jsval.or_(jsval.get(meta, "site"), None), sweep["startedAt"]),
                   "state": "queued"}
            self.record.emit(run_id, {"kind": "queued", "row": row, "completed": 0, "total": total})
        for job in jobs:
            self._sweep_job(sweep, job)

    def _sweep_job(self, sweep: dict, job: dict) -> None:
        run_id = sweep["runId"]
        entry = job["entry"]
        site = jsval.or_(jsval.get(entry.get("seriesMeta"), "site"), "_")
        holder: dict = {}

        def base() -> dict:
            if "base" not in holder:
                queued = self.record.row_for(run_id, entry["folderPath"])
                holder["base"] = self._base(job, site, (queued or {}).get("enqueuedAt") or _now_ms())
            return holder["base"]

        def on_start() -> None:
            self.record.emit(run_id, {"kind": "running", "row": {**base(), "state": "running"},
                                      "completed": sweep["completed"], "total": sweep["total"]})

        def on_result(r: Optional[dict]) -> None:
            if r is not None:
                sweep["completed"] += 1
                if check.units is not None:
                    self._novel_units[entry["folderPath"]] = check.units
                self.record.emit(run_id, {"kind": "completed", "row": U.result_row(base(), r),
                                          # Fresh site fields for the library grid; not part of the row.
                                          "updatedMeta": r.get("updatedMeta") or None,
                                          "completed": sweep["completed"], "total": sweep["total"]})
            sweep["outstanding"] -= 1
            if sweep["outstanding"] == 0:
                self._sweep_closed(sweep)
                self.record.emit(run_id, {"kind": "done", "completed": sweep["completed"], "total": sweep["total"],
                                          "durationMs": _now_ms() - sweep["startedAt"],
                                          "aborted": bool(sweep["cancelled"])})

        check = _Check(self, entry["folderPath"], lane="sweep", owner=SWEEP_OWNER, peers=job["peers"],
                       cancelled=lambda: sweep["cancelled"],
                       on_start=on_start, on_result=on_result)
        check.start()

    def _sweep_closed(self, sweep: dict) -> None:
        """Before the done event: whoever reacts to "done" already sees no sweep."""
        if sweep is self._sweep:
            self._sweep = None
            self.engine.set_flag("sweep_active", False)
            self._notify("updates.sweep", {"running": False})

    def _cancel_sweep(self) -> dict:
        sweep = self._sweep
        if sweep is None or not self.record.is_running():
            return {"ok": False}
        sweep["cancelled"] = True
        self.engine.cancel_owner(SWEEP_OWNER)  # queued ops end unreported; running ones report "aborted"
        return {"ok": True}

    def _resolve_rows(self, p: dict) -> dict:
        folders = p.get("folderPaths")
        folders = folders if isinstance(folders, list) else [folders]
        for f in folders:
            self._novel_units.pop(f, None)  # their counts are 0 now
        return {"ok": True, "resolved": self.record.patch(folders, U.resolve_row)}

    # ── persistence (debounced like the queue snapshot) ──
    def _persist(self, now: bool) -> None:
        if now:
            self._write()
            return
        if self._timer is not None:
            return
        self._timer = threading.Timer(PERSIST_DEBOUNCE_S, lambda: self.post(self._write))
        self._timer.daemon = True
        self._timer.start()

    def _write(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if not self.host_session:
            return  # before adopt: never overwrite what a previous core left
        try:
            jsonfile.save(self._path, {**self.record.to_json(), "hostSession": self.host_session})
        except OSError as e:
            print(f"[updates] could not save {STATE_FILE}: {e}", file=sys.stderr, flush=True)
