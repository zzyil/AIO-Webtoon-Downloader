"""Engine operations: which one runs when (the scheduler), and running them through the host.

An engine operation is one short-lived engine job other than a download:
`--list-chapters` (single update check or a sweep job), `--search`,
`--site-capabilities`, `--comix-login`, and on desktop a metadata edit
(`metadata_cli.py`; Android edits in the core's process, ops.py).
The core DECIDES which may run (EngineModel, pure); the host EXECUTES them
(`host.engine.exec` / `host.engine.cancel`: a process
per op, killed as a tree, the same env as downloads; served on desktop by
UI-source/electron/core/engine-host.js, on Android by hosts/proc_engine.py). The
host streams filtered stderr lines back as `core.engine.lines` before it
replies, and kills every op when the core disconnects: ops are cheap to redo,
so nothing is adopted after a core restart (plan §15.1).

Why one scheduler (plan §15.3): before P3 three mechanisms decided this
separately — the sweep's worker pool in main.js, searcher.js's "newest search
wins", and Device Sync's 2 s poll of isCheckAllRunning/isSearchRunning — and
none of them saw the others. Lanes:

  lane          limit                      priority  policy
  interactive   4                          0         FIFO (single check, caps, metadata)
  search-tab    1                          0         newest wins per owner
  login         1                          0         FIFO
  sweep         checkAllConcurrency (≤8)   1         site-aware (main.js claimNext, ported);
                                                     one novel list per site at a time
  sync-search   1                          2         only while no sweep is active and no
                                                     Search-tab search exists (find-sources'
                                                     isBlocked rule, grep it in electron/sync/)

Exclusive holds: `profile:<site>` for list ops on sites whose handler drives a
persistent Chromium profile (Chromium locks a user-data-dir; sites/profile_lock
measurement), and comix login. Searches take no hold: a busy site reports
"busy" in the result, as before. The sweep picker counts holds in its cap test,
so a worker never claims a job it would then sit waiting on.

`capacity` bounds ALL running ops together, whatever their lanes allow (None =
unbounded, desktop; Android sets 2, a memory budget: plan §17.2). Downloads are
not ops and take none of it: the queue has its own bound (queue.py `capacity`),
so a search never waits for a download or the other way round. Nothing is
pre-empted: with two sweep jobs running, a tap waits for the first of them.

Waiting is visible: an op that cannot start at submit because every place is
taken (`waiting_for` = "engine") gets `on_wait("engine")` once, on the actor
thread. Only a bounded engine says that, so desktop never does.

Threading: rpc.Peer dispatches `core.engine.lines` inline on its reader thread,
and the `host.engine.exec` reply resolves on that same thread, so both are
posted to this actor's mailbox in wire order — every line of an op is handled
before its completion. Callbacks (on_lines / on_done) run on the actor thread
and must be quick (emit an event, post to another actor).
"""

from __future__ import annotations

import itertools
import json
import queue as _q
import sys
import threading
import traceback
from concurrent.futures import Future
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

# Values are the `site` strings stored in .aio_series.json (handler `name`).
# Was main.js _SERIAL_BROWSER_SITES before P3.
SERIAL_PROFILE_SITES = frozenset({"mangafire", "comix"})

LANES = ("interactive", "search-tab", "login", "sweep", "sync-search")
_PRIORITY = {"interactive": 0, "search-tab": 0, "login": 0, "sweep": 1, "sync-search": 2}
_DEFAULT_LIMITS = {"interactive": 4, "search-tab": 1, "login": 1, "sweep": 4, "sync-search": 1}

# The host's reply when an op never ran (cancelled while queued) or the host
# could not be reached. Same keys as a real reply, so consumers read one shape.
_NOT_RUN = {"exitCode": None, "signal": None, "timedOut": False, "cancelled": False,
            "spawnError": None, "stdout": "", "stderrTail": ""}


def profile_holds(kind: str, site: Optional[str]) -> tuple[str, ...]:
    """The exclusive holds an op of *kind* on *site* takes."""
    if kind == "login":
        return ("profile:comix",)
    if kind == "list" and site in SERIAL_PROFILE_SITES:
        return (f"profile:{site}",)
    return ()


@dataclass
class Op:
    op_id: str
    lane: str
    kind: str  # list | search | caps | login | metadata
    owner: str  # who may cancel it as a group (search-tab, sync, sweep, ...)
    argv: list
    script: str = "engine"  # engine = aio-dl.py; metadata = metadata_cli.py
    stdin: Optional[str] = None
    timeout_ms: Optional[int] = None
    stream: bool = False  # forward stderr lines (search log)
    site: Optional[str] = None
    novel: bool = False  # reads a novel's list (_pick)
    holds: tuple = ()
    on_lines: Optional[Callable[[list], None]] = None
    on_done: Optional[Callable[[dict], None]] = None
    # Called on the actor thread when the op is granted (before the host call):
    # the sweep's "checking" row. Never called for an op cancelled while queued.
    on_start: Optional[Callable[[], None]] = None
    # Called on the actor thread, once, when the op is queued at submit behind
    # a full engine (module header, "Waiting is visible"): the reason, "engine".
    on_wait: Optional[Callable[[str], None]] = None
    seq: int = 0
    state: str = "queued"  # queued | running
    cancel_requested: bool = False

    def __post_init__(self) -> None:
        # Derived here, not at submit, so no path can build an op without its holds.
        self.holds = tuple(self.holds) or profile_holds(self.kind, self.site)

    def host_params(self) -> dict:
        return {"opId": self.op_id, "kind": self.kind, "owner": self.owner, "script": self.script,
                "argv": list(self.argv), "stdin": self.stdin, "timeoutMs": self.timeout_ms,
                "stream": self.stream}


@dataclass
class EngineModel:
    """Pure scheduling state. Every input returns the effects to execute:
    ("exec", op) · ("cancel", op) · ("done", op, reply)."""

    capacity: Optional[int] = None
    limits: dict = field(default_factory=lambda: dict(_DEFAULT_LIMITS))
    flags: dict = field(default_factory=lambda: {"sweep_active": False})
    queued: list = field(default_factory=list)
    running: dict = field(default_factory=dict)
    _seq: Any = field(default_factory=lambda: itertools.count(1))

    # ── inputs ──
    def submit(self, op: Op, front: bool = False) -> list:
        """front: queue ahead of the lane's waiting ops (a series' second
        listing, so a two-run check holds its place as one job did)."""
        op.seq = next(self._seq)
        effects: list = []
        if op.lane == "search-tab":
            # Newest wins: the older search of the same owner is cancelled.
            for other in [o for o in self.queued if o.lane == op.lane and o.owner == op.owner]:
                effects += self._cancel(other)
            for other in [o for o in self.running.values() if o.lane == op.lane and o.owner == op.owner]:
                effects += self._cancel(other)
        if front:
            self.queued.insert(0, op)
        else:
            self.queued.append(op)
        return effects + self.pump()

    def cancel(self, op_id: str) -> list:
        op = self._find(op_id)
        return (self._cancel(op) + self.pump()) if op else []

    def cancel_owner(self, owner: str) -> list:
        effects: list = []
        for op in [o for o in self.queued if o.owner == owner] + [o for o in self.running.values() if o.owner == owner]:
            effects += self._cancel(op)
        return effects + self.pump()

    def finished(self, op_id: str, reply: dict) -> list:
        op = self.running.pop(op_id, None)
        if op is None:
            return []
        return [("done", op, reply)] + self.pump()

    def set_limit(self, lane: str, n: int) -> list:
        self.limits[lane] = max(1, int(n))
        return self.pump()

    def set_flag(self, name: str, value: bool) -> list:
        self.flags[name] = bool(value)
        return self.pump()

    # ── queries ──
    def busy(self, lane: str) -> bool:
        return any(o.lane == lane for o in self.queued) or any(o.lane == lane for o in self.running.values())

    def waiting_for(self, op_id: str) -> Optional[str]:
        """Why a queued op has not started (for "waiting for …" UI), or None."""
        op = next((o for o in self.queued if o.op_id == op_id), None)
        if op is None:
            return None
        held = self._held()
        blocked = [h for h in op.holds if h in held]
        if blocked:
            return blocked[0]
        if op.lane == "sync-search" and not self._sync_admitted():
            return "sweep" if self.flags.get("sweep_active") else "search"
        if self.capacity is not None and len(self.running) >= self.capacity:
            return "engine"
        return op.lane

    # ── internals ──
    def _find(self, op_id: str) -> Optional[Op]:
        return self.running.get(op_id) or next((o for o in self.queued if o.op_id == op_id), None)

    def _cancel(self, op: Op) -> list:
        if op.state == "queued":
            self.queued.remove(op)
            return [("done", op, {**_NOT_RUN, "cancelled": True})]
        if op.cancel_requested:
            return []
        op.cancel_requested = True
        return [("cancel", op)]

    def _held(self) -> set:
        return {h for o in self.running.values() for h in o.holds}

    def _lane_running(self, lane: str) -> list:
        return [o for o in self.running.values() if o.lane == lane]

    def _sync_admitted(self) -> bool:
        if self.flags.get("sweep_active"):
            return False
        return not any(o.lane == "search-tab" for o in list(self.queued) + list(self.running.values()))

    def _grantable(self, op: Op, held: set) -> bool:
        if any(h in held for h in op.holds):
            return False
        if op.lane == "sync-search" and not self._sync_admitted():
            return False
        return True

    def _pick(self, lane: str, held: set) -> Optional[Op]:
        cands = [o for o in self.queued if o.lane == lane]
        if not cands:
            return None
        if lane != "sweep":
            return next((o for o in cands if self._grantable(o, held)), None)
        # Site-aware (main.js claimNext before P3): prefer a site no sweep job is
        # on; otherwise the first job whose site is under its cap (1 for a
        # browser-profile site); otherwise wait rather than pile on. Novel lists
        # count apart, with a cap of 1: the sites are small, and one that has comics
        # too must not read those any slower.
        def key(o: Op) -> tuple:
            return o.site or "_", o.novel
        per_site: dict = {}
        for o in self._lane_running("sweep"):
            per_site[key(o)] = per_site.get(key(o), 0) + 1
        for o in cands:
            if not per_site.get(key(o)) and self._grantable(o, held):
                return o
        for o in cands:
            cap = 1 if o.novel or o.site in SERIAL_PROFILE_SITES else self.limits["sweep"]
            if per_site.get(key(o), 0) < cap and self._grantable(o, held):
                return o
        return None

    def pump(self) -> list:
        effects: list = []
        progress = True
        while progress:
            progress = False
            for lane in sorted(LANES, key=lambda l: (_PRIORITY[l], LANES.index(l))):
                if self.capacity is not None and len(self.running) >= self.capacity:
                    return effects
                if len(self._lane_running(lane)) >= self.limits.get(lane, _DEFAULT_LIMITS[lane]):
                    continue
                op = self._pick(lane, self._held())
                if op is None:
                    continue
                self.queued.remove(op)
                op.state = "running"
                self.running[op.op_id] = op
                effects.append(("exec", op))
                progress = True
                break  # re-evaluate from the highest priority after every grant
        return effects


class Engine:
    """The actor around EngineModel: one thread, a mailbox, the host calls."""

    def __init__(self, request: Callable[[str, Any], Future], capacity: Optional[int] = None):
        self._request = request
        self.model = EngineModel(capacity=capacity)
        self._ids = itertools.count(1)
        self._mail: "_q.Queue[Optional[Callable[[], None]]]" = _q.Queue()
        self._on_state: list = []
        self._thread = threading.Thread(target=self._loop, name="aio-core-engine", daemon=True)
        self._thread.start()

    # ── public, thread-safe ──
    def new_id(self, prefix: str = "eop") -> str:
        return f"{prefix}_{next(self._ids)}"

    def submit(self, op: Op, front: bool = False) -> str:
        def job() -> None:
            self._apply(self.model.submit(op, front))
            if op.on_wait is not None and op.state == "queued" and self.model.waiting_for(op.op_id) == "engine":
                try:
                    op.on_wait("engine")
                except Exception:  # noqa: BLE001
                    print(f"[aio_core] engine op {op.op_id} wait hook failed:\n{traceback.format_exc()}",
                          file=sys.stderr, flush=True)
        self._post(job)
        return op.op_id

    def cancel(self, op_id: str) -> None:
        self._post(lambda: self._apply(self.model.cancel(op_id)))

    def cancel_owner(self, owner: str) -> None:
        self._post(lambda: self._apply(self.model.cancel_owner(owner)))

    def set_limit(self, lane: str, n: int) -> None:
        self._post(lambda: self._apply(self.model.set_limit(lane, n)))

    def set_flag(self, name: str, value: bool) -> None:
        self._post(lambda: self._apply(self.model.set_flag(name, value)))

    def on_state(self, cb: Callable[[], None]) -> None:
        """cb() on the actor thread after every change of what runs (Android keeps its
        foreground service up by it: transport_inproc.py _engine_state)."""
        self._on_state.append(cb)

    def lines(self, p: dict) -> None:
        """core.engine.lines (inline from the reader thread)."""
        op_id, lines = p.get("opId"), p.get("lines") or []
        self._post(lambda: self._deliver_lines(op_id, lines))

    def call(self, fn: Callable[[], Any]) -> Future:
        """Run fn on the actor thread (reads of the model from other threads)."""
        fut: Future = Future()

        def job():
            try:
                fut.set_result(fn())
            except Exception as e:  # noqa: BLE001
                fut.set_exception(e)
        self._post(job)
        return fut

    def stop(self) -> None:
        self._mail.put(None)

    # ── actor ──
    def _post(self, job: Callable[[], None]) -> None:
        self._mail.put(job)

    def _loop(self) -> None:
        while True:
            job = self._mail.get()
            if job is None:
                return
            try:
                job()
            except Exception:  # noqa: BLE001 - one bad op must not stop the scheduler
                print(f"[aio_core] engine job failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)

    def _deliver_lines(self, op_id: Any, lines: list) -> None:
        op = self.model.running.get(op_id)
        if op is not None and op.on_lines:
            op.on_lines(lines)

    def _apply(self, effects: list) -> None:
        changed = False
        for eff in effects:
            if eff[0] == "exec":
                if eff[1].on_start:
                    try:
                        eff[1].on_start()
                    except Exception:  # noqa: BLE001
                        print(f"[aio_core] engine op {eff[1].op_id} start hook failed:\n{traceback.format_exc()}",
                              file=sys.stderr, flush=True)
                self._exec(eff[1])
                changed = True
            elif eff[0] == "cancel":
                self._request("host.engine.cancel", {"opId": eff[1].op_id}).add_done_callback(lambda f: None)
            elif eff[0] == "done":
                changed = True
                op, reply = eff[1], eff[2]
                if op.on_done:
                    try:
                        op.on_done(reply)
                    except Exception:  # noqa: BLE001
                        print(f"[aio_core] engine op {op.op_id} completion failed:\n{traceback.format_exc()}",
                              file=sys.stderr, flush=True)
        if changed:
            for cb in self._on_state:
                try:
                    cb()
                except Exception:  # noqa: BLE001
                    print(f"[aio_core] engine state listener failed:\n{traceback.format_exc()}",
                          file=sys.stderr, flush=True)

    def _exec(self, op: Op) -> None:
        fut = self._request("host.engine.exec", op.host_params())

        def _done(f: Future, op_id=op.op_id) -> None:
            try:
                reply = f.result()
                if not isinstance(reply, dict):
                    reply = {**_NOT_RUN, "spawnError": "malformed host reply"}
            except Exception as e:  # noqa: BLE001 - host refused (quitting) or is gone
                reply = {**_NOT_RUN, "spawnError": str(e) or type(e).__name__}
            self._post(lambda: self._apply(self.model.finished(op_id, {**_NOT_RUN, **reply})))
        fut.add_done_callback(_done)


def last_json_line(stdout: str, opener: str = "{") -> Any:
    """The LAST stdout line that starts with *opener* and parses as JSON (the
    engine logs before its result line). None when there is none. Was
    main.js runList / site-capabilities parsing before P3."""
    for line in reversed((stdout or "").strip().split("\n")):
        line = line.strip()
        if line.startswith(opener):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def failure_text(reply: dict, what: str, timeout_ms: Optional[int] = None) -> str:
    """One message for a failed op, in the wording main.js used before P3
    ("Timed out after 60 seconds", the stderr text, "Python exited with code N")."""
    if reply.get("spawnError"):
        return f"{what} could not start: {reply['spawnError']}"
    if reply.get("timedOut"):
        return f"Timed out after {round(timeout_ms / 1000)} seconds" if timeout_ms else "Timed out"
    tail = (reply.get("stderrTail") or "").strip()
    return tail or f"Python exited with code {reply.get('exitCode')}"
