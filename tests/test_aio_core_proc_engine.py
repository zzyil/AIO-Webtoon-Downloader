"""aio_core/hosts/proc_engine.py: the process host (Android's engine executor from P5).

Plan sync-temp/plans/android-shared-ui.md §17.3 and §17.7 (the PC part of P5's
exit criteria). Three layers:

1. A scripted spawner (FakeSpawner: real os.pipe()s, exits and kills under the
   test's control), so every way a job can end and every moment a Stop can land
   is reached on purpose: records and log lines from the pipes (a record mark
   mid-line, a character split across reads, CRLF, tail lines), killed vs
   died-unasked vs exited, spawn failure, a pipe left open after the exit, the
   op reply shape, and `cancelled` always before `exited` under 300 random Stops.
2. Real processes (hosts/subprocess_spawner.py → engine_child.py `--script`
   tests/js/fake_engine.py): the shared scenario table
   (tests/js/host_scenarios.json, which the desktop hosts answer in
   tests/js/aio_core_runs_check.js + tests/js/engine_host_check.js), a download
   and a search live at once, random Stops on live processes.
3. The REAL aio-dl.py through engine_child against a local fake site
   (tests/engine_fake_site.py): killed mid-chapter, resumed, finished chapters kept.
"""

from __future__ import annotations

import io
import json
import os
import random
import threading
import time
import zipfile
from concurrent.futures import Future
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aio_core.hosts import proc_engine as P
from aio_core.hosts.subprocess_spawner import SubprocessSpawner

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FAKE = os.path.join(REPO, "tests", "js", "fake_engine.py")
TABLE = json.load(open(os.path.join(REPO, "tests", "js", "host_scenarios.json"), encoding="utf-8"))


# ── 1. scripted processes ─────────────────────────────────────────────────────

class FakeProc:
    """An engine process the test drives: write to its pipes, end it."""

    def __init__(self, pid: int):
        self.pid = pid
        r_out, self._w_out = os.pipe()
        r_err, self._w_err = os.pipe()
        self.stdout = os.fdopen(r_out, "rb", buffering=0)
        self.stderr = os.fdopen(r_err, "rb", buffering=0)
        self._exit = threading.Event()
        self._code = None
        self.killed = False
        self._wlock = threading.Lock()  # a write racing the kill's close must not hit a closed fd

    def out(self, data):
        self._write("_w_out", data)

    def err(self, data):
        self._write("_w_err", data)

    def _write(self, name, data):
        with self._wlock:
            fd = getattr(self, name)
            if fd is not None:  # a dead process writes nothing
                os.write(fd, data if isinstance(data, bytes) else data.encode("utf-8"))

    def close_pipes(self):
        with self._wlock:
            for name in ("_w_out", "_w_err"):
                fd = getattr(self, name)
                if fd is not None:
                    setattr(self, name, None)
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    def exit(self, code, *, close=True):
        """The process ends with `code` (None: died without one)."""
        if close:
            self.close_pipes()
        self._code = code
        self._exit.set()

    def wait(self):
        self._exit.wait()
        return self._code


class FakeSpawner:
    def __init__(self, *, fail=None, gate=None):
        self.procs: list[FakeProc] = []
        self.specs: list[dict] = []
        self.spawned = threading.Condition()
        self.kills: list[int] = []
        self._fail = fail
        self._gate = gate  # an Event spawn() waits on (a slow Android spare)

    def spawn(self, spec):
        if self._gate is not None:
            self._gate.wait(5)
        if self._fail:
            raise RuntimeError(self._fail)
        with self.spawned:
            proc = FakeProc(1000 + len(self.procs))
            self.procs.append(proc)
            self.specs.append(spec)
            self.spawned.notify_all()
        return proc

    def abort(self, job_id):
        """Always too late here: spawn() still returns a process the host must kill.
        (The abort that works: tests/test_aio_core_android_spawner.py.)"""

    def kill(self, proc):
        self.kills.append(proc.pid)
        if not proc.killed:
            proc.killed = True
            proc.exit(None)

    def wait_spawned(self, n=1, timeout=5):
        with self.spawned:
            assert self.spawned.wait_for(lambda: len(self.procs) >= n, timeout), "never spawned"
        return self.procs[n - 1]


class Core:
    """The host's callbacks, recorded in one arrival-ordered list."""

    def __init__(self):
        self.events: list[tuple] = []
        self.cv = threading.Condition()

    def _add(self, ev):
        with self.cv:
            self.events.append(ev)
            self.cv.notify_all()

    def report(self, method, params):
        self._add(("report", method, params))

    def log(self, run_id, line, level):
        self._add(("log", run_id, line, level))

    def lines(self, op_id, batch):
        self._add(("lines", op_id, batch))

    def wait(self, pred, timeout=10):
        with self.cv:
            assert self.cv.wait_for(lambda: pred(self.events), timeout), self.events[-20:]

    def exited(self, run_id):
        return next((e[2] for e in self.events if e[:2] == ("report", "core.runs.exited")
                     and e[2]["runId"] == run_id), None)

    def logs(self, run_id):
        return [(e[2], e[3]) for e in self.events if e[0] == "log" and e[1] == run_id]

    def records(self, run_id):
        return [r for e in self.events if e[:2] == ("report", "core.runs.records") and e[2]["runId"] == run_id
                for r in e[2]["records"]]


def make(spawner=None, **kw):
    core = Core()
    spawner = spawner or FakeSpawner()
    eng = P.ProcEngine(spawner=spawner, report=core.report, log=core.log, lines=core.lines,
                       work_dir=lambda: os.getcwd(), env=lambda: {"AIO_OUTPUT_DIR": "/lib"}, **kw)
    return eng, spawner, core


def start(eng, run_id="r1", argv=("u",)):
    return eng.request("host.run.start", {"runId": run_id, "argv": list(argv), "cwd": os.getcwd()}).result(5)


def rec(seq, ev, wid=None):
    r = {"seq": seq, "ev": ev, "state": {"n": seq}}
    if wid:
        r["wid"] = wid
    return "\x1e" + json.dumps(r) + "\n"


def test_line_splitter_utf8_crlf_and_tail():
    sp = P.LineSplitter()
    word = "한국어".encode("utf-8")
    t1, l1 = sp.feed(b"a\r\nb" + word[:4])  # a character cut in two
    t2, l2 = sp.feed(word[4:] + b"\nlast")
    assert l1 == ["a"] and l2 == ["b한국어"] and t1 + t2 == "a\r\nb한국어\nlast"
    assert sp.close() == ("", [], "last")
    sp = P.LineSplitter()
    sp.feed(b"x\xe2\x82")  # a truncated character at EOF becomes U+FFFD
    assert sp.close() == ("�", [], "x�")


def test_parse_record():
    assert P.parse_record('pre\x1e{"seq": 1}') == ("pre", {"seq": 1})
    assert P.parse_record('\x1e{"seq": 1}') == (None, {"seq": 1})
    assert P.parse_record("\x1e[1, 2]") == ("\x1e[1, 2]", None)  # an object only (runs-host.js too)
    assert P.parse_record("\x1enot json") == ("\x1enot json", None)
    assert P.parse_record('\x1e{"a": NaN}') == ('\x1e{"a": NaN}', None)  # JSON.parse rules


def test_run_records_logs_and_exit():
    eng, sp, core = make()
    assert start(eng, argv=["http://x", "--format", "cbz"]) == {"pid": None}
    proc = sp.wait_spawned()
    spec = sp.specs[0]
    assert spec["argv"] == ["--events-jsonl", "http://x", "--format", "cbz"] and spec["kind"] == "run"
    assert spec["env"] == {"AIO_OUTPUT_DIR": "/lib"} and spec["jobId"] == "r1"
    proc.out("hello\r\n" + "glued" + rec(1, {"kind": "series", "title": "T"}))
    proc.out(rec(2, {"kind": "x"}, wid="w1") + rec(3, {"kind": "y"}, wid="w1"))
    proc.err("\x1b[33mWarning:\x1b[0m slow\n   \n")
    proc.out("\x1e[1]\n")  # not a record: a log line
    proc.err("tail without newline")
    proc.out("   ")  # a whitespace-only tail: dropped (runs-host.js)
    proc.exit(0)
    core.wait(lambda ev: core.exited("r1"))
    logs = core.logs("r1")
    assert logs[0] == ("$ aio-dl.py http://x --format cbz", "info")  # without the transport flag
    assert ("hello", "info") in logs and ("glued", "info") in logs and ("Warning: slow", "warning") in logs
    assert ("   ", "verbose") in logs  # a whitespace-only full line is kept (download_line)
    assert ("\x1e[1]", "info") in logs and ("tail without newline", "info") in logs
    assert not any(line == "   " and lvl != "verbose" for line, lvl in logs)
    assert [r["seq"] for r in core.records("r1")] == [1, 2, 3]
    ex = core.exited("r1")
    assert ex["exitCode"] == 0 and ex["signal"] is None and ex["spawnError"] is None
    assert sorted(r["seq"] for r in ex["final"]) == [1, 3]  # the newest per batch child
    assert core.events[-1][1] == "core.runs.exited"  # nothing after the exit
    assert eng.live_runs() == []


def test_stop_kills_and_reports_sigkill_after_cancelled():
    eng, sp, core = make()
    start(eng)
    proc = sp.wait_spawned()
    proc.out(rec(1, {"kind": "series"}))
    core.wait(lambda ev: core.records("r1"))
    assert eng.cancel("r1", tell_core=True) == {"ok": True, "known": True}
    assert eng.cancel("r1", tell_core=False) == {"ok": True, "known": True}  # second: no second kill
    core.wait(lambda ev: core.exited("r1"))
    assert sp.kills == [proc.pid]
    ex = core.exited("r1")
    assert ex["exitCode"] is None and ex["signal"] == "SIGKILL"
    names = [e[1] if e[0] == "report" else e[2] for e in core.events]
    assert names.index("core.runs.cancelled") < names.index("core.runs.exited")
    assert names.count(P.CANCEL_LINE) == 1
    assert eng.cancel("r1", tell_core=True) == {"ok": True, "known": False}  # gone


def test_stop_during_a_slow_spawn_kills_once_the_process_exists():
    gate = threading.Event()
    eng, sp, core = make(FakeSpawner(gate=gate))
    start(eng)
    eng.cancel("r1", tell_core=True)
    gate.set()
    core.wait(lambda ev: core.exited("r1"))
    ex = core.exited("r1")
    assert ex["signal"] == "SIGKILL"
    assert sp.kills == [p.pid for p in sp.procs]  # whatever was spawned was killed


def test_died_unasked_is_not_cancelled():
    eng, sp, core = make()
    start(eng)
    sp.wait_spawned().exit(None)  # the low-memory killer, a native crash
    core.wait(lambda ev: core.exited("r1"))
    ex = core.exited("r1")
    assert ex["exitCode"] is None and ex["signal"] is None
    assert (P.DIED_LINE, "error") in core.logs("r1")
    assert not any(e[1] == "core.runs.cancelled" for e in core.events if e[0] == "report")


def test_spawn_failure_is_a_spawn_error():
    eng, sp, core = make(FakeSpawner(fail="no engine slot"))
    start(eng)
    core.wait(lambda ev: core.exited("r1"))
    ex = core.exited("r1")
    assert ex["exitCode"] == -1 and ex["spawnError"] == "no engine slot"


def test_exit_does_not_wait_for_a_pipe_a_grandchild_holds():
    eng, sp, core = make(eof_wait_s=0.3)
    start(eng)
    proc = sp.wait_spawned()
    proc.out("before\n")
    t0 = time.monotonic()
    proc.exit(0, close=False)  # exited; its pipes are still open elsewhere
    core.wait(lambda ev: core.exited("r1"))
    assert 0.25 <= time.monotonic() - t0 < 3
    proc.out("after the exit\n")
    time.sleep(0.2)
    proc.close_pipes()
    time.sleep(0.1)
    assert ("before", "info") in core.logs("r1")
    assert ("after the exit", "info") not in core.logs("r1")
    assert core.events[-1][1] == "core.runs.exited"


def test_duplicate_start_and_bad_params():
    eng, sp, core = make()
    start(eng)
    sp.wait_spawned()
    assert start(eng) == {"pid": 1000}
    time.sleep(0.1)
    assert len(sp.procs) == 1
    with pytest.raises(ValueError):
        eng.request("host.run.start", {"runId": "r2", "argv": "x", "cwd": "."}).result(5)
    with pytest.raises(RuntimeError):
        eng.request("host.nope", {}).result(5)
    eng.kill_all(5)
    assert eng.live_count() == 0


def test_cancelled_always_precedes_exited_under_random_stops():
    """300 runs, each ending by itself at a random moment while a Stop (the
    user's, tell_core=True) lands at another random moment: whenever the core
    hears `cancelled`, it hears it before `exited`, and nothing follows `exited`."""
    rnd = random.Random(7)
    eng, sp, core = make()
    for i in range(300):
        rid = f"r{i}"
        start(eng, rid)
        proc = sp.wait_spawned(i + 1)
        stop_at, end_at = rnd.random() * 0.004, rnd.random() * 0.004
        t = threading.Timer(stop_at, eng.cancel, (rid,), {"tell_core": True})
        e = threading.Timer(end_at, lambda p=proc: (p.out(rec(1, {"kind": "series"})), p.exit(0)))
        t.start()
        e.start()
    core.wait(lambda ev: all(core.exited(f"r{i}") for i in range(300)), timeout=60)
    time.sleep(0.05)  # a late Stop for an already-ended run must report nothing
    for i in range(300):
        rid = f"r{i}"
        mine = [e for e in core.events if (e[0] == "report" and e[2].get("runId") == rid)
                or (e[0] == "log" and e[1] == rid)]
        kinds = [e[1] if e[0] == "report" else "log" for e in mine]
        assert kinds.count("core.runs.exited") == 1 and kinds[-1] == "core.runs.exited", kinds


def _exec(eng, op_id, **p):
    return eng.request("host.engine.exec", {"opId": op_id, **p})


def test_op_reply_lines_before_it_and_the_stderr_tail():
    eng, sp, core = make()
    fut = _exec(eng, "o1", kind="search", argv=["--search", "q"], stream=True)
    proc = sp.wait_spawned()
    assert sp.specs[0]["argv"] == ["--search", "q"] and sp.specs[0]["kind"] == "op"
    proc.out('{"candidates": ')
    proc.out("[]}\r\n")
    proc.err("[*] --auto-pick selected x\n" + "e" * (P.STDERR_TAIL_CHARS + 10) + "\nlast")
    proc.exit(0)
    reply = fut.result(5)
    assert reply["exitCode"] == 0 and reply["signal"] is None and not reply["cancelled"] and not reply["timedOut"]
    assert reply["stdout"] == '{"candidates": []}\r\n'  # raw, joined
    assert len(reply["stderrTail"]) == P.STDERR_TAIL_CHARS and reply["stderrTail"].endswith("\nlast")
    batches = [e[2] for e in core.events if e[0] == "lines"]
    flat = [x for b in batches for x in b]
    assert flat[0] == {"line": "$ aio-dl.py --search q", "level": "info"}
    assert {"line": "[*] --auto-pick selected x", "level": "success"} in flat
    assert flat[-1] == {"line": "last", "level": "info"}  # the tail line too, before the reply


def test_op_not_streamed_sends_no_lines():
    eng, sp, core = make()
    fut = _exec(eng, "o1", kind="caps", argv=["--site-capabilities"])
    proc = sp.wait_spawned()
    proc.err("noise\n")
    proc.exit(0)
    assert fut.result(5)["stderrTail"] == "noise\n"
    assert not [e for e in core.events if e[0] == "lines"]


def test_op_cancel_timeout_died_and_spawn_error():
    eng, sp, core = make()
    fut = _exec(eng, "c", kind="search", argv=["x"], stream=True)
    sp.wait_spawned()
    assert eng.request("host.engine.cancel", {"opId": "c"}).result(5) == {"ok": True, "known": True}
    r = fut.result(5)
    assert r["cancelled"] and not r["timedOut"] and r["exitCode"] is None and r["signal"] == "SIGKILL"

    fut = _exec(eng, "t", kind="list", argv=["x"], timeoutMs=150)
    sp.wait_spawned(2)
    r = fut.result(5)
    assert r["timedOut"] and not r["cancelled"] and r["signal"] == "SIGKILL"

    fut = _exec(eng, "d", kind="search", argv=["x"], stream=True)
    sp.wait_spawned(3).exit(None)
    r = fut.result(5)
    assert r["exitCode"] is None and r["signal"] is None and not r["cancelled"]
    assert P.DIED_LINE in r["stderrTail"]
    assert {"line": P.DIED_LINE, "level": "error"} in [x for e in core.events if e[0] == "lines" and e[1] == "d"
                                                       for x in e[2]]

    eng2, _, _ = make(FakeSpawner(fail="python failed to start"))
    r = _exec(eng2, "s", kind="search", argv=["x"]).result(5)
    assert r["spawnError"] == "python failed to start" and r["exitCode"] is None


def test_op_refusals():
    eng, sp, core = make()
    with pytest.raises(ValueError, match="metadata"):
        _exec(eng, "m", kind="metadata", script="metadata", argv=["read"]).result(5)
    _exec(eng, "o", kind="search", argv=["x"])
    with pytest.raises(ValueError, match="already running"):
        _exec(eng, "o", kind="search", argv=["x"]).result(5)
    assert eng.request("host.engine.cancel", {"opId": "nobody"}).result(5) == {"ok": True, "known": False}
    eng.kill_all(5)


def test_kill_all_ends_runs_and_ops():
    eng, sp, core = make()
    start(eng, "r1")
    fut = _exec(eng, "o1", kind="search", argv=["x"])
    sp.wait_spawned(2)
    eng.kill_all(5)
    assert eng.live_count() == 0 and fut.result(1)["cancelled"]
    assert core.exited("r1")["signal"] == "SIGKILL"
    assert not any(e[1] == "core.runs.cancelled" for e in core.events if e[0] == "report")


# ── 2. real processes: engine_child + the stand-in engine ─────────────────────

def _fake_spawner():
    return SubprocessSpawner(script=FAKE, env={"AIO_TEST_REPO": REPO})


def _judge_op(sc, reply, lines):
    """Twin of tests/js/engine_host_check.js judge()."""
    bad = []
    for k, v in sc["reply"].items():
        if reply[k] != v:
            bad.append(f"reply.{k}={reply[k]!r}")
    for s in sc.get("stdoutIncludes", []):
        if s not in reply["stdout"]:
            bad.append(f"stdout lacks {s}")
    for s in sc.get("stderrTailIncludes", []):
        if s not in reply["stderrTail"]:
            bad.append(f"stderrTail lacks {s}")
    at = 0
    for want in sc.get("linesInclude", []):
        i = next((j for j in range(at, len(lines)) if lines[j] == want), -1)
        if i == -1:
            bad.append(f"line missing (in order): {want}")
        else:
            at = i + 1
    for s in sc.get("linesExclude", []):
        if any(x["line"] == s for x in lines):
            bad.append(f"line streamed: {s}")
    if sc.get("noLines") and lines:
        bad.append(f"{len(lines)} lines streamed")
    if sc["params"].get("stream") and not (lines and lines[0]["line"].startswith("$ ") and lines[0]["level"] == "info"):
        bad.append("first line is not the command line")
    return bad


@pytest.mark.parametrize("sc", TABLE["ops"], ids=[s["name"] for s in TABLE["ops"]])
def test_shared_ops(sc, tmp_path):
    eng, _, core = make(_fake_spawner())
    eng._work_dir = lambda: str(tmp_path)
    fut = _exec(eng, "op1", **sc["params"])
    if sc.get("cancelAfterMs"):
        threading.Timer(sc["cancelAfterMs"] / 1000, eng.cancel_op, ("op1",)).start()
    reply = fut.result(30)
    lines = [x for e in core.events if e[0] == "lines" and e[1] == "op1" for x in e[2]]
    assert _judge_op(sc, reply, lines) == [], (reply["stderrTail"][-2000:], lines)


class CoreHarness:
    """The REAL core (desktop capacities: runs and ops never wait for each
    other) with this host as its executor, as transport_inproc.py wires it."""

    def __init__(self, tmp, spawner):
        from aio_core.service import CoreService
        self.events: list[tuple[str, dict]] = []
        self.cv = threading.Condition()
        work = str(tmp / "work")
        os.makedirs(work, exist_ok=True)
        self.engine = P.ProcEngine(
            spawner=spawner, report=lambda m, p: self.service.methods[m](p),
            log=lambda rid, line, level: self.service.downloads.run_log.add(rid, line, level),
            lines=lambda op, batch: self.service.methods["core.engine.lines"]({"opId": op, "lines": batch}),
            work_dir=lambda: self.service.downloads.working_dir())
        self.service = CoreService(str(tmp / "data"), self._notify, self.engine.request, capacity=None)
        self.call("core.runs.adopt", {"hostSession": "t", "quitting": False, "live": [], "finished": [],
                                      "paths": {"workingDirDefault": work}})

    def _notify(self, method, params):
        with self.cv:
            self.events.append((method, params))
            self.cv.notify_all()

    def call(self, method, params=None):
        v = self.service.methods[method](params or {})
        return v.result(30) if isinstance(v, Future) else v

    def wait(self, pred, timeout=30):
        with self.cv:
            got = self.cv.wait_for(lambda: pred(), timeout)
        assert got, self.events[-10:]
        return got

    def complete(self, did):
        return next((p for m, p in self.events if m == "runs.complete" and p.get("downloadId") == did), None)

    def progress(self, did):
        return [p["progress"] for m, p in self.events if m == "runs.progress" and p.get("downloadId") == did]

    def log(self, did):
        return [p for m, p in self.events if m == "runs.log" and p.get("downloadId") == did]

    def close(self):
        self.engine.kill_all(5)
        self.call("core.shutdown")


def test_shared_runs(tmp_path):
    h = CoreHarness(tmp_path, _fake_spawner())
    try:
        for sc in TABLE["runs"]:
            r = h.call("core.queue.enqueue", {"url": sc["url"], "args": {}})
            did = r["downloadId"]
            if sc.get("stopWhen"):
                h.wait(lambda: any(all((pr.get(k) or 0) >= v for k, v in sc["stopWhen"].items())
                                   for pr in h.progress(did)))
                h.engine.cancel(did, tell_core=True)
            c = h.wait(lambda: h.complete(did))
            res = c["result"]
            assert {k: res.get(k) for k in sc["result"]} == sc["result"], (sc["name"], res)
            sent = h.log(did)
            lines = [p["line"] for p in sent]
            assert all(x in lines for x in sc["logIncludes"]), (sc["name"], lines)
            assert lines[0].startswith("$ ") and sc["url"] in lines[0] and "--events-jsonl" not in lines[0]
            assert not any("\x1e" in x for x in lines)
            assert sent[-1]["level"] == "divider" and sent[-1]["status"] == sc["divider"], sent[-1]
            assert h.service.history.list()[0]["status"] == sc["result"]["status"]
    finally:
        h.close()


def test_a_download_and_a_search_at_once(tmp_path):
    """Two engine processes live together (§17.7): the core starts a download,
    the search runs beside it in its own process; each ends on its own."""
    h = CoreHarness(tmp_path, _fake_spawner())
    try:
        did = h.call("core.queue.enqueue", {"url": "fake://slow/hX", "args": {}})["downloadId"]
        h.wait(lambda: any((pr.get("processedChapters") or 0) >= 1 for pr in h.progress(did)))
        fut = h.engine.request("host.engine.exec", {"opId": "s1", "kind": "search", "argv": ["--search", "slow"],
                                                    "stream": True})
        def procs():
            return [j.proc for j in [*h.engine._runs.values(), *h.engine._ops.values()]]
        deadline = time.monotonic() + 10
        while not (len(procs()) == 2 and all(procs())) and time.monotonic() < deadline:
            time.sleep(0.02)
        procs = procs()
        assert len(procs) == 2
        assert all(p is not None and p._popen.poll() is None for p in procs) and procs[0].pid != procs[1].pid
        before = len(h.progress(did))
        reply = fut.result(30)  # the search finishes while the download goes on
        assert reply["exitCode"] == 0 and json.loads(reply["stdout"])["candidates"]
        assert len(h.progress(did)) > before and did in h.engine.live_runs()
        h.engine.cancel(did, tell_core=True)
        assert h.wait(lambda: h.complete(did))["result"]["status"] == "cancelled"
    finally:
        h.close()


def test_random_stops_on_live_processes(tmp_path):
    """Real processes Stopped at random moments, from before the spawn to after
    the end: every run ends exactly once, cancelled-before-exited."""
    rnd = random.Random(11)
    eng, _, core = make(_fake_spawner())
    n = 12
    for i in range(n):
        eng.request("host.run.start", {"runId": f"r{i}", "argv": [f"fake://ok/2/h{i}"],
                                       "cwd": str(tmp_path)}).result(5)
        threading.Timer(rnd.random() * 1.5, eng.cancel, (f"r{i}",), {"tell_core": True}).start()
    core.wait(lambda ev: all(core.exited(f"r{i}") for i in range(n)), timeout=60)
    time.sleep(1.6)  # every Stop has landed
    for i in range(n):
        rid = f"r{i}"
        kinds = [e[1] for e in core.events if e[0] == "report" and e[2].get("runId") == rid]
        assert kinds.count("core.runs.exited") == 1 and kinds[-1] == "core.runs.exited", kinds
        ex = core.exited(rid)
        assert (ex["exitCode"], ex["signal"]) in ((0, None), (None, "SIGKILL")), ex
        if ex["signal"] == "SIGKILL":
            assert "core.runs.cancelled" in kinds


@pytest.mark.parametrize("body,code,out,err", [
    ("import os, sys\nos.write(1, b'native\\n')\nprint('py', os.environ.get('AIO_X'), "
     "os.environ.get('AIO_GONE'), os.path.basename(os.getcwd()))", 0, "native", "py 1 None wd"),
    ("import sys\nsys.exit('a message')", 1, None, "a message"),
    ("import sys\nsys.exit(7)", 7, None, None),
    ("raise RuntimeError('boom')", 1, None, "RuntimeError: boom"),
    ("raise KeyboardInterrupt", 130, None, None),
])
def test_engine_child_exit_codes_env_and_streams(tmp_path, monkeypatch, body, code, out, err):
    """engine_child's own rules, through a real process: CPython's exit codes,
    the job's env (set and removed), its cwd, and fd-level writers captured."""
    script = tmp_path / "job.py"
    script.write_text(body, encoding="utf-8")
    monkeypatch.setenv("AIO_GONE", "set in the parent")
    eng, _, core = make(SubprocessSpawner(script=str(script)))
    eng._work_dir = lambda: str(tmp_path / "wd")
    eng._env = lambda: {"AIO_X": "1", "AIO_GONE": None}
    r = _exec(eng, "o", kind="caps", argv=[]).result(30)
    assert r["exitCode"] == code and r["spawnError"] is None, r
    if out:
        assert out in r["stdout"] and (err or "") in r["stdout"] + r["stderrTail"], r
    elif err:
        assert err in r["stderrTail"], r


# ── 3. the real engine through engine_child, killed mid-chapter and resumed ───

def _png(seed):
    from PIL import Image
    rnd = random.Random(seed)
    im = Image.new("RGB", (240, 320))
    im.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256)) for _ in range(240 * 320)])
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


class _Site(BaseHTTPRequestHandler):
    pages: dict = {}
    hits: list = []
    delay = 0.2
    slow_prefix = ""  # pages under it take SLOW_S (where the test Stops the run)
    SLOW_S = 4.0

    def do_GET(self):  # noqa: N802
        self.hits.append(self.path)
        body = self.pages.get(self.path)
        if body is None:
            self.send_error(404)
            return
        time.sleep(self.SLOW_S if self.slow_prefix and self.path.startswith(self.slow_prefix) else self.delay)
        self.send_response(200)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(body)))
        try:
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # the Stopped engine's sockets

    def log_message(self, *a):
        pass


@pytest.mark.parametrize("fmt,flags,text", [
    ("cbz", [], False),
    # Page layout + raw pages: the resume names neither, and must still build
    # this book without fetching chapter 1 again.
    ("epub", ["--epub-layout", "page", "--no-processing"], False),
    # A book with prose is always reflowable (build_epub), so it can't show the layout.
    ("epub", ["--no-processing", "--keep-chapters"], True),
    ("none", [], True),
])
def test_real_engine_killed_mid_chapter_resumes(tmp_path, fmt, flags, text):
    from aio_core.argv import build_resume_argv
    from tests import engine_fake_site as F
    _Site.pages = {f"/img/{c}/{p}.png": _png(c * 100 + p) for c in range(1, F.CHAPTERS + 1)
                   for p in range(1, F.PAGES + 1)}
    _Site.hits = []
    _Site.slow_prefix = "/img/2/"  # chapter 2 is still downloading when the Stop lands
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    work, out, home = tmp_path / "work", tmp_path / "out", tmp_path / "home"
    for d in (work, out, home):
        d.mkdir()
    env = {"AIO_FAKE_SITE": base, "HOME": str(home), "USERPROFILE": str(home), "NO_COLOR": "1"}
    marker = ".download_complete" if "--no-processing" in flags else ".processed_complete"
    if text:
        env["AIO_FAKE_TEXT"] = "1"
    argv = [f"{base}/series/local", "--format", fmt, *flags, "--chapters", "1-3", "--output-dir", str(out),
            "--metadata-source", "none", "--image-prefetch-depth", "0"]
    try:
        eng, _, core = make(SubprocessSpawner(prepare="tests.engine_fake_site:install"))
        eng._env = lambda: env
        eng.request("host.run.start", {"runId": "k1", "argv": argv, "cwd": str(work)}).result(5)
        # Stop once chapter 2 is under way (its pages are being fetched).
        core.wait(lambda ev: any(r["ev"].get("kind") == "chapter_start" and str(r["ev"].get("chapter")) == "2"
                                 for r in core.records("k1")) or core.exited("k1"), timeout=120)
        assert not core.exited("k1"), core.logs("k1")[-30:]
        deadline = time.monotonic() + 30  # server-side state: polled (core.wait re-checks only on host events)
        while not any(h.startswith("/img/2/") for h in _Site.hits) and time.monotonic() < deadline:
            time.sleep(0.02)
        eng.cancel("k1", tell_core=True)
        core.wait(lambda ev: core.exited("k1"), timeout=30)
        assert core.exited("k1")["signal"] == "SIGKILL"
        tmp_dirs = [d for d in os.listdir(work) if d.startswith("tmp_")]
        assert len(tmp_dirs) == 1
        tdir = work / tmp_dirs[0]
        json.load(open(tdir / "run_params.json", encoding="utf-8"))  # intact after the kill
        assert (tdir / "ch_1" / marker).exists()
        assert not (tdir / "ch_2" / marker).exists()
        first_book = out / F.TITLE / f"{F.TITLE} Ch 1.{fmt}"
        built_at = first_book.stat().st_mtime_ns if "--keep-chapters" in flags else None

        _Site.slow_prefix = ""
        hits_before = len(_Site.hits)
        resume = argv if fmt == "cbz" else build_resume_argv(
            url=argv[0], tmp_dir=str(tdir), kind="chapter", fmt=None, epub_layout=None, settings={})
        eng.request("host.run.start", {"runId": "k2", "argv": resume, "cwd": str(work)}).result(5)
        core.wait(lambda ev: core.exited("k2"), timeout=180)
        lines = [line for line, _ in core.logs("k2")]
        assert core.exited("k2")["exitCode"] == 0, lines[-40:]
        assert "  Parameters match. Resuming download." in lines, lines[:20]
        assert any(x.startswith("Chapter 1 (already processed") for x in lines), lines
        assert not [h for h in _Site.hits[hits_before:] if h.startswith("/img/1/")]  # chapter 1 kept
        assert not [d for d in os.listdir(work) if d.startswith("tmp_")]  # cleaned after success
        # Each page came once from the server across both runs, but for the
        # chapter the Stop landed in.
        assert all(_Site.hits.count(f"/img/{c}/{p}.png") == 1 for c in (1, 3) for p in range(1, F.PAGES + 1))
        ledger = json.load(open(out / F.TITLE / ".aio_series.json", encoding="utf-8"))
        assert ledger["chapters_downloaded"] == ["1", "2", "3"]
        if fmt == "none":
            for c in "123":
                names = sorted(os.listdir(out / F.TITLE / "images" / f"Chapter_{c}"))
                assert names == [f"{c}.txt"] + [f"{c}_{p:04d}.png" for p in range(1, F.PAGES + 1)]
            return
        with zipfile.ZipFile(out / F.TITLE / f"{F.TITLE}.{fmt}") as z:
            assert z.testzip() is None
            pages = [n for n in z.namelist() if n.lower().endswith((".png", ".jpg", ".jpeg", ".webp"))]
            if fmt == "epub":
                # The collected chapter 1 reads in the order it was made in.
                spine = z.read("EPUB/nav.xhtml").decode("utf-8")
                assert spine.count("<li>") == F.CHAPTERS
                assert bool([n for n in z.namelist() if "_text_" in n]) == text
                assert z.read("EPUB/images/img_0.png") == _Site.pages["/img/1/1.png"]
                if built_at is not None:
                    assert first_book.stat().st_mtime_ns == built_at  # not built again
                if "page" in flags:
                    assert b'rendition:flow">paginated' in z.read("EPUB/content.opf")
        assert len(pages) == F.CHAPTERS * F.PAGES
        assert not [n for n in os.listdir(out / F.TITLE) if n.startswith(".tmp_")]
    finally:
        server.shutdown()
