"""The Android spawner for hosts/proc_engine.py: an engine job in an `:engineN` process.

Plan sync-temp/plans/android-shared-ui.md §17.2-17.3. The seam's contract is in
proc_engine.py's header; this is its Android side, running in the MAIN process:

  PortSpawner.spawn ── port.engineStart(job, outW, errW, statusW) ──▶ Kotlin Engines / EnginePool
        │                                                                │ binder: IEngine.run(job, 3 fds)
        │ reads the three read ends                                       ▼
        └◀──────────── pipes ──────────── EngineService → engine_child.serve() in `:engineN`

Three pipes, all made here: stdout, stderr and STATUS. The engine writes its
exit code as text into the status pipe when its job is done, and the kernel
closes the pipe when the process is gone. So wait() is "read to EOF": a number
then EOF = it exited by itself with that code; EOF alone = it was killed or
died. Not a binder callback for the code: that arrives on another thread than
the process's death notice, in either order, and a lost race would report a
finished run as a crash.

Ownership of the fds: this module closes all six ends it made. The write ends
are closed as soon as engineStart returns (Kotlin sends duplicates), otherwise
EOF would never come; stdout/stderr read ends are closed by proc_engine once
its readers are done, the status read end by wait().

port: an object with
  engineStart(jobId, jobJson, outFd, errFd, statusFd) -> JSON text
      {"handle": int, "pid": int} or {"error": str}; blocks until an engine
      process has taken the job
  engineAbort(jobId)   makes a pending (or about to come) engineStart of that
                       job give up; returns at once
  engineKill(handle)   returns at once; unknown or finished handles are ignored
In the app: com.aio.downloader.engine.Engines (grep engineStart).

Used by: aio_core/transport_inproc.py. Depends on: nothing Android-specific.
Tests: tests/test_aio_core_android_spawner.py.
"""

from __future__ import annotations

import io
import json
import os
from typing import Any, Optional


class PortProc:
    """One engine process, as proc_engine.py wants it."""

    def __init__(self, handle: int, pid: Optional[int], out_r: int, err_r: int, status_r: int):
        self.handle = handle
        self.pid = pid
        # Raw (unbuffered): read(n) returns what is there instead of waiting for n bytes.
        self.stdout = io.FileIO(out_r, "r")
        self.stderr = io.FileIO(err_r, "r")
        self._status = io.FileIO(status_r, "r")

    def wait(self) -> Optional[int]:
        data = b""
        try:
            while True:
                chunk = self._status.read(64)
                if not chunk:
                    break
                data += chunk
        finally:
            self._status.close()
        try:
            return int(data)
        except ValueError:  # nothing written, or cut short: it did not finish by itself
            return None


class PortSpawner:
    def __init__(self, port: Any):
        self._port = port

    def spawn(self, spec: dict) -> PortProc:
        # kind is for Kotlin (ServiceLauncher: a download may ask the user more), the rest for engine_child.
        job = json.dumps({k: spec[k] for k in ("kind", "argv", "cwd", "env")})
        reads: list[int] = []
        writes: list[int] = []
        try:
            for _ in range(3):
                r, w = os.pipe()  # not inheritable: a child of any process can't hold the status pipe open
                reads.append(r)
                writes.append(w)
            answer = json.loads(str(self._port.engineStart(spec["jobId"], job, *writes)))
            if "handle" not in answer:
                raise RuntimeError(answer.get("error") or "no engine process could be started")
            proc = PortProc(int(answer["handle"]), answer.get("pid"), *reads)
            reads = []  # owned by proc now
            return proc
        finally:
            for fd in writes + reads:
                os.close(fd)

    def abort(self, job_id: str) -> None:
        self._port.engineAbort(job_id)

    def kill(self, proc: PortProc) -> None:
        self._port.engineKill(proc.handle)
