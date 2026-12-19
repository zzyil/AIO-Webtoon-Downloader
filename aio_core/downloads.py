"""Downloads service: one actor thread that owns the queue model and runs its effects.

aio_core/queue.py decides (pure); this module executes: it builds each start's
argv from the settings saved at that moment (recipe.py + argv.py), asks the
host to start/cancel runs (`host.run.start` / `host.run.cancel`, served by
UI-source/electron/core/runs-host.js on desktop), writes the queue snapshot,
history and ui_meta.json, arms timers, and emits the events the renderer's
useDownloader.js view reads (`downloads.changed`, `runs.progress`,
`runs.complete`, `runs.log`). The log lines themselves are kept by
aio_core/run_log.py (`run_log`), which both hosts feed.

Why an actor: RPC handlers run on several threads and the queue has ordering
invariants (one anchor, one run per tmp folder). Every mutation is a job on
one thread; the host's run reports and the renderer's intents are dispatched
INLINE by rpc.Peer (see INLINE_METHODS) so they reach the actor in the order
they were sent. A job that raises is reported to its caller and the actor
carries on: one bad input must not wedge the queue.
The resume bar's scan and delete run on the caller's pool thread. Two scans do run
on the actor: the one that restores the queue at app launch (inside core.runs.adopt,
so inside the host's handshake) and a paused run's chapter count.
"""

from __future__ import annotations

import json
import os
import queue as _q
import sys
import threading
import time
import traceback
from concurrent.futures import Future
from typing import Any, Callable, Optional

from item_kinds import parse_tmp_dir_name, tmp_prefix
from novels.job import VERSION as JOB_VERSION
from novels.sources.registry import is_novel_link

from . import argv as A
from . import recipe as R
from . import resumable
from .queue import QueueModel, StartPlan
from .run_log import RunLog
from .store.settings_schema import platform_default

JOB_INLINE = 4000  # a novel's order longer than this goes in a file (novels/job.py)
PERSIST_DEBOUNCE_S = 0.3  # was useDownloader.js QUEUE_PERSIST_DEBOUNCE_MS before P2

# Methods rpc.Peer runs on its reader thread (order-preserving); each only
# posts a job and returns a Future.
INLINE_METHODS = frozenset({
    "core.downloads.view", "core.queue.enqueue", "core.queue.resume", "core.queue.remove",
    "core.queue.startNow", "core.queue.retry", "core.runs.clearFinished", "core.runs.adopt", "core.runs.records",
    "core.runs.exited", "core.runs.cancelled", "core.runs.quitting", "core.queue.setPaused",
    # Not an actor job: added to the log at once, so a run's last lines are
    # kept before its exit (read next on the same thread) ends it with a divider.
    "core.runs.lines",
})


class Downloads:
    def __init__(self, *, settings, history, queue_store, notify: Callable[[str, Any], None],
                 request: Callable[[str, Any], Future], capacity: Optional[int] = None,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
                 batch_urls: bool = True, modernize: bool = True):
        """settings/history/queue_store: the aio_core/store objects. notify sends
        a core event; request sends a core→host call and returns its Future.
        capacity: how many runs may be live at once (queue.py; None = no limit).
        batch_urls: contract.CAPABILITIES' `batchUrls` for this platform; False
        (Android) splits a several-URL download into one queue item per URL. modernize:
        its `modernize`; False (Android, no JXL/AVIF encoder) drops a saved
        Modernize setting, which aio-dl.py would otherwise end the run over."""
        self._settings = settings
        self._history = history
        self._store = queue_store
        self._notify = notify
        self._request = request
        self._now = now_ms
        self.on_adopt: list[Callable[[str], None]] = []
        self.working_dir_default = ""
        self._batch_urls = batch_urls
        self._modernize = modernize
        self.run_log = RunLog(notify, now_ms=now_ms)
        self.model = QueueModel(self._build, self._display_args, now_ms=now_ms, capacity=capacity,
                                tmp_for=self._tmp_for, cached_for=self._cached_for)
        self._jobs: "_q.Queue[tuple[Callable[[], Any], Future]]" = _q.Queue()
        self._persist_timer: Optional[threading.Timer] = None
        self._thread = threading.Thread(target=self._loop, name="aio-core-downloads", daemon=True)
        self._thread.start()

    # ── actor ──
    def submit(self, fn: Callable[[], Any]) -> Future:
        fut: Future = Future()
        self._jobs.put((fn, fut))
        return fut

    def _loop(self) -> None:
        while True:
            fn, fut = self._jobs.get()
            if fn is None:
                fut.set_result(None)
                return
            try:
                value = fn()
            except Exception as e:  # noqa: BLE001 - goes back to the caller
                self.model.effects.clear()  # a failed input leaves its partial effects undone
                fut.set_exception(e)
                continue
            try:
                self._run_effects()
            except Exception:  # noqa: BLE001 - an effect failing must not stop the queue
                print(f"[aio_core] downloads effect failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)
            fut.set_result(value)

    def flush(self, timeout: float = 5.0) -> None:
        """Write the queue snapshot now if a debounced write is pending
        (Android's onStop; see CoreService.flush)."""
        def job() -> None:
            if self._persist_timer is not None:
                self._write_snapshot()
        try:
            self.submit(job).result(timeout=timeout)
        except Exception:  # noqa: BLE001 - a busy actor keeps its own timer
            pass

    def stop(self) -> None:
        """Flush the snapshot and end the actor (core.shutdown)."""
        self.submit(self._write_snapshot).result(timeout=10)
        self._jobs.put((None, Future()))

    # ── settings / paths ──
    def _s(self) -> dict:
        return self._settings.resolved()

    def working_dir(self) -> str:
        return self._settings.stored().get("workingDir") or self.working_dir_default

    # ── start building (called by the model inside actor jobs) ──
    def _display_args(self, item: dict) -> Any:
        if R.is_novel(item["recipe"]):
            return R.novel_display_args(item["recipe"].get("input") or {}, self._s())
        return self._supported(R.final_args(item["recipe"], self._s()))

    def _supported(self, args: dict) -> dict:
        """*args* without what this platform's engine would refuse. The other
        modernize* keys only reach the command line beside `modernize` (argv.py)."""
        return args if self._modernize else {k: v for k, v in args.items() if k != "modernize"}

    def _build(self, item: dict, run_id: str) -> StartPlan:
        s = self._s()
        if item.get("type") == "resume":
            tmp = item.get("tmpDir") or ""
            parsed = parse_tmp_dir_name(os.path.basename(str(tmp)))
            kind = parsed[1] if parsed else "chapter"
            argv = A.build_resume_argv(url=item.get("url"), tmp_dir=tmp, kind=kind, fmt=item.get("format"),
                                       epub_layout=item.get("epubLayout"), settings=s)
            # ui_meta.json's format for a resume: the old downloader.js wrote its
            # fallback ("pdf") here, not the resumed format; kept, per platform.
            return StartPlan(argv, kind, args=None, fmt=platform_default(s, "format"))
        if R.is_novel(item.get("recipe")):
            return self._build_novel(item, run_id, s)
        args = R.final_args(item["recipe"], s) if item.get("recipe") is not None else dict(item.get("args") or {})
        args = self._supported(args)
        download_args = args
        prefetched = None
        if args.get("prefetchedAlts"):
            rest = {k: v for k, v in args.items() if k != "prefetchedAlts"}
            download_args = rest
            try:
                prefetched = resumable.write_prefetched(run_id, args["prefetchedAlts"])
                download_args = {**rest, "multiSourcePrefetched": prefetched}
            except (OSError, TypeError, ValueError) as e:
                self.model.effects.append(("log", run_id, f"[!] Failed to write prefetched alts: {e}; falling back to search", "warning"))
        if (item.get("recipe") or {}).get("kind") == "newTab" and is_novel_link(item.get("url")):
            # It may lead to a novel, which then is saved as novels are. A comic's run
            # ignores it.
            download_args = {**download_args, "novelJob": json.dumps({
                "v": JOB_VERSION, "default_layout": R.novel_files(s),
                **({"places": False} if (item["recipe"].get("input") or {}).get("fromBatch") else {})})}
        argv = A.build_engine_argv(download_args, item.get("url"), s)
        kind = "volume" if download_args.get("downloadVolumes") is True else "chapter"
        return StartPlan(argv, kind, args=args, series_dir=download_args.get("seriesDir") or None,
                         prefetched_path=prefetched,
                         fmt=download_args.get("format") or platform_default(s, "format"))

    def _build_novel(self, item: dict, run_id: str, s: dict) -> StartPlan:
        args = R.final_args(item["recipe"], s)
        order, path, error = json.dumps(args["novelJob"], separators=(",", ":")), None, None
        if len(order) > JOB_INLINE:
            try:
                path = resumable.write_novel_job(run_id, order)
                order = "@" + path
            except OSError as e:
                # Never started without it: that would download chapters nobody chose.
                error = f"The chosen chapters could not be written down for the download: {e}"
        shown = self._display_args(item)
        return StartPlan(A.build_engine_argv({**args, "novelJob": order}, item.get("url"), s), "novel", args=shown,
                         series_dir=args.get("seriesDir"), prefetched_path=path, fmt="epub", error=error)

    # ── effects ──
    def _run_effects(self) -> None:
        """Run the effects one input left, in order. Each effect is isolated: one
        that raises (a snapshot write on a full disk, a host call) is logged and
        the rest still run. Skipping a later `start` would leave its run live
        with no host process behind it: the queue would wait for its end forever."""
        fx, self.model.effects = self.model.effects, []
        view_dirty = False
        for e in fx:
            try:
                view_dirty = self._run_effect(e) or view_dirty
            except Exception:  # noqa: BLE001 - see the docstring
                print(f"[aio_core] downloads effect {e[0]!r} failed:\n{traceback.format_exc()}",
                      file=sys.stderr, flush=True)
        if view_dirty:
            self._notify("downloads.changed", {"seq": self.model.seq, "view": self.model.view()})

    def _run_effect(self, e: tuple) -> bool:
        """One effect; True when it asks for a view notify."""
        kind = e[0]
        if kind == "view":
            return True
        elif kind == "persist":
            self._persist_soon()
        elif kind == "persist_now":
            self._write_snapshot()
        elif kind == "start":
            self._host_start(e[1])
        elif kind == "cancel":
            self._request("host.run.cancel", {"runId": e[1]})
        elif kind == "advance":
            t = threading.Timer(e[1] / 1000.0, lambda: self.submit(self.model.advance))
            t.daemon = True
            t.start()
        elif kind == "progress":
            r = self.model.runs.get(e[1])
            if r is not None:
                self._notify("runs.progress", {"downloadId": e[1], "progress": self.model.run_view(r)["progress"],
                                               "rev": r["rev"], "epoch": self.model.epoch})
        elif kind == "history":
            r = self.model.runs[e[1]]
            try:
                self._history.update(e[1], r["result"])
            except OSError as err:
                print(f"[aio_core] history write for {e[1]} failed: {err}", file=sys.stderr, flush=True)
        elif kind == "discard_prefetched":
            resumable.remove_quietly(e[1])
        elif kind == "complete":
            r = self.model.runs[e[1]]
            res = r["result"] or {}
            url = r["url"][0] if isinstance(r["url"], list) else r["url"]
            title = (r["merged"] or {}).get("title") or res.get("title") or r["displayUrl"] or url or "Download"
            self.run_log.end(e[1], str(title), str(res.get("status") or "completed"), res.get("duration"))
            self._notify("runs.complete", {"downloadId": e[1], "result": r["result"]})
        elif kind == "ui_meta":
            self._write_ui_meta(e[1])
        elif kind == "log":
            self.run_log.add(e[1], e[2], e[3])
        elif kind == "leases":
            self._notify("library.leases", {"leases": self.model.lease_view()})
        return False

    def _host_start(self, run_id: str) -> None:
        payload = self.model.host_start_payload(run_id, self.working_dir())
        fut = self._request("host.run.start", payload)

        def _done(f: Future) -> None:
            try:
                f.result()
            except Exception as err:  # noqa: BLE001 - RpcError, transport gone
                why = str(err)  # `err` is unbound again before the actor runs the job
                self.submit(lambda: self.model.start_failed(run_id, why))
        fut.add_done_callback(_done)

    def _tmp_for(self, kind: str, hid: str) -> Optional[str]:
        """A paused run's resumable folder, if the engine made one (run_params.json
        is what a resume replays). One stat on the actor, at a pause-stop's exit."""
        path = os.path.join(self.working_dir(), tmp_prefix(kind) + str(hid))
        return path if os.path.isfile(os.path.join(path, "run_params.json")) else None

    @staticmethod
    def _cached_for(tmp_dir: str) -> Optional[int]:
        """A paused run's finished chapters, for its queue card."""
        try:
            return resumable.cached_chapters(tmp_dir)
        except OSError:
            return None

    def _write_ui_meta(self, run_id: str) -> None:
        r = self.model.runs.get(run_id)
        if r is None or not r.get("hid"):
            return
        url = r["url"][0] if isinstance(r["url"], list) else r["url"]
        title = (r["merged"] or {}).get("title") or ""
        resumable.write_ui_meta(os.path.join(self.working_dir(), tmp_prefix(r["kind"]) + r["hid"]), url, title, r["fmt"], r["startedAt"])

    def _persist_soon(self) -> None:
        if self._persist_timer is not None:
            return
        def fire():
            self.submit(self._flush_debounced)
        self._persist_timer = threading.Timer(PERSIST_DEBOUNCE_S, fire)
        self._persist_timer.daemon = True
        self._persist_timer.start()

    def _flush_debounced(self) -> None:
        self._persist_timer = None
        self._write_snapshot()

    def _write_snapshot(self) -> None:
        if self._persist_timer is not None:
            self._persist_timer.cancel()
            self._persist_timer = None
        if self.model.mode == "booting":
            return  # never overwrite the snapshot before adopt has read it
        try:
            self._store.save(self.model.snapshot())
        except OSError as err:
            # A full or failing disk: the queue lives on in memory and the next
            # change writes again. Raising here would fail whatever job wrote it.
            print(f"[aio_core] queue snapshot write failed: {err}", file=sys.stderr, flush=True)

    # ── RPC methods ──
    def methods(self) -> dict[str, Callable[[dict], Any]]:
        m = self.model
        return {
            "core.downloads.view": lambda p: self.submit(m.view),
            "core.queue.enqueue": lambda p: self.submit(lambda: self._enqueue(p)),
            "core.queue.resume": lambda p: self.submit(lambda: m.resume(p.get("item") or {})),
            "core.queue.remove": lambda p: self.submit(lambda: m.remove(p.get("id")) or {"ok": True}),
            "core.queue.startNow": lambda p: self.submit(lambda: m.start_now(p.get("id")) or {"ok": True}),
            "core.queue.retry": lambda p: self.submit(lambda: m.retry(p.get("id"))),
            "core.queue.setPaused": lambda p: self.submit(
                lambda: m.set_paused(bool(p.get("paused")), str(p.get("reason") or "user"))),
            "core.runs.clearFinished": lambda p: self.submit(lambda: m.clear_finished() or {"ok": True}),
            "core.runs.adopt": lambda p: self.submit(lambda: self._adopt(p)),
            "core.queue.releaseHold": lambda p: self.submit(m.release_hold),
            "core.runs.records": lambda p: self.submit(lambda: m.records(p.get("runId"), p.get("records") or [])),
            "core.runs.exited": lambda p: self.submit(lambda: self._exited(p)),
            "core.runs.cancelled": lambda p: self.submit(lambda: m.cancel(p.get("runId"), from_host=True)),
            "core.runs.lines": lambda p: self.run_log.add_many(p.get("lines")),
            "core.runs.logTail": lambda p: self.run_log.tail(),
            "core.runs.clearLog": lambda p: self.run_log.clear(),
            "core.runs.quitting": lambda p: self.submit(lambda: m.quitting() or {"ok": True}),
            "core.resumable.scan": self._scan,
            "core.resumable.delete": self._delete,
        }

    def _enqueue(self, p: dict) -> dict:
        url = p.get("url")
        if not url or (isinstance(url, list) and not url):
            raise ValueError("enqueue needs a url")
        if isinstance(url, list) and len(url) > 1 and not self._batch_urls:
            return self._enqueue_each(url, p)
        recipe = p.get("recipe")
        if isinstance(url, list) and len(url) > 1 and any(map(is_novel_link, url)):
            # One batch process cannot hold a novel's order and its pause. What is
            # left over stays one batch.
            comics = [u for u in url if not is_novel_link(u)]
            parts = ([comics if len(comics) > 1 else comics[0]] if comics else []) + [u for u in url if is_novel_link(u)]
            return self._enqueue_parts(parts, p, len(url))
        if recipe is not None:
            return self.model.enqueue(url, recipe=recipe)
        frozen = {**R.global_args(self._s()), **(p.get("args") or {})}
        return self.model.enqueue(url, frozen=frozen)

    def _enqueue_each(self, urls: list, p: dict) -> dict:
        """Several URLs where one run cannot hold them (Android: aio-dl.py's
        batch supervisor spawns a Python interpreter per URL, which an embedded
        one cannot; aio-dl.py _self_spawn_unavailable). One queue item per URL,
        in order, each built as a one-URL download (a New-tab recipe's urlCount
        drives --jobs, so it becomes 1). Answers the first item's result plus
        `count`. One actor job, so nothing starts between two of them except
        the first, which may start at once as a single URL would."""
        return self._enqueue_parts(urls, p, len(urls))

    def _enqueue_parts(self, parts: list, p: dict, count: int) -> dict:
        """Each part (a URL or a list of them) as an item of its own."""
        recipe = p.get("recipe")
        first = None
        for part in parts:
            sub = {**p, "url": part}
            if isinstance(recipe, dict) and recipe.get("kind") == "newTab" and isinstance(recipe.get("input"), dict):
                sub["recipe"] = {**recipe, "input": {
                    **recipe["input"], "urlCount": len(part) if isinstance(part, list) else 1,
                    # Chapters typed for a batch are numbers of comics; a novel takes
                    # them as places in its list (_build, novels/job.py places).
                    **({"fromBatch": True} if is_novel_link(part) else {})}}
            res = self._enqueue(sub)
            first = first or res
        return {**first, "count": count}

    def _adopt(self, p: dict) -> dict:
        paths = p.get("paths") or {}
        if paths.get("workingDirDefault"):
            self.working_dir_default = paths["workingDirDefault"]
        host_session = str(p.get("hostSession") or "")
        res = self.model.adopt(
            host_session=host_session, quitting=bool(p.get("quitting")),
            live=p.get("live") or [], finished=p.get("finished") or [], snap=self._store.get(),
            scan=lambda: resumable.backfill(resumable.scan(self.working_dir()), self._history.list()),
            held=bool(p.get("held")))
        resumable.drop_old_run_files()
        # Other session state keyed by the host session (aio_core/updates.py adopted);
        # each listener only posts to its own thread.
        for cb in self.on_adopt:
            cb(host_session)
        return res

    def _exited(self, p: dict) -> dict:
        self.model.exited(p.get("runId"), p.get("exitCode"), p.get("spawnError"), p.get("final"), p.get("endedAt"))
        return {"ok": True}

    def _scan(self, p: dict) -> list:
        return resumable.backfill(resumable.scan(self.working_dir()), self._history.list())

    def _delete(self, p: dict) -> dict:
        busy = self.submit(self.model.busy_tmp_dirs).result(timeout=30)
        return resumable.delete_tmp(self.working_dir(), p.get("dir"), busy)

    # ── folder leases, for the library writer (aio_core/library/writes.py) ──
    def acquire_lease(self, folders: list, urls: list, reason: str) -> dict:
        return self.submit(lambda: self.model.acquire_lease(folders, urls, reason)).result(timeout=30)

    def release_lease(self, lease_id: str) -> None:
        # Never raises: a lease left behind would hold the queue until the core restarts.
        try:
            self.submit(lambda: self.model.release_lease(lease_id)).result(timeout=30)
        except Exception:  # noqa: BLE001
            print(f"[aio_core] releasing {lease_id} failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)

    def settings_changed(self) -> None:
        self.submit(self.model.settings_changed)
