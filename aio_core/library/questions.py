"""The questions downloads have left open: a site has a longer version of a novel's volume,
and only the user may put it in place of the one in the library (novels/run.py _ask).

Read from the ledger of each novel's folder (`novel.asks`, written by run.py _ledger), so
they survive a restart and go away with their folder. Cheaper than a library scan, because
the app asks at every start and after every download. Answered by a local novel run
(novels/job.py answers); nothing is written here.

Used by: service.py core.library.questions → UI-source/src/hooks/useNovelQuestions.js.
"""

from __future__ import annotations

import os

import series_ledger
from novels.store import INDEX


def open_questions(root: str) -> list:
    """[{folderPath, title, hid, site, url, asks:[{uid, label, ours, theirs}]}], by title.
    ours / theirs: {words, pictures, italics, breaks}; ours is None when the book could
    not be read at the time."""
    out = []
    try:
        names = os.listdir(root)
    except OSError:
        return out
    for name in names:
        folder = os.path.join(root, name)
        if name.startswith(".") or not os.path.exists(os.path.join(folder, INDEX)):
            continue
        meta = series_ledger.load_series_meta(folder)
        asks = (series_ledger.novel_block(meta) or {}).get("asks")
        if isinstance(asks, list) and asks and meta.get("hid") and meta.get("url"):
            out.append({"folderPath": folder, "title": meta.get("title") or name, "hid": meta["hid"],
                        "site": meta.get("site"), "url": meta["url"], "asks": asks})
    return sorted(out, key=lambda q: q["title"].casefold())
