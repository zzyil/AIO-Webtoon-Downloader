"""The library: the downloaded series under the library root.

Ported from the desktop's library.js, series-merge.js, series-ledger.js and the
ledger handlers of main.js (plan sync-temp/plans/android-shared-ui.md
§15.4-15.5). Those JS files were deleted in P3; they live at git 1d8e8b5, the
tests' oracle. Modules:
  root.py         where the library is, and whether a path lies inside it.
  ledger_view.py  series-ledger.js's reading rules with JS semantics.
  scan.py         library.js scanLibrary (+ identity, duplicates).
  covers.py       the thumb cache: web covers, PDF thumbs via the host, archive pages.
  archive_cover.py  a cover from the first page of a CBZ/EPUB.
  chapters.py     library.js's chapters-on-disk readers (merge, update checks).
  merge.py        series-merge.js: fold duplicate series folders.
  update_check.py one series' update check: what to list, and the diff.
  writes.py       cross-outs, save-meta, delete, merge (leases, ledger lock).
  service.py      core.library.* (one scan thread, one writer thread).
"""
