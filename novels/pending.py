"""Chapters downloaded but not yet in a book: one file each in tmpnovel_<hid>/units/.

Until a book holds it this is the only copy of the text, so a run of any
selection or setting uses what it finds here and never wipes it. Each file proves
itself: its first line is the SHA-1 of the rest, and it names its series, so a
half-written file or one of another series is never taken for a chapter.

The same files hold the longer version of a volume that the user has not decided on yet
(novels/run.py _ask). They lie in CHOICE inside the novel's own folder: a tmpnovel_
folder goes away with its run, and one that stays is offered as a download to resume.

Counted by aio_core/resumable.py cached_chapters (grep UNIT_EXT there).
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Dict, Iterator, List, Optional, Tuple

import atomic_io
from novels.text import Body

UNITS = "units"
CHOICE = ".aio_novel_choice"
EXT = ".unit"
_V = 1


class Foreign(Exception):
    """A sound file that is not ours to use or to delete."""


class Pending:
    def __init__(self, tmp: str, series: str) -> None:
        self.dir, self.series = os.path.join(tmp, UNITS), series

    def _path(self, uid: str) -> str:
        return os.path.join(self.dir, uid + EXT)

    def save(self, rec: dict, hash_: str, body: Body) -> None:
        os.makedirs(self.dir, exist_ok=True)
        data = json.dumps({
            "v": _V, "series": self.series, "rec": rec, "hash": hash_, "blocks": body.blocks, "removed": body.removed,
            "assets": {k: base64.b64encode(v).decode("ascii") for k, v in body.assets.items()},
        }, ensure_ascii=False).encode("utf-8", "surrogatepass")
        atomic_io.write_bytes(self._path(rec["uid"]), hashlib.sha1(data).hexdigest().encode() + b"\n" + data)

    def _load(self, path: str) -> dict:
        with open(path, "rb") as fh:
            head, data = fh.readline().strip(), fh.read()
        if hashlib.sha1(data).hexdigest().encode() != head:
            raise ValueError("cut short")
        d = json.loads(data.decode("utf-8", "surrogatepass"))
        if d["v"] != _V or d["series"] != self.series:
            raise Foreign(path)
        return d

    def _body(self, path: str) -> Body:
        d = self._load(path)
        return Body(d["blocks"], {k: base64.b64decode(v) for k, v in d["assets"].items()}, d["removed"])

    def items(self, tidy: bool = True) -> Iterator[Tuple[dict, str]]:
        """(record, hash) of every usable chapter. A broken file is removed (not by an
        update check, `tidy` False: a run may be writing it); one of another series
        or of a newer version is left where it is."""
        try:
            names = sorted(os.listdir(self.dir))
        except OSError:
            return
        for name in names:
            path = os.path.join(self.dir, name)
            if not name.endswith(EXT):
                continue
            try:
                d = self._load(path)
            except Foreign:
                continue
            except (ValueError, KeyError, TypeError):
                if tidy:
                    self._discard(path)
                continue
            except OSError:  # gone, or held for a moment
                if tidy:
                    raise
                continue
            yield d["rec"], d["hash"]

    def ops(self) -> List[dict]:
        """What novels/store.py Store.converge takes. The text is read when a book
        is written, so a long novel is never in memory at once. `redo` in a record:
        fetched again on request, to replace the text a book has; `short`: the site stated
        more words than it sent. Both are for novels/run.py and stay out of the book."""
        return [{"id": rec["uid"], "op": "text", "correction": bool(rec.get("redo")), "hash": h,
                 "rec": {k: v for k, v in rec.items() if k not in ("redo", "short")},
                 "fetch": lambda p=self._path(rec["uid"]): self._body(p)} for rec, h in self.items()]

    def one(self, uid: str) -> Optional[Tuple[dict, str, Body]]:
        """(record, hash, text) of one chapter; None when it is not here in good order."""
        try:
            d = self._load(self._path(uid))
            return d["rec"], d["hash"], self._body(self._path(uid))
        except (Foreign, OSError, ValueError, KeyError, TypeError):
            return None

    def body(self, uid: str) -> Body:
        return self._body(self._path(uid))

    def drop(self, uid: str) -> None:
        self._discard(self._path(uid))

    @staticmethod
    def _discard(path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    def tidy(self) -> None:
        """The folders themselves, when nothing is in them."""
        for d in (self.dir, os.path.dirname(self.dir)):
            try:
                os.rmdir(d)
            except OSError:
                return

    def empty(self) -> bool:
        """No chapter file of any kind: only then may the folder be deleted."""
        try:
            return not any(n.endswith(EXT) for n in os.listdir(self.dir))
        except OSError:
            return True

    def size(self) -> int:
        try:
            return sum(e.stat().st_size for e in os.scandir(self.dir))
        except OSError:
            return 0

    def left(self, tidy: bool = True) -> Dict[str, dict]:
        return {rec["uid"]: rec for rec, _h in self.items(tidy)}
