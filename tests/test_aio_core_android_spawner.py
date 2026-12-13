"""aio_core/hosts/android_spawner.py + engine_child.serve(): the Python halves of
Android's engine processes (plan sync-temp/plans/android-shared-ui.md §17.2-17.3).

The Kotlin between them (EnginePool → EngineService) is replaced by FakePort:
it takes the three write ends as Engines.start does (duplicates them, as the
binder call does), and an "engine" in this process or a real child writes to
them. The pool's own logic is tested in Kotlin (EnginePoolTest.kt); the real
processes need a device.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time

import pytest

from aio_core.hosts.android_spawner import PortSpawner
from aio_core.hosts.proc_engine import DIED_LINE, ProcEngine

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakePort:
    """engine(job, out, err, status, killed) runs on a thread and owns the fds'
    content; they close when it returns: the process is gone."""

    def __init__(self, engine, error=None):
        self.engine, self.error = engine, error
        self.jobs, self.kills, self.events = [], [], {}
        self.aborts, self.aborted = [], threading.Event()

    def engineStart(self, job_id, job, out, err, status):
        if self.error:
            return json.dumps({"error": self.error})
        self.jobs.append(json.loads(job))
        fds = [os.dup(f) for f in (out, err, status)]
        handle = len(self.jobs)
        killed = self.events[handle] = threading.Event()

        def run():
            try:
                self.engine(self.jobs[handle - 1], *fds, killed)
            finally:
                for f in fds:
                    os.close(f)
        threading.Thread(target=run, daemon=True).start()
        return json.dumps({"handle": handle, "pid": 4000 + handle})

    def engineAbort(self, job_id):
        self.aborts.append(job_id)
        self.aborted.set()

    def engineKill(self, handle):
        self.kills.append(handle)
        self.events[handle].set()


def _host(port):
    done, reports, logs = threading.Event(), [], []

    def report(method, params):
        reports.append((method, params))
        if method == "core.runs.exited":
            done.set()
    eng = ProcEngine(spawner=PortSpawner(port), report=report, log=lambda r, line, level: logs.append(line),
                     env=lambda: {"AIO_OUTPUT_DIR": "/lib"})
    eng.request("host.run.start", {"runId": "r", "argv": ["u"], "cwd": "/w"}).result(5)
    return eng, done, reports, logs


def test_a_job_crosses_the_port_and_its_code_comes_back():
    def engine(job, out, err, status, killed):
        os.write(out, b"hello\n")
        os.write(status, b"3")
    port = FakePort(engine)
    _, done, reports, logs = _host(port)
    assert done.wait(5)
    assert port.jobs == [{"kind": "run", "argv": ["--events-jsonl", "u"], "cwd": "/w",
                          "env": {"AIO_OUTPUT_DIR": "/lib"}}]
    assert "hello" in logs
    end = reports[-1][1]
    assert (end["exitCode"], end["signal"], end["spawnError"]) == (3, None, None)


def test_a_kill_is_reported_as_killed_and_a_death_as_died():
    def engine(job, out, err, status, killed):
        killed.wait(10)
    port = FakePort(engine)
    eng, done, reports, _ = _host(port)
    while not port.jobs:
        time.sleep(0.005)
    eng.cancel("r", tell_core=True)
    assert done.wait(5)
    assert port.kills == [1]
    assert [m for m, _ in reports] == ["core.runs.cancelled", "core.runs.exited"]
    assert (reports[-1][1]["exitCode"], reports[-1][1]["signal"]) == (None, "SIGKILL")

    _, done, reports, logs = _host(FakePort(lambda *a: None))  # gone without a code
    assert done.wait(5)
    assert (reports[-1][1]["exitCode"], reports[-1][1]["signal"]) == (None, None)
    assert DIED_LINE in logs


def test_a_stop_during_a_slow_start_aborts_it_and_is_no_error():
    class Slow(FakePort):
        def engineStart(self, *a):
            entered.set()
            assert self.aborted.wait(10)
            return json.dumps({"error": "stopped before it started"})
    entered = threading.Event()
    port = Slow(None)
    eng, done, reports, _ = _host(port)
    assert entered.wait(5)
    eng.cancel("r", tell_core=True)
    assert done.wait(5)
    assert port.aborts == ["r"]
    assert [m for m, _ in reports] == ["core.runs.cancelled", "core.runs.exited"]
    end = reports[-1][1]
    assert (end["exitCode"], end["signal"], end["spawnError"]) == (None, "SIGKILL", None)


def test_the_code_counts_only_once_the_process_is_gone():
    release = threading.Event()

    def engine(job, out, err, status, killed):
        os.write(status, b"0")
        release.wait(10)  # exit hooks still running
    _, done, reports, _ = _host(FakePort(engine))
    assert not done.wait(0.3)
    release.set()
    assert done.wait(5)
    assert reports[-1][1]["exitCode"] == 0


def _open_fds():
    n = 0
    for fd in range(256):
        try:
            os.fstat(fd)
            n += 1
        except OSError:
            pass
    return n


def test_a_refused_start_is_the_spawn_error_and_no_fd_leaks():
    before = _open_fds()
    for _ in range(20):
        _, done, reports, _ = _host(FakePort(None, error="no python"))
        assert done.wait(5)
        assert reports[-1][1]["spawnError"] == "no python"
        _, done, reports, _ = _host(FakePort(lambda j, o, e, s, k: os.write(s, b"0")))
        assert done.wait(5)
    end = time.monotonic() + 5
    while _open_fds() > before and time.monotonic() < end:
        time.sleep(0.02)
    assert _open_fds() <= before


# ── the engine process's half, in a real child ────────────────────────────────

_CHILD = """
import os, sys, types
from aio_core.hosts import engine_child as C
fake = types.ModuleType("fake")
def _run_cli():
    print("args", sys.argv[1:], os.environ.get("AIO_OUTPUT_DIR"))
    print("warn", file=sys.stderr)
    import atexit
    atexit.register(lambda: print("hook", os.path.getsize(sys.argv[1])))
    {body}
fake._run_cli = _run_cli
fake._emit_exit = lambda e: None
C._engine = fake
status = sys.argv[1]
fds = [os.dup(1), os.dup(2), os.open(status, os.O_WRONLY | os.O_CREAT)]
C.serve({job}, *fds)
print("serve returned")
"""


@pytest.mark.parametrize("body,code", [("pass", 0), ("sys.exit(5)", 5), ("raise RuntimeError('x')", 1)])
def test_serve_writes_the_code_before_the_exit_hooks_and_ends_the_process(tmp_path, body, code):
    status = tmp_path / "status"
    job = json.dumps({"argv": [str(status)], "cwd": str(tmp_path / "wd"), "env": {"AIO_OUTPUT_DIR": "L"}})
    src = _CHILD.replace("{body}", body).replace("{job}", repr(job))
    r = subprocess.run([sys.executable, "-c", src, str(status)], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONPATH": REPO})
    assert status.read_text() == str(code)
    assert r.returncode == code, r
    assert " L" in r.stdout and "hook 1" in r.stdout  # the code (1 character) was there when the hook ran
    assert "warn" in r.stderr and "serve returned" not in r.stdout


def test_serve_ends_with_a_code_even_for_a_malformed_job(tmp_path):
    status = tmp_path / "status"
    src = _CHILD.replace("{body}", "pass").replace("{job}", repr("not json"))
    r = subprocess.run([sys.executable, "-c", src, str(status)], capture_output=True, text=True, timeout=60,
                       env={**os.environ, "PYTHONPATH": REPO})
    assert status.read_text() == "1" and r.returncode == 1, r


def test_an_engine_process_gets_its_bridges_before_the_engine_is_imported(monkeypatch, tmp_path):
    """A site handler asks for the browser the moment it is used; one installed
    after the import would be too late for a handler that looks at import."""
    import aio_android
    from aio_core.hosts import engine_child
    order = []
    monkeypatch.setattr(engine_child, "_engine", None)
    monkeypatch.setattr(engine_child, "load_engine", lambda: order.append("engine") or object())
    monkeypatch.setattr(engine_child, "configure_env", lambda d: order.append(("env", d)))
    monkeypatch.setattr(aio_android, "set_image_codec_bridge", lambda b: order.append(("codec", b)) or "snapshot")
    monkeypatch.setattr(aio_android, "set_browser_bridge", lambda b: order.append(("browser", b)))
    assert engine_child.boot_android(str(tmp_path), "C", "B") == "snapshot"
    assert order == [("env", str(tmp_path)), ("codec", "C"), ("browser", "B"), "engine"]
