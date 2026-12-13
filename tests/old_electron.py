"""The deleted Electron library modules, as an oracle for the core's ports.

P3 moved the library scan, merge, ledger reading rules, update-check record and
search out of the Electron main process into aio_core and deleted the JS
(library.js, series-ledger.js, series-merge.js, update-check-record.js,
searcher.js). The ports are still checked against that JavaScript: this module
writes the files as they were at git REV into one temp folder, beside each
other so their relative requires work, and node runs them from there.

Used by tests/test_aio_core_library.py, test_aio_core_merge.py,
test_aio_core_library_writes.py and test_series_identity_twins.py. The search
and update-check oracles extract their own copies in JS (tests/js/old_search.js,
tests/js/old_update_check.js) because they also splice pieces out of main.js.
"""

from __future__ import annotations

import atexit
import os
import shutil
import subprocess
import tempfile
from typing import Optional

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REV = "1d8e8b5"  # the last commit before the P3 moves; tests/js/old_*.js use the same one
FILES = ("library.js", "series-ledger.js", "series-merge.js")
NODE = shutil.which("node")

_dir: Optional[str] = None


def have_rev() -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{REV}^{{commit}}"], cwd=REPO,
                          capture_output=True).returncode == 0


def available() -> bool:
    """node on PATH and the oracle commit in this clone (a shallow clone lacks it)."""
    return bool(NODE) and have_rev()


def old_electron_dir() -> str:
    """A folder holding FILES at REV; written once per test process.

    Byte-exact (`git show` output, no newline conversion) so a test that reads a
    function body out of the source sees what node runs."""
    global _dir
    if _dir is None:
        d = tempfile.mkdtemp(prefix="aio-old-electron-")
        atexit.register(shutil.rmtree, d, True)
        for name in FILES:
            data = subprocess.run(["git", "show", f"{REV}:UI-source/electron/{name}"], cwd=REPO,
                                  capture_output=True, check=True).stdout
            with open(os.path.join(d, name), "wb") as f:
                f.write(data)
        _dir = d
    return _dir
