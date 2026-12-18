"""Binds contract.CORE_METHODS to the stores. Transport-agnostic: the desktop
entry (transport_fd.py) and the Android one (transport_inproc.py) both build a CoreService and
hand `methods` to an rpc.Peer.

Every method takes the params object and returns a JSON-able value or raises;
rpc.Peer turns a raise into a JSON-RPC error, so a failed write is never
reported as success (closes ledger "save-settings always ok").
"""

from __future__ import annotations

import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Callable, Optional

from . import PROTOCOL_VERSION, contract
from .downloads import INLINE_METHODS, Downloads
from .engine import Engine
from .library.service import Library
from .ops import EngineOps
from .search import Search
from .store.history import HistoryStore
from .store.queue_snapshot import QueueSnapshotStore
from .store.settings import SettingsStore
from .updates import Updates


def _once(fn: Optional[Callable[[], Any]]) -> Callable[[], None]:
    """*fn* on the first call only; a second thread waits until that call is done."""
    lock, left = threading.Lock(), [fn] if fn is not None else []

    def call() -> None:
        with lock:
            if left:
                left.pop()()
    return call


class CoreService:
    # Run on rpc.Peer's reader thread so they reach their actor in wire order:
    # the downloads actor's host reports, and an engine op's streamed lines,
    # which must precede its exec reply (resolved on that same thread).
    # Settings saves: two patches of one key must land in the order they were sent.
    inline = INLINE_METHODS | {"core.engine.lines", "core.settings.save"}

    def __init__(self, data_dir: str, notify: Callable[[str, Any], None],
                 request: Optional[Callable[[str, Any], Future]] = None, capacity: Optional[int] = None,
                 op_capacity: Optional[int] = None, inproc_metadata: bool = False,
                 prepare_images: Optional[Callable[[], Any]] = None, platform: str = "desktop"):
        """data_dir: desktop `<userData>` (same folder the Electron app always
        used); Android its filesDir. notify: sends a core event. request:
        sends a core→host call (host.run.*) and returns its Future. capacity:
        how many download runs may be live at once (None = unlimited; Android 1).
        op_capacity: the same bound for engine ops, apart from it (Android 2;
        engine.py). inproc_metadata: edit archive metadata in this interpreter
        instead of as an engine op (Android, where a process per edit would cost
        a Python start; ops.py); prepare_images is called once before this
        interpreter first opens a picture (a metadata edit or a cover from an
        archive), for a host whose Pillow lacks formats. platform: which row of contract.CAPABILITIES and
        settings_schema.PLATFORM_DEFAULTS this core serves ("desktop" |
        "android")."""
        self._notify = notify
        self.platform = platform
        self.settings = SettingsStore(data_dir, platform)
        self._saver = ThreadPoolExecutor(1, thread_name_prefix="aio-core-settings")
        self.history = HistoryStore(data_dir)
        self.queue = QueueSnapshotStore(data_dir)
        self.engine = Engine(request or _no_host, capacity=op_capacity)
        self.downloads = Downloads(settings=self.settings, history=self.history, queue_store=self.queue,
                                   notify=notify, request=request or _no_host, capacity=capacity,
                                   batch_urls=contract.CAPABILITIES[platform]["batchUrls"],
                                   modernize=contract.CAPABILITIES[platform]["modernize"])
        images = _once(prepare_images)
        self.engine_ops = EngineOps(self.engine, notify, self.downloads.working_dir,
                                    downloads=self.downloads, inproc_metadata=inproc_metadata,
                                    prepare_images=images)
        self.library = Library(data_dir, notify, request or _no_host, self.downloads.working_dir, self.downloads,
                               prepare_images=images)
        self.updates = Updates(data_dir, self.engine, self.library, self.settings.resolved, notify)
        self.search = Search(data_dir, self.engine, self.settings.stored, notify)
        self.library.on_ignored = self.updates.ignored_changed
        self.downloads.on_adopt.append(self.updates.adopted)
        self.downloads.on_adopt.append(self.search.adopted)
        self.methods: dict[str, Callable[[dict[str, Any]], Any]] = {
            "core.hello": self._hello,
            "core.settings.get": lambda p: self.settings.resolved(),
            "core.settings.stored": self._settings_stored,
            "core.settings.save": lambda p: self._saver.submit(self._settings_save, p),
            "core.history.list": lambda p: self.history.list(),
            "core.history.update": self._history_update,
            "core.queue.get": lambda p: self.queue.get(),
            "core.shutdown": self._shutdown,
            **self.downloads.methods(),
            **self.engine_ops.methods(),
            **self.library.methods(),
            **self.updates.methods(),
            **self.search.methods(),
        }
        missing = {m.name for m in contract.CORE_METHODS} ^ set(self.methods)
        assert not missing, f"contract/service mismatch: {missing}"

    def _hello(self, p: dict[str, Any]) -> dict[str, Any]:
        want = contract.contract_hash()
        if p.get("contractHash") != want or p.get("protocol") != PROTOCOL_VERSION:
            raise ValueError(
                f"host contract {p.get('contractHash')}/protocol {p.get('protocol')} does not match "
                f"core {want}/{PROTOCOL_VERSION}: the host and python-src come from different builds")
        warnings = []
        if self.settings.load_problem:
            warnings.append(f"settings.json was unreadable ({self.settings.load_problem}); "
                            f"kept beside it as .corrupt-*, starting from empty settings")
        return {"pid": os.getpid(), "protocol": PROTOCOL_VERSION, "contractHash": want,
                "settingsPath": self.settings.path, "warnings": warnings}

    def _settings_stored(self, p: dict[str, Any]) -> dict[str, Any]:
        return {"stored": self.settings.stored(), "seq": self.settings.seq}

    def _settings_save(self, p: dict[str, Any]) -> dict[str, Any]:
        stored, seq = self.settings.save(p.get("patch"))
        self._notify("settings.changed", {"stored": stored, "seq": seq})
        self.downloads.settings_changed()  # queued recipe items show new badges
        return {"stored": stored, "seq": seq}

    def _history_update(self, p: dict[str, Any]) -> dict[str, Any]:
        did = p.get("downloadId")
        if not isinstance(did, str) or not did:
            raise ValueError("downloadId must be a non-empty string")
        return self.history.update(did, p.get("result") or {})

    def flush(self) -> None:
        """Write every debounced record that is waiting (the queue snapshot, the
        update-check sweep, the search session) without stopping anything.
        Android calls it when the app leaves the screen (transport_inproc
        activity_stopped): Android never calls core.shutdown and may end a
        stopped process, which would lose up to one debounce window. That
        includes the system install prompt of an app update, which stops the
        Activity before the package is replaced (plan §16.2)."""
        self.downloads.flush()
        self.updates.flush()
        self.search.flush()

    def _shutdown(self, p: dict[str, Any]) -> dict[str, Any]:
        self._saver.shutdown(wait=True)
        self.downloads.stop()  # flushes the queue snapshot
        self.updates.stop()  # flushes the sweep record
        self.search.stop()  # flushes the search session
        self.engine.stop()
        self.library.stop()
        return {"ok": True}


def _no_host(method: str, params: Any) -> Future:
    f: Future = Future()
    f.set_exception(RuntimeError(f"no host to serve {method}"))
    return f
