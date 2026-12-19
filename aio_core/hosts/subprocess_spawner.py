"""The PC spawner for the process host: an engine process is a `subprocess.Popen`.

hosts/proc_engine.py runs engine jobs through a spawner seam (its header lists
the contract). Android's spawner (android_spawner.py) asks Kotlin for an `:engineN` process;
this one starts `python -u -m aio_core.hosts.engine_child` so the whole
Android path minus Kotlin (host → spawn → engine_child bootstrap → aio-dl.py →
pipes → kill) runs and is tested on a PC (plan
sync-temp/plans/android-shared-ui.md §17.3, §17.7). The desktop app does NOT
use it: Electron's runs-host.js / engine-host.js spawn aio-dl.py themselves (D-3).

Kill: the whole tree, as UI-source/electron/proc-kill.js does (Playwright's
Chromium is a grandchild): `taskkill /t /f` on Windows, the process group
(start_new_session) elsewhere. wait() reports None for a process this spawner
killed, whatever code the OS gave it (taskkill leaves 1), so the host can tell
"stopped" from "exited 1"; a negative POSIX return code (killed by a signal
nobody here sent) is None too: no exit code of its own.

Read by: tests/test_aio_core_proc_engine.py. Depends on: engine_child.py.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
from typing import Any, Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_WIN = sys.platform == "win32"


class PopenProc:
    """One live engine process (proc_engine's EngineProc contract)."""

    def __init__(self, popen: subprocess.Popen):
        self._popen = popen
        self.pid: Optional[int] = popen.pid
        self.stdout = popen.stdout  # unbuffered FileIO: read(n) returns what is there, b"" at EOF
        self.stderr = popen.stderr
        self.killed = False
        self._lock = threading.Lock()

    def wait(self) -> Optional[int]:
        rc = self._popen.wait()
        with self._lock:
            killed = self.killed
        return None if killed or rc < 0 else rc


class SubprocessSpawner:
    def __init__(self, *, python: str = sys.executable, prepare: Optional[str] = None,
                 script: Optional[str] = None, env: Optional[dict] = None, repo: str = REPO_ROOT):
        """prepare: "module:function" engine_child calls before the engine
        import (tests register a fake site). script: run this stand-in engine
        script instead of aio-dl.py (tests/js/fake_engine.py). env: added to
        every process's environment (under the job's own env)."""
        self._python = python
        self._prepare = prepare
        self._script = script
        self._env = dict(env or {})
        self._repo = repo

    def command(self) -> list:
        cmd = [self._python, "-u", "-m", "aio_core.hosts.engine_child"]
        if self._prepare:
            cmd += ["--prepare", self._prepare]
        if self._script:
            cmd += ["--script", self._script]
        return cmd

    def spawn(self, spec: dict) -> PopenProc:
        cwd = spec.get("cwd") or os.getcwd()
        os.makedirs(cwd, exist_ok=True)
        # The job's own env rides in the job, applied by engine_child as on
        # Android (a spare's environment predates its job); only what the
        # interpreter needs before it runs is set here.
        env = {**os.environ, **self._env}
        path = env.get("PYTHONPATH")
        env["PYTHONPATH"] = self._repo + (os.pathsep + path if path else "")
        env["PYTHONUNBUFFERED"] = "1"
        kw: dict[str, Any] = {}
        if _WIN:
            kw["creationflags"] = subprocess.CREATE_NO_WINDOW
        else:
            kw["start_new_session"] = True  # its own process group: killpg reaches Chromium too
        popen = subprocess.Popen(self.command(), cwd=cwd, env=env, stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0, **kw)
        try:
            job = {"argv": spec["argv"], "cwd": cwd, "env": spec.get("env") or {}}
            popen.stdin.write(json.dumps(job).encode("utf-8"))
            popen.stdin.close()
        except OSError:
            pass  # it died before reading its job: wait() and stderr tell the host
        return PopenProc(popen)

    def abort(self, job_id: str) -> None:
        """Nothing to cut short: Popen returns at once, and the host kills the proc."""

    def kill(self, proc: PopenProc) -> None:
        """Tree kill, without waiting for it (the host's wait() sees the end)."""
        with proc._lock:
            # Already ended by itself: its own exit code stands (marking it
            # killed would report a finished job as stopped).
            if proc.killed or proc._popen.poll() is not None:
                return
            proc.killed = True
        try:
            if _WIN:
                subprocess.Popen(["taskkill", "/pid", str(proc.pid), "/t", "/f"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc._popen.kill()
            except OSError:
                pass
