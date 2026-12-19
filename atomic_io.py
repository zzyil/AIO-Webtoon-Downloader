"""Kill-safe file replacement: a reader, or the next run after a kill, sees the
whole old file or the whole new one, never a truncated one.

What this module owns
---------------------
Every write the download engine makes to a file that must survive a Stop. Stop
is a process KILL on both platforms (desktop tree-kills aio-dl.py; Android kills
the engine's own process, plan `sync-temp/plans/android-shared-ui.md` §17.6), so
any in-place `open(path, "w")` that a Stop lands inside leaves a truncated file.
Two kinds of file make that expensive:
  - resume state in `tmp_<hid>/` (run_params.json: an unreadable one makes the
    next run `rm_tree` the whole tmp folder, losing every finished chapter);
  - library outputs (the final CBZ/EPUB/PDF, per-chapter copies): a rebuild that
    is killed half way used to destroy the previous good archive.

The shape: write into a temp file in the DESTINATION's folder (same filesystem,
so the swap is a rename, atomic on NTFS, ext4, f2fs and Android's FUSE), then
`os.replace` it over the destination.

Temp names: `.tmp_<basename>_<8 hex>`. The dot prefix and the shape match
aio-dl.py's image temps (grep `prefix=f".tmp_`), so every library
reader already skips them: aio_core/library/scan.py and Device Sync's inventory
ignore dot-files, aio_core/library/merge.py skips them (its departure 11), and
no `*.cbz`-style glob matches (the extension is buried mid-name). A kill leaves
the temp behind; the next successful replace of the same destination sweeps
siblings older than `_STALE_TEMP_S` (grep `_sweep_stale_temps`), and aio-dl.py
sweeps the whole series folder at the start of a run (grep
`sweep_stale_temps(`), which catches temps of files never rewritten.

Why no fsync on the archive path: a process kill keeps the OS page cache, so a
replaced file is complete for every later reader; fsync guards only power loss
and costs seconds on a 500 MB archive. The small-file writers (`write_text`,
`write_bytes`, `write_json`) do fsync: they are cheap and they hold resume state.

Windows: `os.replace` onto a file another process holds open without
FILE_SHARE_DELETE (Python's own open() is such a reader: the app core scanning
the library, an AV scanner, a comic reader) fails with PermissionError. We retry
for a few seconds, then fall back to copying the temp's bytes over the
destination in place. That fallback is NOT kill-safe: a Stop inside the copy
truncates the destination, the very thing this module exists to prevent. It is
kept because the alternative under contention is to drop the new content (a
finished archive, a ledger update), and it needs both a reader holding the file
for 4+ s and a Stop inside the copy. Open decision D-S1-1 in the plan (§17.6).

Who uses it (grep `atomic_io.`): aio-dl.py, series_ledger.py (.aio_series.json),
aio_config.py (.series_hid), metadata_editor.py, sites/madara.py (search cover
cache), aio_core/store/jsonfile.py (the core's settings/queue/history stores);
aio_core/library/merge.py reads only `is_temp_name`.
Depends on: the stdlib only (aio_core imports it, and must not load `sites`).
Packaged by: UI-source/scripts/prepare-src.js and android/app/build.gradle.kts
(ROOT_PYTHON_MODULES); a new root module missing there breaks the shipped apps.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import time
import uuid
from typing import Any, Iterator, Optional

TEMP_PREFIX = ".tmp_"

# Basename characters kept in a temp name: the basename minus the 14 chars the
# prefix and the random tail add, capped. Windows without long-path support caps
# a full path at 259 chars and the destination's own path already fits, so a
# temp no longer than its destination keeps fitting. Only names under ~22 chars
# make a longer temp (by at most 14), which needs a folder path near the limit.
_TEMP_BASE_MAX = 100
_TEMP_BASE_MIN = 8
_TEMP_RAND_LEN = 8
_TEMP_OVERHEAD = len(".tmp_") + 1 + _TEMP_RAND_LEN

# PermissionError retry for os.replace on Windows: ~5 s in total, then the
# in-place fallback. Covers AV scanners (0.5-2 s, see build_epub's cleanup
# comment in aio-dl.py) and a library scan reading the archive.
_REPLACE_BACKOFF_S = (0.05, 0.1, 0.2, 0.4, 0.8, 1.2, 1.6)

# A temp untouched this long belongs to a killed writer. Live writers append
# continuously (zipfile streams members out as it goes), so their mtime stays
# fresh; 10 min is far past any gap between two writes.
_STALE_TEMP_S = 600.0


def _temp_stem(final_path: str) -> str:
    base = os.path.basename(final_path)
    keep = min(_TEMP_BASE_MAX, max(_TEMP_BASE_MIN, len(base) - _TEMP_OVERHEAD))
    return TEMP_PREFIX + base[:keep] + "_"


def temp_path_for(final_path: str) -> str:
    """A fresh, unused temp path beside `final_path` (not created)."""
    folder = os.path.dirname(os.path.abspath(final_path))
    return os.path.join(
        folder, _temp_stem(final_path) + uuid.uuid4().hex[:_TEMP_RAND_LEN]
    )


def sweep_stale_temps(folder: str) -> int:
    """Remove every temp in `folder` (this module's shape, or the same-shaped
    writers in the header) idle longer than `_STALE_TEMP_S`: orphans of killed
    writers, including temps of files nobody rewrites later. Returns how many
    went. Best-effort, never raises."""
    cutoff = time.time() - _STALE_TEMP_S
    removed = 0
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return 0
    for entry in entries:
        if not is_temp_name(entry.name):
            continue
        try:
            if not entry.is_file(follow_symlinks=False):
                continue
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                os.unlink(entry.path)
                removed += 1
        except OSError:
            pass
    return removed


def is_temp_name(name: str) -> bool:
    """True for a basename this module (or the same-shaped writers named in the
    header) creates. Readers that list a folder can call it instead of
    re-deriving the shape."""
    return name.startswith(TEMP_PREFIX)


def _sweep_stale_temps(final_path: str) -> None:
    """Remove temps a killed writer of THIS destination left behind. Best-effort:
    a temp a live writer still holds open fails to delete on Windows (fine) and
    is too fresh to match anywhere else."""
    folder = os.path.dirname(os.path.abspath(final_path))
    stem = _temp_stem(final_path)
    want = len(stem) + _TEMP_RAND_LEN
    cutoff = time.time() - _STALE_TEMP_S
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for entry in entries:
        name = entry.name
        if len(name) != want or not name.startswith(stem):
            continue
        try:
            if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                os.unlink(entry.path)
        except OSError:
            pass


def commit(temp_path: str, final_path: str, *, in_place: bool = True) -> None:
    """Swap a finished temp over `final_path`, keeping an existing
    destination's permission bits (os.replace would carry the temp's mode; an
    in-place rewrite never changed them, and metadata_editor documents a device
    case where it mattered). Removes the temp on every path out.
    in_place=False: raise PermissionError for a destination that stays held open
    instead of writing into it."""
    try:
        mode: Optional[int] = os.stat(final_path).st_mode & 0o7777
    except OSError:
        mode = None
    try:
        for delay in (*_REPLACE_BACKOFF_S, None):
            try:
                os.replace(temp_path, final_path)
                break
            except PermissionError:
                if delay is None and not in_place:
                    raise
                if delay is None:
                    # Contended past the retry budget: the pre-existing in-place
                    # write, so the new content still lands (see header).
                    shutil.copyfile(temp_path, final_path)
                    break
                time.sleep(delay)
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
    if mode is not None:
        try:
            os.chmod(final_path, mode)
        except OSError:
            pass  # Android FUSE storage rejects chmod; Windows only has the RO bit
    _sweep_stale_temps(final_path)


@contextlib.contextmanager
def replacing(final_path: str) -> Iterator[str]:
    """Yield a temp path to write the whole new file to; on a clean exit it
    replaces `final_path`, on an exception it is deleted and `final_path` is
    untouched. For writers that open the path themselves (zipfile, pypdf,
    shutil.copy2):

        with atomic_io.replacing(out_path) as tmp:
            with zipfile.ZipFile(tmp, "w") as zf: ...
    """
    tmp = temp_path_for(final_path)
    try:
        yield tmp
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    commit(tmp, final_path)


def write_bytes(path: str, data: bytes) -> None:
    """Replace `path` with `data`, durably (fsync before the swap)."""
    with replacing(path) as tmp:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())


def write_text(
    path: str, text: str, *, encoding: str = "utf-8", newline: Optional[str] = None
) -> None:
    """Replace `path` with `text`. `newline` as for open(): None translates
    "\\n" to the platform separator, "\\n" writes it verbatim."""
    with replacing(path) as tmp:
        with open(tmp, "w", encoding=encoding, newline=newline) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())


def write_json(path: str, data: Any, **dumps_kw: Any) -> None:
    """Replace `path` with `json.dumps(data, **dumps_kw)` (UTF-8). Serialises
    first, so an unserialisable value raises before anything is touched."""
    write_text(path, json.dumps(data, **dumps_kw))


def copy_file(src: str, dst: str) -> str:
    """`shutil.copy2(src, dst)`, but `dst` is never seen half-copied. Returns
    `dst` (so it can be shutil.copytree's copy_function).

    The timestamps are copied AFTER the swap: copy2 would stamp src's old mtime
    on the temp, and the stale-temp sweep of a concurrent writer would then
    take a live temp for an orphan."""
    with replacing(dst) as tmp:
        shutil.copyfile(src, tmp)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    return dst
