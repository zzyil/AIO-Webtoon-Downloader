"""The download queue and run table: a state machine with no I/O.

Owns what useDownloader.js owned before P2 (plan §14.3): the queued items, the
runs (live and finished), the serial "anchor" (the one run whose end starts the
next queued item; "start alongside" runs are extras), restore after a restart,
and what is persisted. Every input is a method; each returns its reply and
appends effects to `self.effects`, which aio_core/downloads.py executes in
order on its actor thread (start/cancel a run on the host, write the snapshot,
history, ui_meta.json, timers, events). Time and argv building are injected so
tests/test_aio_core_queue.py drives it deterministically.

Behaviour kept from useDownloader.js (grep the JS names there at 1d8e8b5):
- enqueue starts at once when no anchor is set, else appends (queueDownload);
- resume dedupes by tmpDir, starts or appends, answers started/queued/
  duplicate/noop (resumeDownload);
- startNow runs a queued item alongside the anchor, or as the anchor when
  nothing runs (startQueuedNow); remove drops a queued item by id;
- the next item starts 500 ms after the anchor ends or is cancelled, a head
  item whose recipe cannot be read is dropped and the next tried after 300 ms
  (_startNextInQueue);
- a recipe resolves when its item STARTS, under the settings saved then.
Deliberate changes (plan §14.5, D-P2-*): a cancelled run ends "cancelled"
(was "failed"); a start the host refuses is retried after 1 s, at most
START_ATTEMPTS times; resume dedupe also counts cancelled runs whose process is
still alive; runs ending while the app quits stay in the snapshot's `running`
list on every quit path, so the next launch resumes them.

Folder leases (plan §15.5): a library delete or merge first takes a lease on
its folders in ONE step of the downloads actor, which also checks no live run
targets them (the busy rule, `targets`); while the lease is held, a start
whose target is leased waits in the queue instead of starting (it is not a
start failure, so it spends none of the START_ATTEMPTS). Releasing re-arms the
queue. Leases live in memory: a core that dies mid-merge has no lease left to
release. The host is told about leases (effect "leases") so Device Sync's busy
check counts them (main.js, grep coreLeases).

Pause (plan §16.5, user 2026-12-10): `set_paused(True, reason)` stops every
live run (a core-initiated cancel the host does not echo back) and nothing
starts from the queue until `set_paused(False)`; new downloads and resumes
queue instead of starting. "Start now" still starts, because it is an explicit
request. A stopped run is NOT a user cancel: it keeps its snapshot entry while
it winds down (a quit or crash meanwhile resumes it at next launch, as a quit
does) and at its exit it leaves the view without a history entry and goes back
to the head of the queue as a resume job (its tmp folder, found through the
injected `tmp_for`), or as its original item when it never made one. A run
that exits 0 while stopping simply completed. The flag persists in the
snapshot, so a paused queue stays paused across launches. reason: "user" from
the Queue tab; "android-timeout" when Android's 6 h foreground-service limit
paused it (transport_inproc.py timeout_pause). QueueTab.jsx pausedText words the
banner by it.

One run at a time (Android, `capacity` 1; a memory budget, plan §17.2): the
next start waits until the last run's process is GONE, cancelled or not.
Engine ops are no part of this: they have their own bound (engine.py).
"""

from __future__ import annotations

import copy
import os
import time
from typing import Any, Callable, Iterable, Optional

from . import progress as P
from . import resumable

ADVANCE_AFTER_END_MS = 500
RETRY_BAD_HEAD_MS = 300
RETRY_START_MS = 1000
START_ATTEMPTS = 5
FINISHED_KEEP = 200  # finished cards kept for the view until "clear finished"


class LeaseWait(Exception):
    """_start found the item's folder or series leased: it waits, nothing started."""


def folder_key(path: Any) -> Optional[str]:
    """One spelling per folder: realpath + normcase ("C:\\M\\x" == "c:/m/X/")."""
    if not isinstance(path, str) or not path.strip():
        return None
    return os.path.normcase(os.path.realpath(path))


def _url_keys(url: Any) -> set:
    from .library.scan import normalize_series_url  # the library's identity rule
    urls = url if isinstance(url, list) else [url]
    return {k for k in (normalize_series_url(u) for u in urls if isinstance(u, str)) if k}


def targets(series_dir: Any, url: Any, folders: set, urls: set) -> bool:
    """The busy rule, Device Sync's (sync/service.js _busyCheck): a run targets
    a folder when its --series-dir IS that folder, or when its URL is the
    folder's ledger URL. A run with neither cannot be matched and does not
    count (library.js-era merge refused on ANY URL-less run; plan D-P3-2)."""
    key = folder_key(series_dir)
    if key is not None and key in folders:
        return True
    return bool(urls) and not _url_keys(url).isdisjoint(urls)


class StartPlan:
    """What `build` returns for an item: the argv and display facts of a start.
    `args` = the resolved (pre-limit) args the card and snapshot show; None for
    resume jobs, which replay run_params.json."""

    def __init__(self, argv: list, kind: str, args: Optional[dict] = None, series_dir: Any = None,
                 prefetched_path: Optional[str] = None, fmt: str = "pdf", error: Optional[str] = None):
        """prefetched_path: a file made for this run, deleted when it ends (also a
        novel's order). error: it cannot run; its card fails with this text."""
        self.argv = argv
        self.kind = kind
        self.args = args
        self.series_dir = series_dir
        self.prefetched_path = prefetched_path
        self.error = error
        self.fmt = fmt  # ui_meta.json's format (as the old downloader.js: meta.args?.format || "pdf")


class QueueModel:
    def __init__(self, build: Callable[[dict, str], StartPlan], display_args: Callable[[dict], Any],
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000), capacity: Optional[int] = None,
                 tmp_for: Callable[[str, str], Optional[str]] = lambda kind, hid: None,
                 cached_for: Callable[[str], Optional[int]] = lambda tmp: None):
        """build(item, run_id) → StartPlan, raising ValueError (RecipeError) for
        an unreadable recipe. display_args(item) → the args a queued recipe item
        would start with now (badges), or None. tmp_for(kind, hid) → the run's
        resumable tmp folder when it exists (downloads.py: one stat), else None.
        cached_for(tmpDir) → how many finished chapters that folder holds."""
        self._build = build
        self._display_args = display_args
        self._now = now_ms
        self._tmp_for = tmp_for
        self._cached_for = cached_for
        self.capacity = capacity  # None = unlimited extras (desktop); 1 on Android
        self.items: list[dict] = []
        self.runs: dict[str, dict] = {}  # insertion order = start order
        self.anchor: Optional[str] = None
        self.mode = "booting"  # booting | active | quitting
        self.paused = False  # set_paused; orthogonal to mode, persisted in the snapshot
        self.paused_reason: Optional[str] = None
        # Boot hold (plan §16.2): adopt(held=True) restores the queue but starts
        # nothing until release_hold(). Never persisted and never shown: it is
        # the host saying "no user has seen this process yet", not a user pause.
        self.held = False
        self.next_q = 0
        self.next_run = 0
        self.seq = 0
        # This core process's start time. A restarted core counts seq (and each
        # run's rev) from 0 again, so the renderer orders views and progress by
        # (epoch, seq|rev): lib/downloadsView.js (the renderer's view), grep isNewer.
        self.epoch = now_ms()
        self.attempts: dict[str, int] = {}
        self.host_session: Optional[str] = None
        self.effects: list[tuple] = []
        self.leases: dict[str, dict] = {}  # lease id → {folders, urls, reason, paths}
        self.next_lease = 0

    # ── helpers ──
    def _fx(self, *e: Any) -> None:
        self.effects.append(e)

    def _changed(self, persist: bool = True) -> None:
        self.seq += 1
        self._fx("view")
        if persist:
            self._fx("persist")

    def mint_q(self) -> str:
        self.next_q += 1
        return f"q{self.next_q}"

    def _mint_run(self) -> str:
        self.next_run += 1
        return f"dl_{self.next_run}_{self._now()}"

    def _live(self) -> list[dict]:
        return [r for r in self.runs.values() if not r["exited"]]

    def _room(self) -> bool:
        """Whether one more run may go live. Desktop (capacity None): always.
        Android: a cancelled run counts until its process is gone, so two are
        never alive together."""
        if self.capacity is None:
            return True
        return len(self._live()) < self.capacity

    def _can_start_anchor(self) -> bool:
        return (self.anchor is None and self.mode == "active" and not self.paused and not self.held
                and self._room())

    def _can_start_direct(self) -> bool:
        """A new item may skip the queue only when nothing waits in it for a
        lease: while one holds the head, new items queue behind it."""
        return self._can_start_anchor() and not (self.leases and self.items)

    def _arm(self, ms: int) -> None:
        self._fx("advance", ms)

    # ── starting ──
    def _start(self, item: dict, role: str, origin: str) -> str:
        """Create the run and ask the host to start it. Raises ValueError from
        build (unreadable recipe) before anything changes. origin: "direct"
        (enqueue/resume started at once), "head" (queue drain), "now" (startNow)."""
        run_id = self._mint_run()
        plan = self._build(item, run_id)
        url = item.get("url")
        if self._leased(plan.series_dir, url):
            self._fx("discard_prefetched", plan.prefetched_path)
            raise LeaseWait()
        # The `paused` marker is a queue position (_requeue_paused), not part
        # of the recipe: a run's item never carries it into a later requeue.
        item = {k: v for k, v in item.items() if k != "paused"}
        resume = item.get("type") == "resume"
        overlay = {"phase": "resuming", "title": item.get("title") or ""} if resume else {"phase": "starting"}
        run = {
            "runId": run_id, "role": role, "origin": origin, "item": item, "kind": plan.kind,
            "url": url, "displayUrl": item.get("displayUrl"), "args": plan.args,
            "tmpDir": item.get("tmpDir"), "queuedAt": item.get("queuedAt"), "startedAt": self._now(),
            "status": "running", "cancelRequested": False, "pauseRequested": False, "exited": False, "inSnapshot": True,
            "overlay": overlay, "state": None, "children": {}, "merged": None, "rev": 0,
            "result": None, "hid": None, "metaWritten": False, "fmt": plan.fmt,
            "prefetched": plan.prefetched_path, "seriesDir": plan.series_dir, "argv": plan.argv,
        }
        self.runs[run_id] = run
        if role == "anchor":
            self.anchor = run_id
        self._changed()
        # Written BEFORE the host hears of it: a core crash between the two must
        # not leave the item queued while its process runs (double start).
        self._fx("persist_now")
        if plan.error:
            self.exited(run_id, None, refused=plan.error)
        else:
            self._fx("start", run_id)
        return run_id

    def host_start_payload(self, run_id: str, cwd: str) -> dict:
        r = self.runs[run_id]
        url = r["url"]
        return {
            "runId": run_id, "itemId": r["item"].get("id"), "item": r["item"], "role": r["role"],
            "argv": r["argv"], "cwd": cwd, "kind": r["kind"], "args": r["args"], "startedAt": r["startedAt"],
            "meta": {"url": url[0] if isinstance(url, list) else url, "urls": url if isinstance(url, list) else [url],
                     "displayUrl": r["displayUrl"], "seriesDir": r["seriesDir"], "tmpDir": r["tmpDir"]},
        }

    def start_failed(self, run_id: str, error: str) -> None:
        """The host refused or failed to spawn: the run never existed. The item
        goes back to the queue (direct starts to the tail, queue starts to the
        head) and is retried after 1 s, up to START_ATTEMPTS."""
        r = self.runs.pop(run_id, None)
        if r is None:
            return
        item = r["item"]
        self._fx("discard_prefetched", r["prefetched"])
        if self.anchor == run_id:
            self.anchor = None
        if "id" not in item:  # a direct start had no queue id yet; it needs one to wait in the queue
            item = {**item, "id": self.mint_q(), "queuedAt": self._now()}
        key = item["id"]
        self.attempts[key] = self.attempts.get(key, 0) + 1
        if self.attempts[key] >= START_ATTEMPTS:
            self.attempts.pop(key, None)
            self._fx("log", None, f"[!] Gave up starting {item.get('displayUrl') or item.get('url')}: {error}", "error")
        else:
            if r["origin"] == "direct":
                self.items.append(item)
            else:
                self.items.insert(0, item)
        if self.mode == "active":
            self._arm(RETRY_START_MS)
        self._changed()

    # ── renderer intents ──
    def enqueue(self, url: Any, recipe: Any = None, args: Any = None, frozen: Optional[dict] = None) -> dict:
        """queueDownload. `frozen` = args already merged under recipe.global_args by
        the caller (downloads.py _enqueue, for a recipe-less item); a recipe is validated by building it."""
        display_url = f"{url[0]} (+{len(url) - 1} more)" if isinstance(url, list) else url
        item: dict = {"type": "download", "url": url, "displayUrl": display_url}
        if recipe is not None:
            item["recipe"] = recipe
            # Fail at the caller, not later at start (queueDownload did the same):
            # raises ValueError with the recipe's own message.
            self._display_args(item)
        else:
            item["args"] = frozen if frozen is not None else (args or {})
        if self._can_start_direct():
            try:
                run_id = self._start(item, "anchor", "direct")
                return {"status": "started", "downloadId": run_id}
            except LeaseWait:
                pass  # queued below; release_lease re-arms the queue
        item = {"id": self.mint_q(), **item, "queuedAt": self._now()}
        self.items.append(item)
        self._changed()
        return {"status": "queued", "id": item["id"]}

    def resume(self, req: dict) -> dict:
        if not isinstance(req, dict) or not req.get("url"):
            return {"status": "noop"}
        title = req.get("title") or (req.get("params") or {}).get("title") or ""
        item = {"id": self.mint_q(), "type": "resume", "url": req["url"], "tmpDir": req.get("tmpDir"),
                "format": req.get("format"), "epubLayout": req.get("epubLayout"), "title": title,
                "cachedChapters": req.get("cachedChapters"), "displayUrl": title or req["url"],
                "queuedAt": self._now()}
        item = {k: v for k, v in item.items() if v is not None}
        tmp = req.get("tmpDir")
        if tmp:
            dup_q = any(q.get("type") == "resume" and q.get("tmpDir") == tmp for q in self.items)
            dup_run = tmp in self.busy_tmp_dirs()
            if dup_q or dup_run:
                return {"status": "duplicate"}
        if self._can_start_direct():
            try:
                self._start(item, "anchor", "direct")
                return {"status": "started"}
            except LeaseWait:
                pass
        self.items.append(item)
        self._changed()
        return {"status": "queued"}

    def remove(self, item_id: Any) -> None:
        before = len(self.items)
        self.items = [q for q in self.items if q.get("id") != item_id]
        if len(self.items) != before:
            self._changed()

    def retry(self, run_id: Any) -> dict:
        """Queue a finished run's item again (result.canRetry) and take its card away."""
        r = self.runs.get(run_id)
        if r is None or not (r["result"] or {}).get("canRetry") or r.get("cleared"):
            return {"ok": False}
        r["cleared"] = True
        self.items.append({**{k: v for k, v in r["item"].items() if k != "restored"}, "id": self.mint_q(), "queuedAt": self._now()})
        self._changed()
        if self.anchor is None and self.mode == "active":
            self._arm(0)
        return {"ok": True}

    def start_now(self, item_id: Any) -> None:
        item = next((q for q in self.items if q.get("id") == item_id), None)
        if item is None or self.mode != "active" or self.held:
            return
        becomes_anchor = self.anchor is None
        # One run at a time (Android) and a paused queue: only to the front, as the
        # button says ("Move to front", QueueTab); nothing starts while paused.
        if not self._room() or (self.capacity is not None and self.paused):
            self.items = [item] + [q for q in self.items if q is not item]
            self._changed()
            return
        rest = [q for q in self.items if q is not item]
        self.items = rest
        try:
            self._start(item, "anchor" if becomes_anchor else "extra", "now")
        except LeaseWait:
            self.items = [item] + rest  # waits at the head; release_lease re-arms
            self._changed()
        except ValueError as e:
            self._fx("log", None, f"[!] Dropped a queued download whose saved recipe can't be read: {e}", "warning")
            self._changed()
            if becomes_anchor:
                self._arm(RETRY_BAD_HEAD_MS)

    def cancel(self, run_id: str, *, from_host: bool = False) -> dict:
        """Stop a run. The renderer's Stop goes to the HOST (it works with the
        core down); the host kills the process and reports here with
        from_host=True. A core-initiated cancel asks the host to kill."""
        r = self.runs.get(run_id)
        if r is None or r["exited"]:
            return {"ok": True}
        if not r["cancelRequested"]:
            r["cancelRequested"] = True
            r["pauseRequested"] = False  # Stop while pausing: the user's cancel wins
            r["status"] = "cancelled"
            r["inSnapshot"] = False  # a user cancel is not resumed at next launch
            if not from_host:
                self._fx("cancel", run_id)
            if self.anchor == run_id:
                self.anchor = None
                if self.mode == "active":
                    self._arm(ADVANCE_AFTER_END_MS)
            self._changed()
        return {"ok": True}

    def clear_finished(self) -> None:
        """clearCompleted: every card that is not running leaves the view. A
        cancelled run whose process is still winding down is only hidden; it
        stays in the table until it exits (history and the quit gate need it)."""
        for k in list(self.runs):
            r = self.runs[k]
            if r["exited"]:
                del self.runs[k]
            elif r["status"] != "running":
                r["cleared"] = True
        self._changed()  # the snapshot's finished list must forget them too

    def set_paused(self, paused: bool, reason: str = "user") -> dict:
        """Pause or resume the queue (module header). Pausing again only updates
        the reason; resuming re-arms the queue, whose head is the stopped run(s)."""
        paused = bool(paused)
        if paused:
            self.paused = True
            self.paused_reason = reason or "user"
            for k, r in self.runs.items():
                if not r["exited"] and not r["cancelRequested"] and not r["pauseRequested"]:
                    r["pauseRequested"] = True
                    self._fx("cancel", k)
        elif self.paused:
            self.paused = False
            self.paused_reason = None
            # Items keep their `paused` marker: it is _requeue_paused's insert
            # point (a run still unwinding goes after them), and QueueTab shows
            # its badge only while the queue is paused. _start drops it.
            if self.mode == "active":
                self._arm(0)
        self._changed()
        self._fx("persist_now")
        return {"ok": True, "paused": self.paused}

    def _requeue_paused(self, r: dict) -> None:
        """A run the pause stopped goes back to the head: as a resume job on its
        tmp folder when it has one, else as the item it started from. The
        anchor's goes first; an extra's goes after the stopped items already
        at the head. Never a second job for a tmp folder already queued."""
        item = r["item"] if isinstance(r["item"], dict) else {}
        url = r["url"]
        tmp = item.get("tmpDir") if item.get("type") == "resume" else None
        if tmp is None and r["hid"] and not isinstance(url, list) and not resumable.is_local_novel(item):
            # A batch (list url) re-runs whole: one tmp folder per title, not one per run.
            tmp = self._tmp_for(r["kind"], r["hid"])
        title = (r["merged"] or {}).get("title") or item.get("title") or ""
        if tmp:
            if any(q.get("type") == "resume" and q.get("tmpDir") == tmp for q in self.items):
                return
            args = r["args"] if isinstance(r["args"], dict) else {}
            new = {"id": self.mint_q(), "type": "resume", "url": url, "tmpDir": tmp,
                   "format": item.get("format") or args.get("format"),
                   "epubLayout": item.get("epubLayout") or args.get("epubLayout"), "title": title,
                   # Counted now: the item's own count is from before this run.
                   "cachedChapters": self._cached_for(tmp),
                   "displayUrl": title or r["displayUrl"] or url, "queuedAt": self._now(), "paused": True}
            new = {k: v for k, v in new.items() if v is not None}
        else:
            new = {k: v for k, v in item.items() if k not in ("restored",)}
            new.update({"id": self.mint_q(), "queuedAt": self._now(), "paused": True})
        at = 0 if r["role"] == "anchor" else next(
            (i for i, q in enumerate(self.items) if not q.get("paused")), len(self.items))
        self.items.insert(at, new)

    # ── timers ──
    def advance(self) -> None:
        """_startNextInQueue: start the head as the anchor."""
        if not self.items or not self._can_start_anchor():
            return
        head = self.items[0]
        try:
            self.items = self.items[1:]
            self._start(head, "anchor", "head")
        except LeaseWait:
            self.items = [head] + self.items  # serial queue: the head waits for the lease
        except ValueError as e:
            self._fx("log", None, f"[!] Dropped a queued download whose saved recipe can't be read: {e}", "warning")
            self._changed()
            self._arm(RETRY_BAD_HEAD_MS)

    # ── host reports ──
    def records(self, run_id: str, records: list) -> None:
        """Latest engine records for a run (aio-dl.py _install_jsonl_sink): each
        carries cumulative state; a batch run's children are merged as the old
        parser read them (progress.merge_batch). Older seq than seen = ignored."""
        r = self.runs.get(run_id)
        if r is None or r["exited"]:
            return
        changed = False
        for rec in records or []:
            if not isinstance(rec, dict):
                continue
            wid = rec.get("wid") or ""
            child = r["children"].setdefault(wid, {"seq": 0, "state": None, "reducer": None})
            seq = rec.get("seq") or 0
            if seq <= child["seq"]:
                continue
            child["seq"] = seq
            state = rec.get("state")
            if state is None:  # engine without aio_core on its path: reduce here
                if child["reducer"] is None:
                    child["reducer"] = P.Reducer(r["kind"])
                child["reducer"].apply(rec.get("ev") or {}, now_ms=rec.get("t"))
                state = dict(child["reducer"].state)
            if state.get("itemKind") == "novel" and not isinstance(r["url"], list):
                r["kind"] = "novel"  # names its tmp folder; a batch can mix kinds
            state = {**state, "itemKind": "novel" if state.get("itemKind") == "novel" else r["kind"]}
            prev = child["state"]
            if r["merged"] is None:
                r["merged"] = P.initial_state(r["kind"])
                r["counts"] = {}
            before = dict(r["merged"])
            P.merge_batch(r["merged"], prev, state, r["counts"], wid)
            child["state"] = state
            if r["merged"] != before:
                changed = True
            ev = rec.get("ev") or {}
            if ev.get("kind") == "series" and not r["metaWritten"] and r["merged"].get("hid"):
                r["metaWritten"] = True
                r["hid"] = r["merged"]["hid"]
                self._fx("ui_meta", run_id)
                self._fx("persist")  # the snapshot's restore matches on hid
        if changed:
            r["pushed"] = True
            r["rev"] += 1
            self._fx("progress", run_id)

    def exited(self, run_id: str, exit_code: Any, spawn_error: Optional[str] = None,
               final: Optional[list] = None, ended_at: Optional[int] = None, refused: Optional[str] = None) -> Optional[dict]:
        """The process is gone. Builds the history result, then (effects) writes
        history and the snapshot BEFORE the host's exit report is acknowledged.
        `refused`: it never started (StartPlan.error); the card says why and offers
        `retry`."""
        r = self.runs.get(run_id)
        if r is None or r["exited"]:
            return None
        if final:
            self.records(run_id, final)
        end = ended_at if ended_at is not None else self._now()
        duration = end - r["startedAt"]
        if (r["pauseRequested"] and not spawn_error and exit_code != 0 and self.mode != "quitting"):
            # Stopped by the pause: not a finished download. No history, no card;
            # it waits at the head of the queue (module header).
            del self.runs[run_id]
            self._fx("discard_prefetched", r["prefetched"])
            self._requeue_paused(r)
            if self.anchor in (run_id, None):
                # The queue may have been resumed while this run was dying, when
                # there was nothing to start yet: without an anchor, only this
                # exit can start what it just put back (an extra's too).
                self.anchor = None
                if self.mode == "active":
                    self._arm(ADVANCE_AFTER_END_MS)
            self._changed()
            self._fx("persist_now")
            return None
        if refused:
            result = {"exitCode": -1, "status": "failed", "failureReason": refused, "canRetry": True, "duration": duration}
        elif spawn_error:
            result = {"exitCode": -1, "status": "error", "error": spawn_error, "duration": duration}
        else:
            # A run the quit killed was interrupted, not failed (the host kills
            # without a per-run cancel; it keeps its snapshot entry to resume).
            interrupted = r["cancelRequested"] or (self.mode == "quitting" and exit_code != 0)
            status = "cancelled" if interrupted else "completed" if exit_code == 0 else "failed"
            result = {"exitCode": exit_code, "status": status, "duration": duration,
                      **(r["merged"] or P.initial_state(r["kind"]))}
        r["exited"] = True
        r["result"] = result
        r["status"] = result["status"]
        if self.mode != "quitting":
            r["inSnapshot"] = False
        self._fx("history", run_id)
        self._fx("discard_prefetched", r["prefetched"])
        self._fx("complete", run_id)
        if self.anchor == run_id or (self.capacity is not None and self.anchor is None):
            # (Android: a cancelled run's exit makes room for the next item.)
            self.anchor = None if self.anchor == run_id else self.anchor
            if self.mode == "active":
                self._arm(ADVANCE_AFTER_END_MS)
        self._trim_finished()
        self._changed(persist=False)
        self._fx("persist_now")
        return result

    def _trim_finished(self) -> None:
        """Oldest END first: a long run that started before the kept ones must
        survive its own exit, whose effects (history, complete) still read it."""
        done = [k for k, r in self.runs.items() if r["exited"] and not r["inSnapshot"]]
        done.sort(key=lambda k: (self.runs[k]["startedAt"] or 0)
                  + ((self.runs[k]["result"] or {}).get("duration") or 0))
        for k in done[:-FINISHED_KEEP] if len(done) > FINISHED_KEEP else []:
            del self.runs[k]

    def quitting(self) -> None:
        if self.mode == "quitting":
            return
        self.mode = "quitting"
        self._fx("persist_now")

    def settings_changed(self) -> None:
        if any(q.get("recipe") is not None for q in self.items):
            self._changed(persist=False)

    # ── restore ──
    def release_hold(self) -> dict:
        """End the boot hold: the queue may start its head now."""
        was = self.held
        self.held = False
        if was and self.mode == "active":
            self._arm(0)
        return {"ok": True, "wasHeld": was}

    def adopt(self, *, host_session: str, quitting: bool, live: list, finished: list,
              snap: Any, scan: Callable[[], list], held: bool = False) -> dict:
        """Called on every (re)connect of the host. Same host session (the core
        restarted under a running app): rebuild runs from the host's live table,
        put back at the head any start the snapshot recorded but the host never
        received. New session (app launch): restore the snapshot (resumable.restore_items)."""
        same = isinstance(snap, dict) and snap.get("hostSession") == host_session and host_session
        self.host_session = host_session
        if isinstance(snap, dict) and snap.get("paused"):
            self.paused = True
            self.paused_reason = snap.get("pausedReason") or "user"
        restored = 0
        if same:
            self.items = list(snap.get("queue") or [])
            self.next_q = max(self.next_q, int(snap.get("nextQ") or 0), resumable.max_q_id(self.items))
            self.next_run = max(self.next_run, int(snap.get("nextRun") or 0))
            live_ids = {s.get("runId") for s in live}
            for entry in snap.get("finished") or []:
                self._restore_finished(entry, live_ids)
            pausing = set(snap.get("pausing") or [])
            for s in live:
                self._adopt_live(s, pausing)
            for entry in snap.get("running") or []:
                rid = entry.get("downloadId")
                if rid in live_ids or rid in set(finished) or not isinstance(entry.get("item"), dict):
                    continue
                self.items.insert(0, entry["item"])  # decided, never reached the host
                restored += 1
            self.anchor = next((k for k, r in self.runs.items() if r["role"] == "anchor" and not r["exited"]
                                and not r["cancelRequested"]), None)
        else:
            live_dirs = scan()
            self.next_q = max(self.next_q, resumable.max_q_id((snap or {}).get("queue") or []))
            items = resumable.restore_items(snap, live_dirs, self.mint_q, self._now)
            self.items = items + self.items
            restored = len(items)
        self.mode = "quitting" if quitting else "active"
        self.held = bool(held)
        self._changed()
        self._fx("persist_now")
        if self.mode == "active" and not self.held:
            self._arm(0)
        return {"restored": restored, "sameSession": bool(same)}

    def _restore_finished(self, entry: Any, live_ids: set) -> None:
        """A finished card from the previous core's snapshot, frozen as it was
        shown: exited, nothing left to report, cleared by Clear like any other."""
        if not isinstance(entry, dict) or not isinstance(entry.get("view"), dict):
            return
        rid, v = entry.get("downloadId"), entry["view"]
        if not isinstance(rid, str) or rid in live_ids or rid in self.runs:
            return
        self.runs[rid] = {
            "runId": rid, "role": "extra", "origin": "restored", "item": {}, "kind": entry.get("kind") or "chapter",
            "url": v.get("url"), "displayUrl": v.get("displayUrl"), "args": v.get("args"),
            "tmpDir": v.get("tmpDir"), "queuedAt": v.get("queuedAt"), "startedAt": v.get("startedAt") or 0,
            "status": v.get("status") or "completed", "cancelRequested": False, "pauseRequested": False,
            "exited": True, "inSnapshot": False,
            "overlay": dict(v.get("progress") or {}), "state": None, "children": {}, "merged": None,
            "rev": v.get("rev") or 0, "result": v.get("result"), "hid": entry.get("hid"), "metaWritten": True,
            "fmt": entry.get("fmt") or "pdf", "prefetched": None, "seriesDir": None, "argv": [],
        }

    def _adopt_live(self, s: dict, pausing: set = frozenset()) -> None:
        """pausing: run ids the previous core was stopping for the pause. The
        host saw that stop as a cancel (it marks every kill cancelRequested),
        so its flag is read back as a pause-stop for those runs."""
        rid = s.get("runId")
        if not rid or rid in self.runs:
            return
        if rid in pausing:
            s = {**s, "cancelRequested": False}
        item = s.get("item") or {}
        resume = item.get("type") == "resume"
        meta = s.get("meta") or {}
        self.runs[rid] = {
            "runId": rid, "role": s.get("role") or "extra", "origin": "adopted", "item": item,
            "kind": s.get("kind") or "chapter", "url": item.get("url", meta.get("url")),
            "displayUrl": item.get("displayUrl", meta.get("displayUrl")), "args": s.get("args"),
            "tmpDir": item.get("tmpDir"), "queuedAt": item.get("queuedAt"), "startedAt": s.get("startedAt") or self._now(),
            "status": "cancelled" if s.get("cancelRequested") else "running",
            "cancelRequested": bool(s.get("cancelRequested")), "pauseRequested": rid in pausing, "exited": False,
            "inSnapshot": not s.get("cancelRequested"),
            "overlay": {"phase": "resuming", "title": item.get("title") or ""} if resume else {"phase": "starting"},
            "state": None, "children": {}, "merged": None, "rev": 0, "result": None, "hid": None,
            "metaWritten": True,  # the first core already wrote it (or the folder did not exist yet)
            "fmt": (s.get("args") or {}).get("format") or "pdf", "prefetched": s.get("prefetched"),
            "seriesDir": meta.get("seriesDir"), "argv": s.get("argv") or [],
        }
        self.records(rid, s.get("records") or [])
        r = self.runs[rid]
        if r["merged"] and r["merged"].get("hid"):
            r["hid"] = r["merged"]["hid"]

    # ── outputs ──
    def run_view(self, r: dict) -> dict:
        """One activeDownloads card. `rev` counts progress changes: the renderer
        keeps a runs.progress push only while its rev is newer than the view's
        (useDownloader.js, grep progressOverlay)."""
        prog = {**r["overlay"], **(r["merged"] or {})} if r.get("pushed") else dict(r["overlay"])
        v = {"url": r["url"], "displayUrl": r["displayUrl"], "args": r["args"], "status": r["status"],
             "progress": prog, "startedAt": r["startedAt"], "rev": r["rev"]}
        if r["tmpDir"]:
            v["tmpDir"] = r["tmpDir"]
        if r["queuedAt"] is not None:
            v["queuedAt"] = r["queuedAt"]
        if r["result"] is not None:
            v["result"] = r["result"]
        if r["pauseRequested"] and not r["exited"]:
            v["pausing"] = True
        return v

    def view(self) -> dict:
        queue = []
        for item in self.items:
            if item.get("recipe") is None:
                queue.append(item)
                continue
            try:
                args = self._display_args(item)
            except ValueError:
                args = None
            if resumable.is_novel_item(item):
                # Without the chosen chapters (recipe.py novel_display_args).
                item = {**item, "recipe": {"kind": "novel"}}
            queue.append({**item, "args": args} if args is not None else item)
        return {"seq": self.seq, "epoch": self.epoch, "anchorId": self.anchor, "paused": self.paused,
                "pausedReason": self.paused_reason, "queue": copy.deepcopy(queue),
                "runs": {k: self.run_view(r) for k, r in self.runs.items() if not r.get("cleared")}}

    def snapshot(self) -> dict:
        running = []
        for k, r in self.runs.items():
            if not r["inSnapshot"]:
                continue
            url = r["url"]
            prog = self.run_view(r)["progress"]  # what the card shows (resume overlay title included)
            running.append({
                "downloadId": k, "hid": r["hid"] or prog.get("hid") or None, "kind": r["kind"],
                "url": (url[0] if isinstance(url, list) else url) or None, "displayUrl": r["displayUrl"] or None,
                "title": prog.get("title") or None, "type": "resume" if r["tmpDir"] else "download",
                "tmpDir": r["tmpDir"] or None, "args": r["args"] or None,
                "item": r["item"], "role": r["role"],
            })
        # Finished cards, newest last: read back only by a same-session adopt (a
        # core restart under a running app), so a core crash does not empty the
        # Queue tab's Recent list. A new app session ignores them, as the
        # renderer-held list before P2 never outlived the app.
        finished = [{"downloadId": k, "view": self.run_view(r), "kind": r["kind"], "hid": r["hid"], "fmt": r["fmt"]}
                    for k, r in self.runs.items() if r["exited"] and not r["inSnapshot"] and not r.get("cleared")]
        return {"queue": copy.deepcopy(self.items[:resumable.QUEUE_PERSIST_LIMIT]), "running": running,
                "finished": copy.deepcopy(finished[-FINISHED_KEEP:]),
                "savedAt": self._now(), "v": 2, "hostSession": self.host_session, "anchorId": self.anchor,
                "nextQ": self.next_q, "nextRun": self.next_run, "paused": self.paused,
                "pausedReason": self.paused_reason,
                "pausing": [k for k, r in self.runs.items() if r["pauseRequested"] and not r["exited"]]}

    # ── folder leases (library delete / merge) ──
    def _leased(self, series_dir: Any, url: Any) -> bool:
        return any(targets(series_dir, url, l["folders"], l["urls"]) for l in self.leases.values())

    def acquire_lease(self, folders: Iterable[str], urls: Iterable[Any], reason: str) -> dict:
        """Lease *folders* (and the series *urls* their ledgers name) unless a
        live run targets them or another lease holds one: {ok, lease} or
        {ok: False, error: "download_running"|"folder_busy", title}."""
        paths = [f for f in folders if isinstance(f, str)]
        fkeys = {k for k in map(folder_key, paths) if k}
        ukeys = set().union(*(_url_keys(u) for u in urls)) if urls else set()
        for r in self.runs.values():
            # A cancelled run still writes until its process exits.
            if not r["exited"] and targets(r.get("seriesDir"), r.get("url"), fkeys, ukeys):
                return {"ok": False, "error": "download_running",
                        "title": r["item"].get("title") or r.get("displayUrl") or r.get("url") or ""}
        for l in self.leases.values():
            if fkeys & l["folders"] or ukeys & l["urls"]:
                return {"ok": False, "error": "folder_busy", "title": l["reason"]}
        self.next_lease += 1
        lid = f"lease{self.next_lease}"
        self.leases[lid] = {"folders": fkeys, "urls": ukeys, "reason": reason, "paths": paths}
        self._fx("leases")
        return {"ok": True, "lease": lid}

    def release_lease(self, lease_id: str) -> None:
        if self.leases.pop(lease_id, None) is None:
            return
        self._fx("leases")
        if self.mode == "active" and self.items:
            self._arm(0)

    def lease_view(self) -> list:
        return [{"folders": l["paths"], "reason": l["reason"]} for l in self.leases.values()]

    def busy_tmp_dirs(self) -> set[str]:
        """The resumable folders live runs use: a resume's own, and the one each
        title of a fresh run writes (known once the engine reported its hid)."""
        out = set()
        for r in self._live():
            if r["tmpDir"]:
                out.add(r["tmpDir"])
            names = {(r["kind"], r["hid"])} | {
                ((c["state"] or {}).get("itemKind") or r["kind"], (c["state"] or {}).get("hid"))
                for c in r["children"].values()}
            out.update(filter(None, (self._tmp_for(k, h) for k, h in names if h)))
        return out
