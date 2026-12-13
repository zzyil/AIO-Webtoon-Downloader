"""Android transport: the core runs inside the host's own process (Chaquopy),
so there are no pipes. Twin of transport_fd.py; plans
sync-temp/plans/android-shared-ui.md §16.1-16.2 (the transport), §17 (engine
processes).

Who talks to whom:

  page (WebView)  ──{t:"invoke", channel:"aio:core"}──▶  Kotlin UiBridge
       ▲                                                    │ page_invoke(gen, raw)
       │ port.toPage(gen, json)                             ▼
       └────────────── Outbox ◀── replies / events ── Connection ─ rpc.Peer ─ CoreService
                                                            │ port.hostRequest(id, method, json)
                                                            ▼
                                             Kotlin HostMethods (host.collate, host.pdfThumb)
                                                            │ host_reply(id, ok, json)
                                                            ▼ back into the Peer

`port` is a Kotlin object (com.aio.downloader.web.CoreHost's port). toPage,
hostRequest, activity and runFinished ONLY ENQUEUE and return: they are called
under the Peer's send lock, which is not re-entrant, so a port method that
called back into this module synchronously would deadlock. The engine methods
(engineStart / engineAbort / engineKill, hosts/android_spawner.py) and
prepareImages are called with no core lock held; the first blocks until an
engine process has the job, the last calls back into Python (it installs the
image codec).

Everything crossing the JNI boundary is a str, int or bool (a java.util.List
does not arrive as a Python list; memory android-port-state). Structured
values cross as JSON text.

The page's messages use android-transport.js's wire format (generated from
contract.py by codegen.py): the page's invoke id comes back in the reply, and
a reply only reaches the page generation that asked. A generation is a number
Kotlin mints per page `hello` (a reload is a new page whose ids start at 1
again, so an old page's reply must never reach it). Every toPage carries the
generation it is for, and Kotlin drops it if another page has taken over
between this module's check and the UI thread's post.

Outbox (plan §16.1 "events are never dropped, they are coalesced while the
WebView is detached"): see the class. In short: no page → events are dropped
(a new page reads snapshots when it mounts); page hidden (Activity stopped) →
events wait, coalesced by channel policy; page shown again → they flush in
order, then `aio:resync` if anything a snapshot can repair was dropped.

Library folder (plan §16.8): the root is settings key
`libraryDir` when it is an absolute path, else the host's default
(`<externalFilesDir>/manga`). It is applied by setting AIO_OUTPUT_DIR in this
process, where library/root.py reads it, and in every engine job's own
environment (read per job, so a change needs no restart). A configured folder that cannot be
read is NOT silently replaced by the default: the library scans as empty and the
Library tab's banner offers the storage permission (Kotlin
web/HostPermissions.kt). Falling back would show an empty library and write
downloads somewhere the user did not choose. The Settings folder picker checks
a candidate first (probe_library → library/root.py probe).

Engine jobs (host.run.* download runs, host.engine.* update checks, searches,
site capabilities) are served in Python by hosts/proc_engine.py, each in an
Android process of its own (its header says why it is not reached through the
Peer). Its reports go straight to the core's handlers; its log lines go into
the core's download log (run_log.py), which sends them as `runs.log` events;
an op's streamed lines reach the scheduler as core.engine.lines. One run and
OP_CAPACITY ops may be live at once (memory; plan §17.2 D-P5-2). Metadata edits
never become ops here: the core runs metadata_editor itself (CoreService
inproc_metadata).

Outside the page (plan §16.5): every core event also feeds hosts/activity.py,
and its state ({active, title, text, done, total, runId, stopping}) goes to
port.activity whenever it changes: the host keeps its foreground service up
exactly while `active`. A run that ends while the page is not in front is
announced once through port.runFinished.

Read by: the Kotlin host (android/.../web/CoreHost.kt, grep transport_inproc).
Depends on: rpc.py, service.py, contract.py, hosts/ (proc_engine, android_spawner,
activity, engine_child). Tests: tests/test_aio_core_inproc.py.
"""

from __future__ import annotations

import collections
import json
import os
import sys
import threading
import uuid
from concurrent.futures import Future
from typing import Any, Callable, Optional

from . import contract
from .hosts import engine_child
from .hosts.activity import Activity, finished_line
from .hosts.android_spawner import PortSpawner
from .hosts.proc_engine import ProcEngine
from .rpc import Peer, wire_json
from .service import CoreService

# Twin: engine/ServiceLauncher.kt SERVICES has a process for each, plus a spare.
RUN_CAPACITY = 1
OP_CAPACITY = 2
CALL_TIMEOUT_S = 30
# The boot's adopt restores the saved queue and scans the work folder before
# the page may call anything. Slow is not failed: past CALL_TIMEOUT_S the old
# boot gave up and the UI stayed dead for the life of the process (the core
# cannot be restarted in-process); this bound is only against a hang.
BOOT_ADOPT_TIMEOUT_S = 600
# QueueTab.jsx pausedText words the banner by this reason.
TIMEOUT_PAUSE_REASON = "android-timeout"

# What the notification says while only engine ops run (Op.kind → title).
_OP_LABELS = {"search": "Searching…", "list": "Checking for updates…", "caps": "Reading site details…"}
# How long 0 ops must hold before the service may stop (see _engine_state).
OPS_GRACE_S = 5.0

# ── outbox policies, by page channel ──
# One entry survives per key: the event carries the whole state.
#   downloads-changed  the whole view
#   download-progress  cumulative per run (keyed by downloadId)
#   library-thumb-ready  the newest cover per series (keyed by folderPath): no
#                     snapshot rebuilds a cover, so as a delta one dropped past
#                     DELTA_CAP stayed a placeholder until the next re-scan
LATEST_CHANNELS = frozenset({"downloads-changed", "download-progress", "theme-changed", "app-update-status",
                             "permissions-changed", "library-thumb-ready"})
# A hidden page keeps the newest log lines; when older ones had to go, the page
# is told to resync and re-reads them from the core's log (core.runs.logTail,
# aio_core/run_log.py), joined by (epoch, seq) so none shows twice.
RING_CHANNELS = {"download-log": 400}
# Never dropped while the page lives: a waiter depends on each one
# (aio-api.gen.js coreLong resolves only on aio:op-done; a run's end divider
# and library refresh hang off download-complete).
KEEP_CHANNELS = frozenset({"aio:op-done", "download-complete"})
# Every other channel is a delta stream a snapshot can rebuild (sweep rows,
# search lines): queued whole up to this many events in total; past it
# the oldest go and the page is told to re-read its snapshots.
DELTA_CAP = 2000
RESYNC_CHANNEL = "aio:resync"

_ANDROID_EVENT_CHANNELS = frozenset(
    {e.channel for e in contract.renderer_events("android")} | set(contract.ADAPTER_EVENT_CHANNELS))
_CORE_EVENT_CHANNELS = {e.name: e.channel for e in contract.CORE_EVENTS
                        if e.channel and e.channel in _ANDROID_EVENT_CHANNELS}
_RENDERER_CORE_METHODS = frozenset(m.target for m in contract.renderer_methods("android") if m.owner == "core")
_HOST_SERVED = frozenset(h.name for h in contract.HOST_METHODS if h.served_by == "host")


def _event_line(channel: str, args: list) -> str:
    return wire_json({"t": "event", "channel": channel, "args": args})


class Outbox:
    """Everything that goes to the page, in one order, under one lock.

    States: `page` 0 = no live page (before the first hello, after a reload
    started or the renderer died); otherwise the generation of the page that
    said hello last. `visible` follows the Activity (onStart/onStop).
    deliver(gen, line) is the port's toPage.

    Events are serialized when they arrive, not when they flush: the core may
    go on changing a dict it just emitted, and a queued reference would then
    describe the future."""

    def __init__(self, deliver: Callable[[int, str], None]):
        self._deliver = deliver
        self._lock = threading.Lock()
        self.page = 0
        self.visible = False
        self._seq = 0
        self._latest: dict[tuple, tuple[int, str]] = {}
        self._rings: dict[str, collections.deque] = {c: collections.deque(maxlen=n) for c, n in RING_CHANNELS.items()}
        self._keep: list[tuple[int, str]] = []
        self._deltas: collections.deque = collections.deque()
        self._resync = False

    # ── page lifecycle (Kotlin's UI thread posts these to its dispatcher) ──
    def page_opened(self, gen: int) -> None:
        """A page said hello: it is new, so nothing queued for an older page
        matters to it (it reads every snapshot when it mounts)."""
        if gen <= 0:
            raise ValueError("a page generation is a positive number")
        with self._lock:
            self.page = gen
            self._clear()

    def page_closed(self, gen: int = 0) -> None:
        """The page is gone (renderer died, WebView destroyed). gen 0 = whichever is live."""
        with self._lock:
            if gen and gen != self.page:
                return
            self.page = 0
            self._clear()

    def set_visible(self, visible: bool) -> None:
        with self._lock:
            self.visible = bool(visible)
            if self.visible and self.page:
                self._flush()

    # ── traffic ──
    def reply(self, gen: int, page_id: Any, ok: bool, value: Any = None, error: str = "") -> None:
        """A call's answer, only to the page that asked. Not held back while
        hidden: a promise is waiting on it and it is one message."""
        body = {"t": "reply", "id": page_id, "ok": bool(ok)}
        if ok:
            body["value"] = value
        else:
            body["error"] = error or "host call failed"
        line = wire_json(body)
        with self._lock:
            if gen == self.page and gen:
                self._deliver(gen, line)

    def event(self, channel: str, args: list) -> None:
        if channel not in _ANDROID_EVENT_CHANNELS:
            raise ValueError(f"event not in the contract for android: {channel}")
        line = _event_line(channel, args)
        with self._lock:
            if not self.page:
                return
            if self.visible:
                self._deliver(self.page, line)
                return
            self._seq += 1
            if channel in LATEST_CHANNELS:
                key = (channel, self._key(channel, args))
                self._latest.pop(key, None)  # re-insert: flush order is by the newest update
                self._latest[key] = (self._seq, line)
            elif channel in self._rings:
                ring = self._rings[channel]
                if len(ring) == ring.maxlen:
                    self._resync = True  # the oldest goes; the page re-reads the tail
                ring.append((self._seq, line))
            elif channel in KEEP_CHANNELS:
                self._keep.append((self._seq, line))
            else:
                self._deltas.append((self._seq, line))
                if len(self._deltas) > DELTA_CAP:
                    self._deltas.popleft()
                    self._resync = True

    @staticmethod
    def _key(channel: str, args: list) -> Any:
        if channel == "download-progress" and args and isinstance(args[0], dict):
            return args[0].get("downloadId")
        if channel == "library-thumb-ready" and args and isinstance(args[0], dict):
            return args[0].get("folderPath")
        return None

    def _clear(self) -> None:
        self._latest.clear()
        for ring in self._rings.values():
            ring.clear()
        self._keep.clear()
        self._deltas.clear()
        self._resync = False

    def _flush(self) -> None:
        queued = [*self._latest.values(), *self._keep, *self._deltas]
        for ring in self._rings.values():
            queued.extend(ring)
        resync = self._resync
        self._clear()
        for _seq, line in sorted(queued, key=lambda x: x[0]):
            self._deliver(self.page, line)
        if resync:
            self._deliver(self.page, _event_line(RESYNC_CHANNEL, []))

    def queued(self) -> int:
        """How many messages wait for the page (tests, diagnostics)."""
        with self._lock:
            return (len(self._latest) + len(self._keep) + len(self._deltas)
                    + sum(len(r) for r in self._rings.values()))


def _page_id(gen: int, page_id: Any) -> str:
    # The Peer echoes a request's id in its response; this one carries the
    # route back. JSON, not a split string: a page id is whatever the page sent.
    return "p" + json.dumps([gen, page_id], separators=(",", ":"))


class Connection:
    """One per process. Built by `start`; every public method is called by Kotlin."""

    def __init__(self, config: dict, port: Any):
        self._port = port
        self.data_dir = config["dataDir"]
        self.work_dir = config["workDir"]
        self.default_library_dir = config["defaultLibraryDir"]
        self.host_session = uuid.uuid4().hex
        self.outbox = Outbox(port.toPage)
        self._library_dir = ""
        self._hold_released = False
        self._activity = Activity()
        self._activity_lock = threading.Lock()  # states reach the port in the order they were computed
        os.makedirs(self.work_dir, exist_ok=True)
        if config.get("cacheDir"):
            engine_child.configure_env(config["cacheDir"])
        self.executor = ProcEngine(
            spawner=PortSpawner(port),
            report=lambda method, params: self.service.methods[method](params),
            # Into the core's download log (run_log.py), which sends runs.log.
            log=lambda run_id, line, level: self.service.downloads.run_log.add(run_id, line, level),
            lines=lambda op_id, batch: self.service.methods["core.engine.lines"]({"opId": op_id, "lines": batch}),
            work_dir=lambda: self.service.downloads.working_dir(),
            env=lambda: {"AIO_OUTPUT_DIR": os.environ["AIO_OUTPUT_DIR"]})
        try:
            os.makedirs(self.default_library_dir, exist_ok=True)
        except OSError as e:  # external storage unmounted: the scan reports it when asked
            print(f"[aio_core] default library folder: {e}", file=sys.stderr, flush=True)
        peer_box: list[Peer] = []
        self.service = CoreService(
            self.data_dir, lambda method, params: peer_box[0].notify(method, params),
            self._request, capacity=RUN_CAPACITY, op_capacity=OP_CAPACITY,
            inproc_metadata=True, prepare_images=port.prepareImages, platform="android")
        self._peer = Peer(None, self.service.methods, inline=self.service.inline, send_obj=self._route_out)
        peer_box.append(self._peer)
        self._apply_library(self.service.settings.stored())
        self._ops_timer: Optional[threading.Timer] = None
        self.service.engine.on_state(self._engine_state)

    # ── engine ops keep the foreground service up (hosts/activity.py set_ops) ──
    def _engine_state(self) -> None:
        """On the engine actor thread after every change of what runs: count the
        ops (downloads feed Activity through the view).
        A drop to 0 is reported only after OPS_GRACE_S of staying 0: a sweep
        submits its next series after one ends, and a service that stopped in
        that gap could not start again from the background."""
        m = self.service.engine.model
        ops = [*m.running.values(), *m.queued]
        label = _OP_LABELS.get(ops[0].kind, "Working…") if ops else ""
        if self._ops_timer is not None:
            self._ops_timer.cancel()
            self._ops_timer = None
        if ops:
            self._push_activity(lambda a: a.set_ops(len(ops), label))
            return

        def settle() -> None:
            # Re-read on the actor: an op may have entered since the timer was armed.
            self.service.engine.call(lambda: None if m.running or m.queued
                                     else self._push_activity(lambda a: a.set_ops(0)))
        self._ops_timer = threading.Timer(OPS_GRACE_S, settle)
        self._ops_timer.daemon = True
        self._ops_timer.start()

    # ── core → outside ──
    def _request(self, method: str, params: Any) -> Future:
        if method in _HOST_SERVED:
            return self._peer.request(method, params)
        return self.executor.request(method, params)

    def _route_out(self, msg: dict) -> None:
        """Every message the Peer sends (under its send lock; see the header)."""
        if "method" in msg:
            if "id" in msg:  # a core → host request Kotlin serves
                self._port.hostRequest(int(msg["id"]), msg["method"], wire_json(msg.get("params")))
                return
            self._core_event(msg["method"], msg.get("params"))
            return
        mid = msg.get("id")
        if not (isinstance(mid, str) and mid.startswith("p")):
            return  # an error for a message we never sent with a routable id
        try:
            gen, page_id = json.loads(mid[1:])
        except ValueError:
            return
        err = msg.get("error")
        if err is not None:
            self.outbox.reply(gen, page_id, False, error=str(err.get("message") or "app core error"))
        else:
            self.outbox.reply(gen, page_id, True, msg.get("result"))

    def _core_event(self, method: str, params: Any) -> None:
        if method == "settings.changed" and isinstance(params, dict):
            self._apply_library(params.get("stored") or {})
        elif method == "downloads.changed" and isinstance(params, dict):
            self._push_activity(lambda a: a.feed_view(params.get("view")))
        elif method == "runs.progress":
            self._push_activity(lambda a: a.feed_progress(params))
        elif method == "runs.complete" and isinstance(params, dict):
            if not (self.outbox.page and self.outbox.visible):
                notice = finished_line(params.get("result"), "")
                if notice:
                    self._port.runFinished(wire_json(notice))
        channel = _CORE_EVENT_CHANNELS.get(method)
        if channel:
            self.outbox.event(channel, [params])

    def _push_activity(self, feed: Callable[[Activity], Optional[dict]]) -> None:
        with self._activity_lock:
            state = feed(self._activity)
            if state is not None:
                self._port.activity(wire_json(state))

    def _apply_library(self, stored: dict) -> None:
        configured = stored.get("libraryDir")
        configured = configured.strip() if isinstance(configured, str) else ""
        if configured and not os.path.isabs(configured):
            print(f"[aio_core] libraryDir ignored (not an absolute path): {configured!r}", file=sys.stderr, flush=True)
            configured = ""
        self._library_dir = configured
        os.environ["AIO_OUTPUT_DIR"] = configured or self.default_library_dir

    # ── Kotlin → core ──
    def boot(self, contract_hash: str, protocol: int) -> str:
        """The desktop handshake (client.js): hello, then adopt. The adopt is
        HELD: a process Android woke in the background (a notification action,
        the installer's callback) must not start a download; the first Activity
        start calls release_hold. Raises when the generated Kotlin tables come
        from another contract than this Python."""
        hello = self.service.methods["core.hello"]({"host": "android", "protocol": int(protocol),
                                                     "contractHash": contract_hash})
        adopted = self.service.methods["core.runs.adopt"]({
            "hostSession": self.host_session, "quitting": False, "live": [], "finished": [],
            "paths": {"workingDirDefault": self.work_dir}, "held": True}).result(BOOT_ADOPT_TIMEOUT_S)
        return wire_json({"ok": True, "warnings": hello.get("warnings") or [], "restored": adopted.get("restored")})

    def activity_started(self) -> str:
        """An Activity came to the front. The first time in a process this ends
        the boot hold (a failed release is retried at the next start); every
        time it lifts a pause Android's foreground-service time limit caused
        (the limit resets when the user opens the app; a pause the USER set
        stays) and makes the page visible, whatever happened before."""
        try:
            if not self._hold_released:
                self._wait(self.service.methods["core.queue.releaseHold"]({}))
                self._hold_released = True
                self._push_activity(lambda a: a.set_held(False))
            model = self.service.downloads.model

            def lift() -> Any:
                if model.paused and model.paused_reason == TIMEOUT_PAUSE_REASON:
                    return model.set_paused(False)
                return None
            lifted = self._wait(self.service.downloads.submit(lift))
            return wire_json({"ok": True, "liftedTimeoutPause": lifted is not None})
        finally:
            self.outbox.set_visible(True)

    def activity_stopped(self) -> None:
        """The Activity left the screen: hold the page's events (Outbox) and
        write what the core keeps debounced (CoreService.flush)."""
        self.outbox.set_visible(False)
        self.service.flush()

    def timeout_pause(self) -> str:
        """Android's foreground-service time limit ran out (Service.onTimeout):
        pause the queue with its own reason, which stops the live run and puts
        it back at the head as a resume job (queue.py set_paused). A queue the
        user already paused keeps the user's reason."""
        model = self.service.downloads.model

        def pause() -> Any:
            if model.paused:
                return {"ok": True, "paused": True}
            return model.set_paused(True, TIMEOUT_PAUSE_REASON)
        return wire_json(self._wait(self.service.downloads.submit(pause)))

    def cancel_run(self, run_id: str) -> str:
        """The user's Stop (the page's cancel-download channel, the
        notification): straight to the executor, so it works while the
        downloads actor is busy. {ok, known}, as runs-host.js answers."""
        return wire_json(self.executor.cancel(str(run_id), tell_core=True))

    def call(self, method: str, params_json: str = "{}") -> str:
        """A core call the HOST makes for itself (its settings channels), answered
        synchronously on the caller's thread: JSON text out, the core's exception
        out as a PyException."""
        handler = self.service.methods.get(method)
        if handler is None:
            raise ValueError(f"unknown core method {method!r}")
        params = json.loads(params_json) if params_json else {}
        if not isinstance(params, dict):
            raise TypeError("params must be an object")
        return wire_json(self._wait(handler(params)))

    @staticmethod
    def _wait(value: Any) -> Any:
        return value.result(CALL_TIMEOUT_S) if isinstance(value, Future) else value

    def page_opened(self, gen: int) -> None:
        self.outbox.page_opened(int(gen))

    def page_closed(self, gen: int = 0) -> None:
        self.outbox.page_closed(int(gen))

    def set_visible(self, visible: bool) -> None:
        self.outbox.set_visible(bool(visible))

    def page_invoke(self, gen: int, raw: str) -> None:
        """One {t:"invoke", id, channel:"aio:core", args:[{method, params}]} from
        the page, as it arrived. Returns at once; the answer goes through the
        outbox. Only the core methods the contract gives Android's renderer."""
        gen = int(gen)
        try:
            msg = json.loads(raw)
        except ValueError:
            return  # no id to answer
        if not isinstance(msg, dict):
            return
        page_id = msg.get("id")
        args = msg.get("args")
        call = args[0] if isinstance(args, list) and args and isinstance(args[0], dict) else None
        method = call.get("method") if call else None
        if msg.get("channel") != "aio:core" or method not in _RENDERER_CORE_METHODS:
            self.outbox.reply(gen, page_id, False, error=f"renderer may not call core method {method}")
            return
        self._peer.handle_message({"jsonrpc": "2.0", "id": _page_id(gen, page_id), "method": method,
                                   "params": call.get("params")})

    def page_event(self, channel: str, args_json: str = "[]") -> None:
        """An event the HOST raises for the page (theme-changed, app-update-status):
        through the outbox, so it shares the page's order and hidden-page rules."""
        self.outbox.event(channel, json.loads(args_json))

    def host_reply(self, request_id: int, ok: bool, payload: str) -> None:
        """Kotlin's answer to a port.hostRequest: payload = the JSON result, or the error message."""
        if ok:
            self._peer.handle_message({"jsonrpc": "2.0", "id": int(request_id),
                                       "result": json.loads(payload) if payload else None})
        else:
            self._peer.handle_message({"jsonrpc": "2.0", "id": int(request_id),
                                       "error": {"code": -32000, "message": payload or "host method failed"}})

    def probe_library(self, path: str) -> str:
        """The folder picker's check of a candidate library root (library/root.py
        probe): JSON text. Creates the folder when missing; writes and removes
        one marker file."""
        from .library.root import probe
        return wire_json(probe(path))

    def library_state(self) -> str:
        """{root, configured, defaultRoot, thumbCache, searchCovers}: what the host
        needs for its /localfile/ containment and its storage-permission prompt.
        `configured` is "" while the default is in use. searchCovers: where the
        engine caches a search cover it could only fetch past Cloudflare and
        hands back as a `localfile://` URL (twin of sites/madara.py, grep
        search_covers; the renderer maps it with lib/fileUrl.js coverUrl)."""
        return wire_json({"root": os.environ.get("AIO_OUTPUT_DIR") or self.default_library_dir,
                          "configured": self._library_dir, "defaultRoot": self.default_library_dir,
                          "thumbCache": self.service.library.thumb_cache_dir,
                          "searchCovers": os.path.join(os.path.expanduser("~"), ".aio-dl", "cache",
                                                       "search_covers")})


def start(config_json: str, port: Any) -> Connection:
    """config_json: {dataDir, workDir, defaultLibraryDir, cacheDir?}
    (absolute paths). dataDir holds settings.json, the queue snapshot, history
    and the cover cache; workDir the resumable tmp_ folders (filesDir, not the
    cache: Android may clear the cache and lose a partial download, plan
    §16.2); cacheDir the cache root the core shares with the engine processes
    (the series ledger's locks; engine_child.configure_env)."""
    return Connection(json.loads(config_json), port)
