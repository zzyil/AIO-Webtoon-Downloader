"""The engine executor for a host whose engine jobs are OS processes (Android).

Plan sync-temp/plans/android-shared-ui.md §17.3 (D-P5-1: each engine job is
its own process; Stop = kill, as desktop's tree-kill). This is a Python port of
the desktop's two hosts, UI-source/electron/core/runs-host.js (download runs)
and core/engine-host.js (engine ops), minus what only Electron needs (a core in
another process to adopt across restarts, the quit dialog's table, owners'
direct kills).

Called directly, not through rpc.Peer: the Peer runs a notify inline under its
send lock, and this module's reports lead to more of those.

It does not start processes itself. A SPAWNER does (the seam):
  spawner.spawn(spec) -> EngineProc       blocking; raises when no process can
                                          be had (reported as spawnError)
      spec = {"jobId", "kind": "run"|"op", "argv", "cwd", "env"}; argv is the
      whole aio-dl.py command line (a run's starts with --events-jsonl)
  spawner.abort(job_id)                    that job was stopped while spawn() is
                                          (about to be) working on it: make it
                                          raise soon. Returns at once; may come
                                          too late, the proc is then killed
  spawner.kill(proc)                       asks for a tree kill, returns at once;
                                          idempotent
  proc.pid                                 int or None
  proc.stdout / proc.stderr                binary streams: read(n) returns what
                                          is there, b"" at EOF
  proc.wait() -> int | None                blocks until the process is GONE;
                                          the code the ENGINE exited with, or
                                          None when it did not exit by itself
                                          (killed by us, or died)
Android: hosts/android_spawner.py (Kotlin's engine processes over the Port);
PC: hosts/subprocess_spawner.py (`python -m aio_core.hosts.engine_child`).

Per job, one supervisor thread: spawn, two reader threads, wait for the exit,
then wait (at most EOF_WAIT_S) for both pipes to reach EOF, then report. A
process that exited while a grandchild still holds a pipe must not hold up its
exit report; text arriving after that is dropped.

Ordering the core relies on (the same three rules as runs-host.js):
- a run's records and log lines before its exit (the core closes its lines
  with a divider when it handles the exit): readers are joined first;
- `core.runs.cancelled` before `core.runs.exited` (QueueModel.exited files a
  run as "cancelled" only if it already knows, queue.py exited): the cancel
  path reports under `_lock` and the exit is reported under it;
- an op's streamed lines before its reply: delivered by the readers, joined
  before the reply.
Everything a reader delivers (log lines, records, op lines) is delivered under
`_lock` too, so nothing lands after its job's exit report. The callbacks only
post (the core's handlers, run_log.add), never call back into this module; an
op's reply Future is resolved after `_lock` is released (its done-callbacks
are the caller's).

Exit reports: the engine's own code when it exited by itself. A process this
host killed (Stop, op timeout) → exitCode None, signal "SIGKILL" (the reply
search.read_result reads as cancelled). A process that died unasked (Android's
low-memory killer, a native crash) → exitCode None, signal None, and the log /
stderr tail says DIED_LINE; it is not reported as cancelled.

Line rules (runs-host.js `_pipe` / `_line`, engine-host.js `_exec` / `_line`):
UTF-8 decoded incrementally (a character split across reads survives), split
on \\r?\\n, the partial last line kept, delivered as a tail line at EOF. On a
run's stdout a line is a record when its FIRST \\x1e is followed by a JSON
object; text before the mark is a log line first. Log text goes through
logfilter.py (download_line / op_line), the node-compared twin of log-filter.js.

Twin check: tests/js/host_scenarios.json is read by this module's tests AND by
tests/js/aio_core_runs_check.js + tests/js/engine_host_check.js, so the two
hosts answer the same scenarios the same way.

Used by: aio_core/transport_inproc.py. Depends on: logfilter.py, jsval.py.
Tests: tests/test_aio_core_proc_engine.py.
"""

from __future__ import annotations

import codecs
import json
import re
import threading
import time
from concurrent.futures import Future
from typing import Any, Callable, Optional

from .. import jsval, logfilter

EVENT_MARK = "\x1e"  # aio-dl.py EVENT_MARK, runs-host.js EVENT_MARK
STDERR_TAIL_CHARS = 64 * 1024  # engine-host.js STDERR_TAIL_BYTES (counted in characters here)
# After the process is gone, how long its pipes may stay open (a grandchild
# that inherited them) before the exit is reported anyway.
EOF_WAIT_S = 2.0
KILLED_SIGNAL = "SIGKILL"
DIED_LINE = "[!] The engine process died unexpectedly (killed by the system or crashed)."
CANCEL_LINE = "Cancelling download..."  # runs-host.js _cancel
_READ_SIZE = 64 * 1024
_LINE_SPLIT = re.compile(r"\r?\n")
# The reply engine-host.js gives, before any field is known.
_BLANK_REPLY = {"exitCode": None, "signal": None, "timedOut": False, "cancelled": False, "spawnError": None,
                "stdout": "", "stderrTail": ""}


class LineSplitter:
    """Bytes in, complete lines out (stream.setEncoding("utf8") + split(/\\r?\\n/))."""

    def __init__(self) -> None:
        self._dec = codecs.getincrementaldecoder("utf-8")("replace")
        self._buf = ""

    def feed(self, data: bytes) -> tuple[str, list[str]]:
        """(the decoded text, the lines it completed)."""
        text = self._dec.decode(data)
        lines = _LINE_SPLIT.split(self._buf + text)
        self._buf = lines.pop()
        return text, lines

    def close(self) -> tuple[str, list[str], Optional[str]]:
        """At EOF: (the last decoded text, lines it completed, the unterminated
        tail line or None). The decoder only ever holds part of one character,
        so in practice the text is "" or U+FFFD and no line completes."""
        text = self._dec.decode(b"", final=True)
        lines = _LINE_SPLIT.split(self._buf + text)
        self._buf = ""
        tail = lines.pop()
        return text, lines, (tail or None)


def parse_record(raw: str) -> tuple[Optional[str], Optional[dict]]:
    """A stdout line of a run → (log text or None, record or None)."""
    i = raw.find(EVENT_MARK)
    if i != -1:
        try:
            rec = json.loads(raw[i + 1:], parse_constant=jsval._reject_constant)  # JSON.parse rules
        except ValueError:
            rec = None
        if isinstance(rec, dict):
            return (raw[:i] if i > 0 else None), rec
    return raw, None


class _Job:
    __slots__ = ("job_id", "kind", "argv", "cwd", "proc", "spawning", "cancel", "why", "closed", "done")

    def __init__(self, job_id: str, kind: str, argv: list, cwd: str):
        self.job_id = job_id
        self.kind = kind  # "run" | "op"
        self.argv = [str(a) for a in argv]
        self.cwd = cwd
        self.proc: Any = None
        self.spawning = False  # the supervisor went on to spawn(); proc is set when it returns
        self.cancel = False  # this host asked for its end (Stop / op cancel / timeout)
        self.why = ""  # an op's: "cancelled" | "timedOut"
        self.closed = False  # exit reported: nothing more is delivered
        self.done = threading.Event()  # the supervisor finished (kill_all waits on it)


class _Run(_Job):
    __slots__ = ("latest",)

    def __init__(self, run_id: str, argv: list, cwd: str):
        super().__init__(run_id, "run", argv, cwd)
        self.latest: dict[str, dict] = {}  # the newest record per batch child (wid)


class _Op(_Job):
    __slots__ = ("op_kind", "stream", "timeout_ms", "fut", "stdout", "stderr_tail", "timer")

    def __init__(self, p: dict, cwd: str):
        super().__init__(p["opId"], "op", p["argv"], cwd)
        self.op_kind = str(p.get("kind") or "")
        self.stream = bool(p.get("stream"))
        t = p.get("timeoutMs")
        self.timeout_ms = t if isinstance(t, (int, float)) and not isinstance(t, bool) and t > 0 else None
        self.fut: Future = Future()
        self.stdout: list[str] = []
        self.stderr_tail = ""
        self.timer: Optional[threading.Timer] = None


class ProcEngine:
    def __init__(self, *, spawner: Any, report: Callable[[str, dict], Any], log: Callable[[str, str, str], None],
                 lines: Optional[Callable[[str, list], None]] = None,
                 work_dir: Optional[Callable[[], str]] = None,
                 env: Optional[Callable[[], dict]] = None,
                 now_ms: Callable[[], int] = lambda: int(time.time() * 1000),
                 eof_wait_s: float = EOF_WAIT_S):
        """report(method, params): the core's handler for a host report
        (core.runs.records / core.runs.cancelled / core.runs.exited); must only
        post. log(run_id, line, level): one filtered log line for the run (the
        core's run_log.add). lines(op_id, [{line, level}]): a stream op's lines
        (core.engine.lines). work_dir(): the folder ops run in (engine-host.js
        workingDir). env(): the environment every job gets on top of the
        engine process's own, read per job (AIO_OUTPUT_DIR is the CURRENT
        library folder: a spare predates a library change)."""
        self._spawner = spawner
        self._report = report
        self._log = log
        self._lines = lines or (lambda op_id, batch: None)
        self._work_dir = work_dir
        self._env = env
        self._now = now_ms
        self._eof_wait_s = eof_wait_s
        self._lock = threading.Lock()
        self._runs: dict[str, _Run] = {}
        self._ops: dict[str, _Op] = {}

    # ── served to the core ──
    def request(self, method: str, params: Any) -> Future:
        """host.run.start / host.run.cancel / host.engine.cancel answer at once;
        host.engine.exec answers when the op's process is gone."""
        fut: Future = Future()
        try:
            p = params if isinstance(params, dict) else {}
            if method == "host.run.start":
                fut.set_result(self._start(p))
            elif method == "host.run.cancel":
                fut.set_result(self.cancel(p.get("runId"), tell_core=False))
            elif method == "host.engine.exec":
                return self._exec(p)
            elif method == "host.engine.cancel":
                fut.set_result(self.cancel_op(p.get("opId"), "cancelled"))
            else:
                raise RuntimeError(f"the engine executor does not serve {method}")
        except Exception as e:  # noqa: BLE001 - becomes the request's error
            fut.set_exception(e)
        return fut

    def _start(self, p: dict) -> dict:
        """Answers at once with {pid: None}: the process is had on the job's
        supervisor thread (an Android spawn may wait for a spare to come up).
        Nothing in the core reads the pid."""
        run_id, argv, cwd = p.get("runId"), p.get("argv"), p.get("cwd")
        if not isinstance(run_id, str) or not isinstance(argv, list) or not isinstance(cwd, str):
            raise ValueError("bad host.run.start params")
        with self._lock:
            if run_id in self._runs:
                proc = self._runs[run_id].proc
                return {"pid": getattr(proc, "pid", None)}
            run = _Run(run_id, argv, cwd)
            self._runs[run_id] = run
            # The command a user could type: without the transport flag (runs-host.js).
            self._log(run_id, "$ " + " ".join(["aio-dl.py", *run.argv]), "info")
        self._supervise_async(run, ["--events-jsonl", *run.argv])
        return {"pid": None}

    def cancel(self, run_id: Any, *, tell_core: bool) -> dict:
        """Stop a run: kill its process. tell_core=True is the user's Stop
        arriving from the host (the page's cancel-download channel, the
        notification): the core hears `core.runs.cancelled` here, before this
        run's exit can be reported. tell_core=False is the core's own request
        (a pause, a core cancel)."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                return {"ok": True, "known": False}
            first = not run.cancel
            if first:
                run.cancel = True
                self._log(run.job_id, CANCEL_LINE, "warning")
            if tell_core:
                self._report("core.runs.cancelled", {"runId": run.job_id})
            proc, spawning = run.proc, run.spawning
        if first:
            self._end(run, proc, spawning)
        return {"ok": True, "known": True}

    def _exec(self, p: dict) -> Future:
        if not isinstance(p.get("opId"), str) or not isinstance(p.get("argv"), list):
            raise ValueError("bad host.engine.exec params")
        if p.get("script") == "metadata":
            # The core edits metadata itself on this host (ops.py inproc_metadata, D-P5-5).
            raise ValueError("metadata ops are not run by the engine executor on this platform")
        cwd = (self._work_dir() if self._work_dir is not None else None) or "."
        op = _Op(p, cwd)
        with self._lock:
            if op.job_id in self._ops:
                raise ValueError(f"engine op {op.job_id} is already running")
            self._ops[op.job_id] = op
            if op.stream:
                # Before the spawn, as engine-host.js logs it (a failed start still shows what was tried).
                self._lines(op.job_id, [{"line": "$ " + " ".join(["aio-dl.py", *op.argv]), "level": "info"}])
            if op.timeout_ms is not None:
                # Counted from the grant, as engine-host.js does (the scheduler
                # calls exec when it grants).
                op.timer = threading.Timer(op.timeout_ms / 1000, self.cancel_op, (op.job_id, "timedOut"))
                op.timer.daemon = True
                op.timer.start()
        self._supervise_async(op, op.argv)
        return op.fut

    def cancel_op(self, op_id: Any, why: str = "cancelled") -> dict:
        """End an op (why: "cancelled" for host.engine.cancel, "timedOut" for
        its timer). Its reply comes when the process is gone."""
        with self._lock:
            op = self._ops.get(op_id)
            if op is None:
                return {"ok": True, "known": False}
            first = not op.cancel
            if first:
                op.cancel = True
                op.why = why
            proc, spawning = op.proc, op.spawning
        if first:
            self._end(op, proc, spawning)
        return {"ok": True, "known": True}

    def _end(self, job: _Job, proc: Any, spawning: bool) -> None:
        """Outside _lock. Without a proc the supervisor finishes the job: it
        sees job.cancel before spawning, when spawn() raises, or when it returns."""
        if proc is not None:
            self._spawner.kill(proc)
        elif spawning:
            self._spawner.abort(job.job_id)

    def live_runs(self) -> list[str]:
        with self._lock:
            return list(self._runs)

    def live_count(self) -> int:
        """Runs and ops whose process (or its start) is not over."""
        with self._lock:
            return len(self._runs) + len(self._ops)

    def kill_all(self, wait_s: float = 5.0) -> None:
        """Kill every live job (only the tests call it: Android never shuts the core down) and wait up to
        wait_s for their exits to be reported. Runs are told to the core as its
        own cancels would be (no `cancelled` report): a kill at shutdown leaves
        the run to resume (queue.py `quitting`)."""
        with self._lock:
            jobs = [*self._runs.values(), *self._ops.values()]
        for job in jobs:
            if job.kind == "run":
                self.cancel(job.job_id, tell_core=False)
            else:
                self.cancel_op(job.job_id)
        end = time.monotonic() + wait_s
        for job in jobs:
            job.done.wait(max(0.0, end - time.monotonic()))

    # ── one job's life (its supervisor thread) ──
    def _supervise_async(self, job: _Job, argv: list) -> None:
        spec = {"jobId": job.job_id, "kind": job.kind, "argv": argv, "cwd": job.cwd,
                "env": dict(self._env() if self._env is not None else {})}
        threading.Thread(target=self._supervise, args=(job, spec), name=f"aio-core-job-{job.job_id}",
                         daemon=True).start()

    def _supervise(self, job: _Job, spec: dict) -> None:
        reply = None
        try:
            with self._lock:
                if job.cancel:  # stopped before it had a process: it never gets one
                    reply = self._finish(job, None, ended_at=self._now())
                    return
                job.spawning = True
            try:
                proc = self._spawner.spawn(spec)
            except BaseException as e:  # noqa: BLE001 - no process: the job's spawnError
                with self._lock:
                    # After a Stop it is not an error: the spawn was aborted, or failed on its own meanwhile.
                    error = None if job.cancel else (str(e) or type(e).__name__)
                    reply = self._finish(job, None, ended_at=self._now(), spawn_error=error)
                return
            with self._lock:
                job.proc = proc
                kill_now = job.cancel
            if kill_now:
                self._spawner.kill(proc)
            readers = [threading.Thread(target=self._read, args=(job, proc.stdout, True),
                                        name=f"aio-core-out-{job.job_id}", daemon=True),
                       threading.Thread(target=self._read, args=(job, proc.stderr, False),
                                        name=f"aio-core-err-{job.job_id}", daemon=True)]
            for r in readers:
                r.start()
            code = proc.wait()
            ended_at = self._now()
            deadline = time.monotonic() + self._eof_wait_s
            for r in readers:
                r.join(max(0.0, deadline - time.monotonic()))
            with self._lock:
                reply = self._finish(job, code, ended_at=ended_at)
            if not any(r.is_alive() for r in readers):
                for s in (proc.stdout, proc.stderr):
                    try:
                        s.close()
                    except Exception:  # noqa: BLE001
                        pass
        except BaseException as e:  # noqa: BLE001 - a job must always end with a report
            with self._lock:
                proc = job.proc
                reply = self._finish(job, None, ended_at=self._now(), spawn_error=f"process host error: {e}")
            if proc is not None:
                self._spawner.kill(proc)  # nobody reads it any more
        finally:
            if reply is not None:
                # Outside _lock: a done-callback may call back into this host.
                # The op's lines were all delivered before (readers joined).
                reply[0].set_result(reply[1])
            job.done.set()

    def _finish(self, job: _Job, code: Optional[int], *, ended_at: int,
                spawn_error: Optional[str] = None) -> Optional[tuple]:
        """Under _lock: the job's one exit report, or for an op its reply as
        (future, value) for the caller to resolve once the lock is released."""
        if job.closed:
            return None
        job.closed = True
        signal_name = None
        died = False
        if spawn_error is None and code is None:
            if job.cancel:
                signal_name = KILLED_SIGNAL
            else:
                died = True
        if isinstance(job, _Run):
            del self._runs[job.job_id]
            if died:
                self._log(job.job_id, DIED_LINE, "error")
            self._report("core.runs.exited", {
                "runId": job.job_id, "exitCode": -1 if spawn_error is not None else code, "signal": signal_name,
                "spawnError": spawn_error, "endedAt": ended_at, "final": list(job.latest.values())})
            return None
        assert isinstance(job, _Op)
        del self._ops[job.job_id]
        if job.timer is not None:
            job.timer.cancel()
        tail = job.stderr_tail
        if died:
            tail = (tail + ("" if not tail or tail.endswith("\n") else "\n") + DIED_LINE + "\n")[-STDERR_TAIL_CHARS:]
            if job.stream:
                self._lines(job.job_id, [{"line": DIED_LINE, "level": "error"}])
        return job.fut, {**_BLANK_REPLY, "exitCode": code, "signal": signal_name,
                         "timedOut": job.why == "timedOut", "cancelled": job.why == "cancelled",
                         "spawnError": spawn_error, "stdout": "".join(job.stdout), "stderrTail": tail}

    # ── output (reader threads) ──
    def _read(self, job: _Job, stream: Any, is_stdout: bool) -> None:
        splitter = LineSplitter()
        while True:
            try:
                data = stream.read(_READ_SIZE)
            except (OSError, ValueError):  # closed under us: treat as EOF
                data = b""
            if not data:
                break
            text, lines = splitter.feed(data)
            self._deliver(job, is_stdout, text, lines, None)
        text, lines, tail = splitter.close()
        self._deliver(job, is_stdout, text, lines, tail)

    def _deliver(self, job: _Job, is_stdout: bool, text: str, lines: list, tail: Optional[str]) -> None:
        with self._lock:
            if job.closed:
                return
            if isinstance(job, _Run):
                self._run_output(job, is_stdout, lines, tail)
            else:
                self._op_output(job, is_stdout, text, lines, tail)

    def _run_output(self, run: _Run, is_stdout: bool, lines: list, tail: Optional[str]) -> None:
        records = []
        todo = [(raw, False) for raw in lines] + ([(tail, True)] if tail is not None else [])
        for raw, is_tail in todo:
            if is_stdout:
                text, rec = parse_record(raw)
                if rec is not None:
                    records.append(rec)
                if text is None:
                    continue
                raw = text
            out = logfilter.download_line(raw, is_tail)
            if out is not None:
                self._log(run.job_id, out[0], out[1])
        if records:
            for rec in records:
                wid = str(rec.get("wid") or "")
                prev = run.latest.get(wid)
                if prev is None or _seq(rec) > _seq(prev):
                    run.latest[wid] = rec
            # One report per read, never coalesced: QueueModel reads more than
            # the cumulative state off some events (ui_meta on `series`).
            self._report("core.runs.records", {"runId": run.job_id, "records": records})

    def _op_output(self, op: _Op, is_stdout: bool, text: str, lines: list, tail: Optional[str]) -> None:
        if is_stdout:
            if text:
                op.stdout.append(text)
            return
        if text:
            op.stderr_tail = (op.stderr_tail + text)[-STDERR_TAIL_CHARS:]
        if not op.stream:
            return
        batch = []
        for raw in lines + ([tail] if tail is not None else []):
            out = logfilter.op_line(raw, op.op_kind)
            if out is not None:
                batch.append({"line": out[0], "level": out[1]})
        if batch:
            self._lines(op.job_id, batch)


def _seq(rec: dict) -> float:
    s = rec.get("seq")
    return s if isinstance(s, (int, float)) and not isinstance(s, bool) else 0
