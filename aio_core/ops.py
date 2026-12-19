"""Long renderer operations, and the first engine users (site capabilities,
comix sign-in, metadata read/update).

A long operation (contract `long=True`) is never a pending call (plan §15.2):
the core method validates, answers `{accepted: true}` at once, and the result
arrives later as the `ops.done {opId, ok, result|error}` event, which the
generated adapter (aio-api.gen.js coreLong) turns back into the promise the
renderer always had. `ok:false` rejects that promise with `error`; an
operation whose old IPC handler RESOLVED a failure shape (site capabilities
{ok:false, error}, comix login {ok:false, reason}) still resolves it, so the
renderer is unchanged.

Each operation is one engine op (aio_core/engine.py) run by the host
(electron/core/engine-host.js); this module builds its argv and reads its
reply. Results are parsed here, once.

A metadata update takes the library's folder lease for the file's series folder
(aio_core/library/writes.py's rule: refused while a download writes there, and
no download starts there while it runs): an edit copies the whole book, so
without it the copy could replace a book the download had just extended. The
lease is given back BEFORE ops.done, because the renderer edits a series' files
one after another and asks for the next on that answer. A read takes none (the
archive is only opened).

Metadata on Android (`inproc_metadata`; plan §17.9 D-P5-5): an
engine process per edit would cost a Python start (seconds) for a rewrite that
never touches the engine, so the core calls
metadata_editor.read_metadata / update_metadata itself, on its own thread
(`aio-core-meta`), with the same results and the same ops.done answers.
Accepted: a native crash inside Pillow or pypdf takes the app down,
where desktop loses one child process.

Read by: aio_core/service.py. Depends on: engine.py, library/root.py,
library/writes.py (lease wording), metadata_editor.py (Android, lazily), and a
`downloads` object with acquire_lease/release_lease (aio_core/downloads.py).
"""

from __future__ import annotations

import json
import os
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional

from novels.job import VERSION as JOB_VERSION
from novels.sources.registry import is_novel_link

from .engine import Engine, Op, failure_text, last_json_line
from .library import update_check as U
from .library.root import library_file, library_root

CAPS_TIMEOUT_MS = 60_000
# The engine waits 300 s for the sign-in (sites/comix.py open_login_window);
# the extra 30 s lets it close the browser and exit before the tree kill.
LOGIN_TIMEOUT_MS = 330_000
# A read is quick; a hung one would otherwise keep the metadata dialog busy
# forever. Updates get no timeout: killing a rewrite gains nothing, and the
# rewrite replaces the file atomically anyway (metadata_editor).
METADATA_READ_TIMEOUT_MS = 120_000


class LongOps:
    """The ops.done side of long methods."""

    def __init__(self, notify: Callable[[str, Any], None]):
        self._notify = notify

    @staticmethod
    def op_id(p: dict) -> str:
        oid = p.get("opId")
        if not isinstance(oid, str) or not oid:
            raise ValueError("opId must be a non-empty string")
        return oid

    def ok(self, op_id: str, result: Any) -> None:
        self._notify("ops.done", {"opId": op_id, "ok": True, "result": result})

    def fail(self, op_id: str, error: str) -> None:
        self._notify("ops.done", {"opId": op_id, "ok": False, "error": error})


_META_BUSY_TEXT = ("The metadata reader is still busy with an earlier file that stopped responding; "
                   "try again later or restart the app.")


class EngineOps:
    def __init__(self, engine: Engine, notify: Callable[[str, Any], None], working_dir: Callable[[], str],
                 downloads: Any, inproc_metadata: bool = False,
                 prepare_images: Callable[[], None] = lambda: None):
        """downloads: the Downloads actor; its folder leases guard an update.
        inproc_metadata: edit metadata in this interpreter (module header).
        prepare_images: called before every update (service.py makes it run once:
        Android installs its image codec there, for a picked cover in a format its
        Pillow lacks: CoreHost.kt prepareImages)."""
        self._prepare_images = prepare_images
        self._engine = engine
        self._downloads = downloads
        self._meta_pool = (ThreadPoolExecutor(max_workers=1, thread_name_prefix="aio-core-meta")
                           if inproc_metadata else None)
        # True while the metadata thread runs a call that outlived its timeout:
        # new calls fail at once instead of queueing behind it forever.
        self._meta_overdue = False
        # The answer functions of calls submitted but not started (_meta_inproc).
        self._meta_waiting: list = []
        self._meta_lock = threading.Lock()  # guards both, and each call's started/finished
        self._notify = notify
        self._long = LongOps(notify)
        self._working_dir = working_dir
        # Site capabilities: one engine run per core session; callers that
        # arrive while it runs wait for the same answer. A failure is not
        # cached (the next ask retries), as main.js did.
        self._caps_lock = threading.Lock()
        self._caps: Optional[list] = None
        self._caps_waiters: Optional[list[str]] = None
        self._preview_lock = threading.Lock()
        self._preview: Optional[str] = None  # the running preview's engine op

    def methods(self) -> dict[str, Callable[[dict], Any]]:
        return {
            "core.engine.lines": self._lines,
            "core.sites.capabilities": self._caps_start,
            "core.comix.login": self._login_start,
            "core.novel.preview": self._preview_start,
            "core.novel.cancelPreview": self._preview_cancel,
            "core.metadata.read": self._meta_read,
            "core.metadata.update": self._meta_update,
        }

    def _lines(self, p: dict) -> None:
        self._engine.lines(p)

    # ── site capabilities ──
    def _caps_start(self, p: dict) -> dict:
        op_id = LongOps.op_id(p)
        with self._caps_lock:
            if self._caps is not None:
                self._long.ok(op_id, {"ok": True, "sites": self._caps})
                return {"accepted": True}
            if self._caps_waiters is not None:
                self._caps_waiters.append(op_id)
                return {"accepted": True}
            self._caps_waiters = [op_id]
        self._engine.submit(Op(op_id=self._engine.new_id("caps"), lane="interactive", kind="caps",
                               owner="caps", argv=["--site-capabilities"], timeout_ms=CAPS_TIMEOUT_MS,
                               on_done=self._caps_done))
        return {"accepted": True}

    def _caps_done(self, reply: dict) -> None:
        sites = last_json_line(reply.get("stdout", ""), "[") if reply.get("exitCode") == 0 else None
        with self._caps_lock:
            waiters, self._caps_waiters = self._caps_waiters or [], None
            if isinstance(sites, list):
                self._caps = sites
        if isinstance(sites, list):
            result = {"ok": True, "sites": sites}
        elif reply.get("spawnError") or reply.get("timedOut"):
            result = {"ok": False, "error": failure_text(reply, "site-capabilities", CAPS_TIMEOUT_MS)}
        else:
            # main.js's wording (the code is null after a kill).
            code = reply.get("exitCode")
            result = {"ok": False, "error": f"site-capabilities exited {'null' if code is None else code}"}
        for oid in waiters:
            self._long.ok(oid, result)

    # ── a novel's chapter list for the dialogs ──
    def _preview_start(self, p: dict) -> dict:
        """One at a time: a newer one ends the older, whose dialog is gone or asks for
        another translation. Resolves {ok:true, novel:true, listing} (novels/run.py
        list_json), {ok:true, novel:false} for a comic's link, or {ok:false, error, message}."""
        op_id = LongOps.op_id(p)
        url, folder, edition = p.get("url"), p.get("folderPath"), p.get("edition")
        if not isinstance(url, str) or not is_novel_link(url):
            raise ValueError("not a link that can lead to a novel")
        argv = ["--list-chapters", "--novel-job", json.dumps(
            {"v": JOB_VERSION, "edition": edition, **({"accept_list": True} if p.get("acceptShorter") is True else {})})]
        if isinstance(folder, str) and folder:
            argv += ["--series-dir", folder]

        def done(reply: dict) -> None:
            if reply.get("cancelled"):
                return self._long.ok(op_id, {"ok": False, "error": "cancelled", "message": "cancelled"})
            known = U.listing_needs_check(reply)
            why = U.run_error(reply, U.NOVEL_LIST_TIMEOUT_MS)
            if known or why:
                known = known or {"error": "check_failed", "message": why}
                return self._long.ok(op_id, {"ok": False, **known})
            listing = U.parse_listing(reply.get("stdout") or "")
            if not isinstance(listing, dict):
                return self._long.ok(op_id, {"ok": False, "error": "check_failed", "message": "The site's answer could not be read."})
            novel = listing.get("kind") == "novel"
            self._long.ok(op_id, {"ok": True, "novel": novel, **({"listing": listing} if novel else {})})
        op = Op(op_id=self._engine.new_id("preview"), lane="interactive", kind="list", owner="preview",
                argv=[*argv, url], timeout_ms=U.NOVEL_LIST_TIMEOUT_MS, on_done=done)
        with self._preview_lock:
            # All in one: the older one must be submitted before it can be cancelled.
            before, self._preview = self._preview, op.op_id
            if before:
                self._engine.cancel(before)
            self._engine.submit(op)
        return {"accepted": True}

    def _preview_cancel(self, p: dict) -> dict:
        with self._preview_lock:
            before, self._preview = self._preview, None
        if before:
            self._engine.cancel(before)
        return {"ok": True}

    # ── comix.to sign-in ──
    def _login_start(self, p: dict) -> dict:
        op_id = LongOps.op_id(p)

        def done(reply: dict) -> None:
            code = reply.get("exitCode")
            if code == 0:
                self._long.ok(op_id, {"ok": True, "reason": ""})
            elif reply.get("cancelled"):
                self._long.ok(op_id, {"ok": False, "reason": "cancelled"})
            elif reply.get("spawnError") or reply.get("timedOut"):
                self._long.ok(op_id, {"ok": False, "reason": failure_text(reply, "comix sign-in", LOGIN_TIMEOUT_MS)})
            else:
                tail = (reply.get("stderrTail") or "").strip()
                self._long.ok(op_id, {"ok": False, "reason": tail or f"exited with {code}"})

        self._engine.submit(Op(op_id=self._engine.new_id("login"), lane="login", kind="login", owner="login",
                               argv=["--comix-login"], timeout_ms=LOGIN_TIMEOUT_MS, on_done=done))
        return {"accepted": True}

    # ── metadata (metadata_cli.py, its own process: a pypdf/PIL crash must not take the core down) ──
    def _guard(self, p: dict) -> str:
        return library_file(library_root(self._working_dir()), p.get("filePath"))

    def _meta_read(self, p: dict) -> dict:
        op_id = LongOps.op_id(p)
        path = self._guard(p)
        if self._meta_pool is not None:
            self._meta_inproc(op_id, lambda: _meta_lib().read_metadata(path), METADATA_READ_TIMEOUT_MS)
            return {"accepted": True}

        def done(reply: dict) -> None:
            err = _meta_error(reply, METADATA_READ_TIMEOUT_MS)
            if err:
                self._long.fail(op_id, err)
                return
            try:
                self._long.ok(op_id, json.loads(reply.get("stdout") or "{}"))
            except ValueError as e:
                self._long.fail(op_id, f"Invalid metadata JSON: {e}")

        self._engine.submit(Op(op_id=self._engine.new_id("meta"), lane="interactive", kind="metadata",
                               owner="metadata", script="metadata", argv=["read", path],
                               timeout_ms=METADATA_READ_TIMEOUT_MS, on_done=done))
        return {"accepted": True}

    def _meta_update(self, p: dict) -> dict:
        op_id = LongOps.op_id(p)
        path = self._guard(p)
        data = p.get("data") or {}
        if not isinstance(data, dict):
            raise ValueError("data must be an object")
        cover = p.get("coverPath")
        if cover is not None and not (isinstance(cover, str) and os.path.isfile(cover)):
            # Picked with the OS file dialog, so it may live anywhere; it is only read.
            raise ValueError(f"no such cover file: {cover}")
        if self._meta_pool is not None:
            self._meta_inproc(op_id, lambda: self._meta_update_leased(path, data, cover), None,
                              changed=True)
            return {"accepted": True}
        argv = ["update", path, *(["--cover-path", cover] if cover else [])]
        try:
            lease = self._lease(path)
        except _FolderBusy as e:
            self._long.fail(op_id, str(e))
            return {"accepted": True}

        def done(reply: dict) -> None:
            self._downloads.release_lease(lease)
            err = _meta_error(reply, None)
            # Even a failed rewrite may have replaced the file; re-plan either way.
            self._notify("library.changed", {"reason": "metadata"})
            if err:
                self._long.fail(op_id, err)
                return
            try:
                self._long.ok(op_id, json.loads(reply.get("stdout") or "{}"))
            except ValueError as e:
                self._long.fail(op_id, f"Invalid metadata JSON: {e}")

        self._engine.submit(Op(op_id=self._engine.new_id("meta"), lane="interactive", kind="metadata",
                               owner="metadata", script="metadata", argv=argv,
                               stdin=json.dumps(data, ensure_ascii=False), on_done=done))
        return {"accepted": True}


    # ── metadata in this interpreter (module header) ──
    def _meta_inproc(self, op_id: str, work: Callable[[], Any], timeout_ms: Optional[int],
                     changed: bool = False) -> None:
        """Run *work* on the metadata thread and answer ops.done once: with its
        result (through JSON, as the CLI's stdout was), its error, or, past
        timeout_ms from the SUBMIT, the CLI path's timeout text (a call that
        already started is left to finish; one still waiting is skipped).

        One thread serves every call, and nothing can kill a call stuck inside
        it (desktop kills a stuck CLI). So when a RUNNING call outlives its
        timeout, it is marked overdue: every call already waiting behind it is
        failed at once, and new calls are refused, until it returns. A call
        without a timeout (an update) that hangs marks nothing; the reads
        behind it still end by their own timers."""
        answered = threading.Lock()  # acquired by whoever answers; never released
        call = {"started": False, "finished": False}

        def answer(ok: bool, value: Any) -> None:
            if not answered.acquire(blocking=False):
                return
            if ok:
                self._long.ok(op_id, value)
            else:
                self._long.fail(op_id, value)

        with self._meta_lock:
            refused = self._meta_overdue
            if not refused:
                self._meta_waiting.append(answer)
        if refused:
            answer(False, _META_BUSY_TEXT)
            return

        def on_timeout() -> None:
            with self._meta_lock:
                if call["finished"]:  # the timer lost the race with the call's end
                    return
                stuck: list = []
                if call["started"]:
                    self._meta_overdue = True
                    stuck, self._meta_waiting = self._meta_waiting, []
            answer(False, failure_text({"timedOut": True}, "metadata_cli", timeout_ms))
            for waiting_answer in stuck:
                waiting_answer(False, _META_BUSY_TEXT)

        timer = None
        if timeout_ms:
            timer = threading.Timer(timeout_ms / 1000, on_timeout)
            timer.daemon = True
            timer.start()

        def job() -> None:
            with self._meta_lock:
                if answer in self._meta_waiting:
                    self._meta_waiting.remove(answer)
                if answered.locked():  # timed out or failed while it waited: never run it
                    call["finished"] = True
                    skip = True
                else:
                    call["started"] = True
                    skip = False
            if skip:
                if timer is not None:
                    timer.cancel()
                return
            try:
                try:
                    result = json.loads(json.dumps(work(), ensure_ascii=False))
                except _FolderBusy as e:
                    answer(False, str(e))
                except Exception as e:  # noqa: BLE001 - the dialog shows it, as it showed the CLI's stderr
                    answer(False, "".join(traceback.format_exception_only(type(e), e)).strip())
                else:
                    answer(True, result)
            finally:
                if timer is not None:
                    timer.cancel()
                with self._meta_lock:
                    call["finished"] = True
                    self._meta_overdue = False
                if changed:
                    # Even a failed rewrite may have replaced the file; re-plan either way.
                    self._notify("library.changed", {"reason": "metadata"})
        self._meta_pool.submit(job)

    def _lease(self, path: str) -> str:
        """The folder lease for editing the book at *path*; _FolderBusy when refused."""
        from .library.writes import _busy_text, _ledger_url  # noqa: PLC0415 - the library writer's own rule
        folder = os.path.dirname(path)
        lease = self._downloads.acquire_lease([folder], [_ledger_url(folder)], "editing metadata")
        if not lease.get("ok"):
            raise _FolderBusy(_busy_text(lease))
        return lease["lease"]

    def _meta_update_leased(self, path: str, data: dict, cover: Optional[str]) -> dict:
        lease = self._lease(path)
        try:
            self._prepare_images()
            _meta_lib().update_metadata(path, data, cover)
        finally:
            self._downloads.release_lease(lease)
        return {"ok": True}  # metadata_cli.py's answer to an update


class _FolderBusy(Exception):
    """A download or a library write holds the file's folder: the message is the user's."""


def _meta_lib() -> Any:
    """metadata_editor, imported when first used (Pillow and pypdf are slow to load)."""
    import metadata_editor  # noqa: PLC0415
    return metadata_editor


def _meta_error(reply: dict, timeout_ms: Optional[int]) -> Optional[str]:
    """The rejection text main.js's metadata handlers used before P3: the tool's stderr, else its exit code."""
    if reply.get("spawnError") or reply.get("timedOut"):
        return failure_text(reply, "metadata_cli", timeout_ms)
    if reply.get("cancelled"):
        return "cancelled"
    code = reply.get("exitCode")
    if code != 0:
        return (reply.get("stderrTail") or "") or f"metadata_cli exited with {code}"
    return None
