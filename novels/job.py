"""What the app asks of one novel run: the value of aio-dl.py's --novel-job.

Written by the app's core, read by novels/run.py. One flag carries all of it, as JSON
or, when long (Windows ends a command line at 32,767 characters), as @file. With a
job the run ignores the comic flags for files and groups: the app's comic defaults
must not decide how a novel is saved. Without one (a person at a command line) those
flags mean what --help says.

aio-dl.py puts a file's content in place of its name before anything is saved, so a
resume replays the job after the file is gone.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, List, Optional

VERSION = 1
GROUPS = ("book", "split", "chapter", "volume")


@dataclass
class Job:
    # Nothing is asked of the site: put the waiting chapters into the books, finish what
    # an open book held up, and with a `layout` rearrange the books.
    local: bool = False
    hid: str = ""                        # required when local: no page is read to learn it
    units: Optional[List[dict]] = None   # [{"uid", "sid", "label"}]; None: everything wanted at the start of the run
    edition: Optional[str] = None        # the site's id; "" is a real one
    # {"group", "split", "keep"}; None: as the series has it. split: ["ch", chapters] or
    # ["size", BYTES]: every stored and sent layout counts bytes, only the screens say MB
    # (UI-source/src/lib/novel.js MB).
    layout: Optional[dict] = None
    default_layout: Optional[dict] = None  # the app's setting, for a series that has none yet
    accept_list: bool = False            # the user has seen that the site's list really is this short
    discard: bool = False                # drop chapters waiting in another translation than `edition`
    # {uid: "replace" | "keep"}, local only: what the user said to the longer versions that a
    # download has put aside (novels/run.py _ask).
    answers: Optional[dict] = None
    places: bool = True                  # a --chapters beside this job was typed for this very link


def layout(v: Any) -> dict:
    """Checked and in one shape. Raises ValueError, TypeError or KeyError."""
    group, split = v["group"], v.get("split")
    if group not in GROUPS:
        raise ValueError(f"unknown grouping {group!r}")
    if group == "split":
        how, n = split
        if how not in ("ch", "size") or not isinstance(n, int) or isinstance(n, bool) or n < 1:
            raise ValueError(f"unknown split {split!r}")
        split = [how, n]
    return {"group": group, "split": split if group == "split" else None,
            "keep": bool(v.get("keep")) and group != "chapter"}


def parse(text: str) -> Job:
    """Raises ValueError. A field this version does not know is an error too: leaving
    it out could download what the user had excluded."""
    try:
        d = json.loads(text)
        if d.pop("v") != VERSION:
            raise ValueError("another version")
        job = Job(**d)
        if job.units is not None:
            job.units = [{k: str(u.get(k) or "") for k in ("uid", "sid", "label")} for u in job.units]
        for k in ("layout", "default_layout"):
            if getattr(job, k) is not None:
                setattr(job, k, layout(getattr(job, k)))
        if job.answers is not None and not (job.local and isinstance(job.answers, dict)
                                            and set(job.answers.values()) <= {"replace", "keep"}):
            raise ValueError("unknown answers")
        if job.local and not job.hid:
            raise ValueError("no series named")
        return job
    except (ValueError, TypeError, KeyError, AttributeError) as e:
        raise ValueError(f"--novel-job cannot be read: {e}") from e


def read(value: str) -> str:
    """The job's text; *value* is the text or @path."""
    if not value.startswith("@"):
        return value
    with open(value[1:], encoding="utf-8") as f:
        return f.read()
