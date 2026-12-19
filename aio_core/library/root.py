"""Where the library is (was main.js getConfiguredOutputRoot), and the
"inside the library" guard every library write uses.

The root is `<workingDir>/<output_dir>`: output_dir from env AIO_OUTPUT_DIR,
else aio_config.json's `output_dir` in the working folder, else "manga"
(aio_config.py DEFAULT_OUTPUT_DIR; aio-dl.py resolves the same three in the
same order, which is why the UI and the engine agree on the folder). An
absolute output_dir is used as is. Built with Node's path semantics (jsval) so
the strings equal the ones main.js produced: the renderer compares
folderPaths against them.

Read by: aio_core/ops.py (metadata guard), aio_core/library/service.py (the
scan), aio_core/library/writes.py (every write and delete),
aio_core/transport_inproc.py (probe, Android's folder picker).
"""

from __future__ import annotations

import os
from typing import Optional

from .. import jsval


def library_root(working_dir: str) -> str:
    output_dir = os.environ.get("AIO_OUTPUT_DIR") or "manga"
    if not os.environ.get("AIO_OUTPUT_DIR"):
        try:
            cfg_path = jsval.path_join(working_dir, "aio_config.json")
            if os.path.exists(cfg_path):
                cfg = jsval.json_parse_file(cfg_path)
                out = cfg.get("output_dir") if isinstance(cfg, dict) else None
                if isinstance(out, str) and jsval.trim(out):
                    output_dir = jsval.trim(out)
        except Exception:  # noqa: BLE001 - main.js swallowed every read/parse error the same way
            pass
    return output_dir if jsval.is_absolute(output_dir) else jsval.path_join(working_dir, output_dir)


def _real(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def inside(root: str, target: str, *, allow_root: bool = False) -> bool:
    """True when *target* (absolute) resolves to a path under *root*. Both are
    realpath'd and normcased, so a junction or "..", or a case-only difference
    on Windows, cannot step outside."""
    if not isinstance(target, str) or not target or not jsval.is_absolute(target):
        return False
    r, t = _real(root), _real(target)
    if t == r:
        return allow_root
    try:
        return os.path.commonpath([r, t]) == r
    except ValueError:  # different drives
        return False


def library_file(root: str, path: Optional[str]) -> str:
    """*path* when it is an existing regular file inside the library; raises
    ValueError otherwise (the caller's message)."""
    if not isinstance(path, str) or not path:
        raise ValueError("filePath must be a non-empty string")
    if not inside(root, path):
        raise ValueError(f"not inside the library folder ({root}): {path}")
    if not os.path.isfile(path):
        raise ValueError(f"no such file: {path}")
    return path


def probe(path: str) -> dict:
    """Can the downloader use `path` as its library root? The Android folder
    picker's check before the user saves it (plan §16.8; Kotlin
    web/HostFiles.kt pickLibraryFolder through transport_inproc.probe_library).

    {"ok": True, "path", "freeBytes", "seriesCount"} or
    {"ok": False, "code", "error"}: code is one of empty_path / cannot_create /
    not_a_directory / not_writable, error a sentence the Settings card shows.
    Creates the folder when missing, then proves it writable by CREATING and
    removing a file: os.access reports permission bits, not what Android's
    scoped storage does with them, and the two disagree there. seriesCount
    (folders with an .aio_series.json) lets the user tell "the right folder"
    from a plausible empty one.
    """
    import shutil

    raw = str(path or "").strip()
    if not raw:
        return {"ok": False, "code": "empty_path", "error": "No folder was chosen."}
    target = os.path.abspath(raw)
    if os.path.exists(target) and not os.path.isdir(target):
        return {"ok": False, "code": "not_a_directory", "error": "That is a file, not a folder."}
    try:
        os.makedirs(target, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "code": "cannot_create", "error": f"The folder cannot be created: {exc.strerror or exc}"}
    marker = os.path.join(target, ".aio_write_probe")
    try:
        with open(marker, "w", encoding="utf-8") as handle:
            handle.write("ok")
        os.unlink(marker)
    except OSError as exc:
        return {"ok": False, "code": "not_writable",
                "error": f"The app cannot write to this folder: {exc.strerror or exc}"}
    try:
        free = shutil.disk_usage(target).free
    except OSError:
        free = 0
    series = 0
    try:
        with os.scandir(target) as entries:
            for entry in entries:
                if entry.is_dir() and os.path.isfile(os.path.join(entry.path, ".aio_series.json")):
                    series += 1
    except OSError:
        pass
    return {"ok": True, "path": target, "freeBytes": free, "seriesCount": series}
