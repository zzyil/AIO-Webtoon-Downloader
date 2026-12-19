"""Settings store: the single writer of settings.json.

Read by aio_core/service.py (core.settings.* methods). The desktop host keeps a
synchronous mirror of `stored` (UI-source/electron/core/mirror.js), refreshed from
save replies and `settings.changed` events, so its many synchronous readers
never wait on the core. Android's host asks the core each time.
"""

from __future__ import annotations

import copy
import os
import shutil
import threading
from typing import Any

from . import jsonfile, settings_schema

FILE_NAME = "settings.json"
# Written once, before the core's first write to a file it found on disk, so
# the file as the Electron app left it can be restored by hand if the core ever
# mangles it. (On a fresh install the next launch backs up the core's own file
# once; harmless.)
BACKUP_SUFFIX = ".pre-core.bak"


class SettingsStore:
    """Thread-safe. `seq` increases on every successful write; hosts use it to
    drop stale `settings.changed` events (a restarted core starts at 0 and the
    host re-reads a snapshot on reconnect)."""

    def __init__(self, data_dir: str, platform: str = "desktop"):
        """platform: which settings_schema.PLATFORM_DEFAULTS row reads merge in."""
        if platform not in settings_schema.PLATFORMS:
            raise ValueError(f"unknown platform {platform!r}")
        self.platform = platform
        os.makedirs(data_dir, exist_ok=True)
        self._path = os.path.join(data_dir, FILE_NAME)
        self._lock = threading.Lock()
        self.seq = 0
        self.load_problem: str | None = None
        # Only a file that predates this store instance can be a pre-core file;
        # one the core created itself needs no backup.
        self._backup_pending = os.path.exists(self._path)
        stored, problem = jsonfile.load(self._path, {})
        if problem or not isinstance(stored, dict):
            # Keep the unreadable file instead of silently replacing it with
            # defaults on the next save (the old JS store did the latter).
            self.load_problem = problem or f"top level is {type(stored).__name__}, not an object"
            jsonfile.quarantine(self._path)
            stored = {}
        self._stored: dict[str, Any] = stored
        if settings_schema.migrate(self._stored):
            self._write_locked()

    @property
    def path(self) -> str:
        return self._path

    def stored(self) -> dict[str, Any]:
        """Deep copy of exactly what is on disk."""
        with self._lock:
            return copy.deepcopy(self._stored)

    def resolved(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(settings_schema.resolve_for_renderer(self._stored, self.platform))

    def save(self, patch: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """Shallow-merge `patch` over the stored keys (the renderer sends its
        whole draft; a key it does not know survives) and write. Read-only
        keys in the patch are dropped (settings_schema.HOST_READ_ONLY_KEYS: the
        draft carries what it read). Returns the new stored dict and seq.
        Raises OSError when the write failed; the in-memory state then stays as
        it was, so memory never runs ahead of disk."""
        if not isinstance(patch, dict):
            raise TypeError("settings patch must be an object")
        patch = {k: v for k, v in patch.items() if k not in settings_schema.HOST_READ_ONLY_KEYS}
        with self._lock:
            before = self._stored
            self._stored = {**before, **copy.deepcopy(patch)}
            try:
                self._write_locked()
            except OSError:
                self._stored = before
                raise
            return copy.deepcopy(self._stored), self.seq

    def _write_locked(self) -> None:
        if self._backup_pending:
            backup = self._path + BACKUP_SUFFIX
            if os.path.exists(self._path) and not os.path.exists(backup):
                shutil.copyfile(self._path, backup)
            self._backup_pending = False
        jsonfile.save(self._path, self._stored)
        self.seq += 1
