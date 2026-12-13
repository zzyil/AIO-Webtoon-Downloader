"""aio_core — the app core shared by the desktop (Electron) and Android hosts.

The core owns the app's non-OS state and decisions: settings, download history,
the download queue and its runs, recipes/argv, the library, update checks and
search (plan: sync-temp/plans/android-shared-ui.md).
Hosts own transport, run EXECUTION and OS shims only.

Layout:
  contract.py    source of truth for every call between renderer, host and core;
                 codegen.py turns it into the generated JS and Kotlin files.
  rpc.py         JSON-RPC 2.0 peer (both directions), transport-agnostic.
  service.py     binds the contract's core methods to the modules below.
  store/         JSON-file stores (settings, history, queue snapshot).
  downloads.py, queue.py, recipe.py, argv.py, progress.py, run_log.py, resumable.py
                 downloads: the queue, each run's command line, progress and log.
  engine.py, ops.py, updates.py, search.py
                 the other engine jobs: scheduler, long operations, update checks, search.
  library/       the series on disk: scan, covers, merge, ledger writes.
  hosts/         the Python half of the Android host (runs engine processes).
  transport_fd.py + __main__.py   desktop entry: `python -u -m aio_core --user-data <dir>`
                 speaking NDJSON on fd 3 (in) / fd 4 (out).
  transport_inproc.py   Android entry: the core inside the app's main process.

No third-party imports at load (stdlib and repo-root modules only): Chaquopy
(Android) imports this package unchanged.
"""

PROTOCOL_VERSION = 1
