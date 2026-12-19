"""One engine job in a process of its own: the bootstrap that runs inside an engine process.

Plan sync-temp/plans/android-shared-ui.md §17.2 (D-P5-1: each Android engine
job is its own process, and Stop is a kill, as on desktop). The process runs
exactly ONE job and then ends with os._exit, so no state can leak from one job
into the next: aio-dl.py keeps per-run state in module globals and its site
handlers are singletons, and a fresh process is the only isolation that needs
no engine edit.

What runs it:
- Android: Kotlin `EngineService` (android/.../engine/) in an `:engineN` process
  calls boot_android() while the process is a pre-started spare, then serve()
  with the write ends of the three pipes the main process reads
  (hosts/android_spawner.py): stdout, stderr, and the status pipe the exit
  code goes into. serve() ends the process.
- PC: `python -m aio_core.hosts.engine_child [--prepare mod:fn] [--script path]`
  reads the job as JSON on stdin; fds 1 and 2 are already the host's pipes
  (hosts/subprocess_spawner.py). The process host's PC tests run this way.

A job: {"argv": [...], "cwd": str, "env": {name: value | null}}, built by the
process host (hosts/proc_engine.py `_supervise_async`). argv is aio-dl.py's whole command
line after the script name; a download run's already carries --events-jsonl
(the desktop spawn's argv, runs-host.js), so this module never decides between
a run and an op.

How the engine is entered: `_run_cli()` on the module boot() imported, with
the `__main__` block's `_emit_exit` and CPython's exit-code rules done here.
Not runpy: calling the warm module keeps what the spare paid for (the import of
every site handler) and avoids recompiling the script per job. Nothing in aio-dl.py reads `__name__` after import.
`--script` (PC tests only) runs a stand-in engine script with runpy instead
(tests/js/fake_engine.py, which is written as a script).

Output: fds 1 and 2 are made the job's pipes with dup2, so native writers
(libraries writing to the fd directly) land there too; sys.stdout/sys.stderr
are then rebuilt over those fds, because Chaquopy only redirects the Python
stream objects (to logcat) and aio-dl.py's import-time `reconfigure` keeps
whatever object it found. Unbuffered (write_through), like `python -u`.

Exit: exit_process() runs the atexit hooks (browser teardown:
sites/browser_backend.py, sites/comix.py, sites/mangafire_vrf.py) for at most
EXIT_HOOKS_WAIT_S, then os._exit. Not a normal interpreter exit: CPython's
shutdown joins every non-daemon thread (sites/mangadex.py and sites/comix.py
explain the pools that never end), and on Android the process is not
Python's to end.

Read by: hosts/subprocess_spawner.py (spawns `-m` this), the Kotlin
EngineService (grep engine_child), transport_inproc.py (configure_env, for
the main process). Depends on: aio-dl.py and aio_android.py (both lazily).
Tests: tests/test_aio_core_proc_engine.py, tests/test_aio_core_android_spawner.py.
"""

from __future__ import annotations

import argparse
import atexit
import importlib
import io
import json
import os
import runpy
import sys
import threading
import traceback
from typing import Any, Callable, Optional

# 128 + SIGINT: what a KeyboardInterrupt exit is reported as (CPython on POSIX
# ends by re-raising SIGINT, which a shell reads as 130).
INTERRUPTED_EXIT_CODE = 130
# The atexit hooks close browsers; one stuck in a teardown must not keep a
# finished job's process (and its place in the pool) alive.
EXIT_HOOKS_WAIT_S = 5.0

_engine: Any = None  # the module boot() imported (a spare holds it until its job)


def load_engine() -> Any:
    """aio-dl.py as a module (the dash makes it un-importable by name). Slow:
    it imports the whole site-handler registry."""
    return importlib.import_module("aio-dl")


def configure_env(cache_dir: str) -> None:
    """The environment the engine reads, for a process that has no shell to
    set it. HOME may be "/" on Android, so the cache root is named outright; the
    two browser profile folders are pinned so a solved bot check survives across
    runs. Identical in the main process and every engine process (the series
    ledger's locks and the caches are shared through these paths; HOME and
    TMPDIR are Chaquopy's, the same for the whole app). The library folder
    (AIO_OUTPUT_DIR) is not set here: it comes with each job's env."""
    os.environ["XDG_CACHE_HOME"] = cache_dir
    os.environ.setdefault("AIO_MANGAFIRE_PROFILE_DIR", os.path.join(cache_dir, "mangafire-profile"))
    os.environ.setdefault("AIO_COMIX_PROFILE_DIR", os.path.join(cache_dir, "comix-profile"))
    os.environ.setdefault("NO_COLOR", "1")  # no terminal: ANSI would only litter the log


def boot_android(cache_dir: str, image_codec: Any, browser: Any) -> str:
    """boot() for an Android engine process. image_codec: Kotlin's
    ImageCodecBridge, installed before the engine import (Chaquopy's Pillow may
    have no WebP). browser: Kotlin's BrowserClient; its WebViews are in the main
    process (MangaFire's API reader, Cloudflare checks). Returns the codec
    snapshot for the host's log."""
    codec = ""

    def prepare() -> None:
        nonlocal codec
        configure_env(cache_dir)
        import aio_android
        codec = aio_android.set_image_codec_bridge(image_codec)  # reports failures, never raises
        aio_android.set_browser_bridge(browser)
    boot(prepare)
    return codec


def boot(prepare: Optional[Callable[[], None]] = None) -> Any:
    """Make this process ready for a job: prepare() first (Android installs its
    image-codec bridge and the browser bridge proxy there, before any handler
    import can look for them; a PC test registers a fake site), then import the
    engine. Idempotent. An exception propagates: the process cannot serve a job."""
    global _engine
    if _engine is None:
        if prepare is not None:
            prepare()
        _engine = load_engine()
    return _engine


def run_job(job: Any, out_fd: int = 1, err_fd: int = 2, *, script: Optional[str] = None) -> int:
    """Run one job in this process and return its exit code. job: the dict, or
    its JSON text (Kotlin passes text). out_fd/err_fd: the write ends this job's
    output goes to; they become fds 1 and 2 (and are closed under their old
    numbers). After this returns the process must end (exit_process): the
    engine's globals now belong to this job."""
    if isinstance(job, str):
        job = json.loads(job)
    if not isinstance(job, dict) or not isinstance(job.get("argv"), list):
        raise ValueError("an engine job needs an argv list")
    # First, so a failure below is the job's stderr (on Android the streams
    # before this are logcat, which nobody reads).
    _redirect(out_fd, err_fd)
    try:
        _apply_env(job.get("env"))
        cwd = job.get("cwd")
        if isinstance(cwd, str) and cwd:
            os.makedirs(cwd, exist_ok=True)
            os.chdir(cwd)  # aio-dl resolves tmp_<hid> against the CWD
    except OSError as e:
        print(f"[!] The engine could not enter its working folder: {e}", file=sys.stderr)
        _flush()
        return 1
    argv = [str(a) for a in job["argv"]]
    if script is not None:
        sys.argv = [script, *argv]
        code = _run_script(script)
    else:
        engine = boot()
        sys.argv = [getattr(engine, "__file__", None) or "aio-dl.py", *argv]
        code = _run_engine(engine)
    _flush()
    return code


def serve(job: Any, out_fd: int, err_fd: int, status_fd: int) -> None:
    """An Android engine process's one job, start to end; never returns. The
    exit code is written to status_fd as soon as the job is over, BEFORE the
    exit hooks: a kill during a browser teardown must not turn a finished run
    into a dead one. The reader takes the process as gone at the pipe's EOF,
    which the kernel causes when this process ends."""
    try:
        code = run_job(job, out_fd, err_fd)
    except BaseException as e:  # noqa: BLE001 - a malformed job; the process must still end with a code
        code = _uncaught(e)
    try:
        os.write(status_fd, str(code).encode("ascii"))
    except OSError:  # the main process is gone; so is this one, in a moment
        pass
    exit_process(code)


def exit_process(code: int) -> None:
    """End this process: the atexit hooks (bounded), then os._exit(code)."""
    t = threading.Thread(target=_run_exit_hooks, name="engine-exit-hooks", daemon=True)
    t.start()
    t.join(EXIT_HOOKS_WAIT_S)
    _flush()
    os._exit(code if isinstance(code, int) else 1)


def _run_exit_hooks() -> None:
    try:
        atexit._run_exitfuncs()  # CPython's own shutdown step; hooks' errors are printed, not raised
    except BaseException:  # noqa: BLE001 - the process ends either way
        pass


def _apply_env(env: Any) -> None:
    """{name: value} sets, {name: None} removes. The host sends what a spare
    could not know at boot (the CURRENT library folder, AIO_OUTPUT_DIR)."""
    if not isinstance(env, dict):
        return
    for k, v in env.items():
        if v is None:
            os.environ.pop(str(k), None)
        else:
            os.environ[str(k)] = str(v)


def _redirect(out_fd: int, err_fd: int) -> None:
    for fd, target in ((out_fd, 1), (err_fd, 2)):
        if fd != target:
            os.dup2(fd, target)
            os.close(fd)
    sys.stdout = _text_stream(1)
    sys.stderr = _text_stream(2)


def _text_stream(fd: int) -> io.TextIOWrapper:
    # closefd=False: fds 1 and 2 stay open for native writers and for the
    # exit path's flush whatever happens to this object.
    return io.TextIOWrapper(io.FileIO(fd, "w", closefd=False), encoding="utf-8", errors="replace",
                            write_through=True)


def _flush() -> None:
    for s in (sys.stdout, sys.stderr):
        try:
            s.flush()
        except Exception:  # noqa: BLE001 - a closed pipe: the reader is gone
            pass


def _exit_code(e: SystemExit) -> int:
    """CPython's rule for SystemExit: None → 0, an int as is, anything else is
    printed to stderr and exits 1."""
    if e.code is None or isinstance(e.code, int):
        return e.code or 0
    try:
        print(e.code, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass
    return 1


def _run_engine(engine: Any) -> int:
    """aio-dl.py's `__main__` block (`_run_cli()`, `_emit_exit` on every way out)."""
    try:
        engine._run_cli()
        return 0
    except BaseException as e:  # noqa: BLE001 - every way out is an exit code
        try:
            engine._emit_exit(e)
        except Exception:  # noqa: BLE001 - the terminal record is best-effort
            pass
        return _uncaught(e)


def _run_script(path: str) -> int:
    try:
        runpy.run_path(path, run_name="__main__")
        return 0
    except BaseException as e:  # noqa: BLE001
        return _uncaught(e)


def _uncaught(e: BaseException) -> int:
    if isinstance(e, SystemExit):
        return _exit_code(e)
    if isinstance(e, KeyboardInterrupt):
        return INTERRUPTED_EXIT_CODE
    traceback.print_exception(type(e), e, e.__traceback__, file=sys.stderr)
    return 1


def _resolve(spec: str) -> Callable[[], None]:
    mod, _, fn = spec.partition(":")
    if not mod or not fn:
        raise ValueError(f"--prepare wants module:function, got {spec!r}")
    return getattr(importlib.import_module(mod), fn)


def main(argv: Optional[list] = None) -> None:
    """The PC entry (`python -m aio_core.hosts.engine_child`): the job arrives
    as JSON on stdin, stdout/stderr are already the host's pipes."""
    ap = argparse.ArgumentParser(prog="engine_child")
    ap.add_argument("--prepare", help="module:function to call before the engine import (tests)")
    ap.add_argument("--script", help="run this script instead of aio-dl.py (tests: a stand-in engine)")
    opts = ap.parse_args(argv)
    job = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    # The engine never reads stdin; a closed one is what a desktop run gets
    # (runs-host.js spawns with stdio "ignore").
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    try:
        prepare = _resolve(opts.prepare) if opts.prepare else None
        if opts.script:
            if prepare is not None:
                prepare()
        else:
            boot(prepare)
    except BaseException as e:  # noqa: BLE001 - the host reads this as the job's stderr and exit code
        traceback.print_exception(type(e), e, e.__traceback__, file=sys.stderr)
        _flush()
        os._exit(1)
    exit_process(run_job(job, 1, 2, script=opts.script))


if __name__ == "__main__":
    main()
