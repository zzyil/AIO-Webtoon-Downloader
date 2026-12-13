"""Desktop entry: `python -u -m aio_core --user-data <dir>`.

Spawned by UI-source/electron/core/client.js with stdio
['ignore','pipe','pipe','pipe','pipe'] (fd 3 in, fd 4 out; see transport_fd.py)
and PYTHONUTF8=1. Not used on Android (transport_inproc.py is the entry there).
"""

from __future__ import annotations

import argparse
import sys


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="aio_core")
    ap.add_argument("--user-data", required=True, help="folder holding settings.json etc.")
    args = ap.parse_args(argv)
    from .transport_fd import serve
    return serve(args.user_data)


if __name__ == "__main__":
    sys.exit(main())
