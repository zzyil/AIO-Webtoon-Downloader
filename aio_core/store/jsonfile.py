"""Atomic JSON file read/write shared by every core store.

Format matches what the Electron app wrote before the core existed
(`JSON.stringify(data, null, 2)`, UTF-8, no BOM), so files stay readable by an
older installed app that shares the same userData folder (memory
electron-app-local-e2e-testing.md: dev, test and installed builds share it).
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import atomic_io  # repo root, stdlib-only: the one kill-safe writer


def dumps(data: Any) -> str:
    """JSON text byte-compatible with JS `JSON.stringify(data, null, 2)` for
    values that came from JSON (ints stay ints; non-ASCII written raw)."""
    return json.dumps(data, indent=2, ensure_ascii=False)


def load(path: str, fallback: Any) -> tuple[Any, str | None]:
    """Read a JSON file. Returns (value, problem).

    problem is None when the file was read or is simply absent (value =
    fallback); otherwise a short reason, and the caller decides whether to
    preserve the unreadable file before overwriting it (see quarantine).
    """
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f), None
    except FileNotFoundError:
        return fallback, None
    except (OSError, ValueError) as e:
        return fallback, f"{type(e).__name__}: {e}"


def quarantine(path: str) -> str | None:
    """Rename an unreadable file aside (`<name>.corrupt-<epoch>`) so the next
    save cannot destroy what may be a hand-fixable file. Returns the new path."""
    if not os.path.exists(path):
        return None
    dest = f"{path}.corrupt-{int(time.time())}"
    try:
        os.replace(path, dest)
        return dest
    except OSError:
        return None


def save(path: str, data: Any) -> None:
    """Write atomically (temp beside the file + replace, fsync'd). Raises OSError
    when the data could not be written at all; callers report that instead of
    claiming success. Windows contention (an AV scanner or indexer holding the
    file) is atomic_io's retry-then-copy-over fallback, the same fallback the
    old electron/history.js used."""
    atomic_io.write_text(path, dumps(data), newline="\n")
