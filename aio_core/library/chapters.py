"""Chapter numbers read off the DISK (archive file names, images/ chapter
folders), with JavaScript semantics: a port of the chapter helpers of
UI-source/electron/library.js (deleted in P3; git 1d8e8b5 is the oracle).

Owns: what chapter numbers a library folder already holds, as the strings the
JS produced. merge.py decides collisions with these (a chapter present
under a differently spelled name is still a collision), and update_check.py's
file-based update check diffs them against --list-chapters.

Exact on purpose, quirks included (each one changes a result if "fixed"):
- a LEGACY name ("Title Ch 005.pdf") yields the chapter text as written after
  " Ch " with the first "~" turned into "." ("005", "5 extra"), NOT a
  normalized number; only Komikku names ("Ch.005 - x.cbz") are normalized
  ("5"). Both sides of every comparison come from here, so they agree;
- parseFloat/String/trim/regex classes are JS's (aio_core/jsval.py): `\\d` is
  [0-9], `\\s` is jsval.RE_WS, `$` is end of string, the `i` flag folds ASCII
  only (non-unicode JS regexes never fold a non-ASCII letter onto an ASCII one);
- folder listings are Node's (scan._readdir: on Windows any reparse point is
  neither a folder nor a file).

Not ported here: scanImagesTree (its order needs the host's collator; scan.py
owns it) and countImageChapterDirs (scan.py's _is_chapter_dir).

Read by: aio_core/library/merge.py, aio_core/library/update_check.py.
Depends on: jsval, scan._readdir. Oracle test: tests/test_aio_core_merge.py
runs library.js's own exports (its 1d8e8b5 copy) on the same inputs.
"""

from __future__ import annotations

import re
from typing import Any, Optional

from .. import jsval
from .scan import _readdir

_NOT_WS = "[^" + re.escape(jsval.JS_WS) + "]"

# library.js KOMIKKU_CH_RE: /^(?:Vol\.\S+\s+)?Ch\.(\d+(?:\.\d+)?[a-z]?)/i
KOMIKKU_CH_RE = re.compile(
    r"\A(?:Vol\." + _NOT_WS + "+" + jsval.RE_WS + r"+)?Ch\.([0-9]+(?:\.[0-9]+)?[a-z]?)", re.I | re.ASCII)
# file.name.replace(/\.[^.]+$/, ""): `[^.]` includes line terminators in JS too.
_EXT_RE = re.compile(r"\.[^.]+\Z")
_RANGE_RE = re.compile(r"\A([0-9]+(?:~[0-9]+)?)" + jsval.RE_WS + r"*-" + jsval.RE_WS + r"*([0-9]+(?:~[0-9]+)?)\Z")
_ALPHA_RE = re.compile(r"\A([0-9.]+)([a-z])\Z", re.I | re.ASCII)
_IMAGE_TOKEN_RE = re.compile(r"\A(?:Chapter_|ch_)(-?[0-9]+(?:\.[0-9]+)?)", re.I | re.ASCII)


def normalize_chapter_token(raw: str) -> Optional[str]:
    """Ports library.js `_normalizeChapterToken`: a Komikku token ("005",
    "005.5", "005a") as the stringified number --list-chapters emits ("5",
    "5.5", "5a"), or None when it does not parse."""
    m = _ALPHA_RE.match(raw)
    if m:
        num = jsval.parse_float(m.group(1))
        if num != num:
            return None
        return jsval.string(num) + m.group(2).lower()
    num = jsval.parse_float(raw)
    if num != num:
        return None
    return jsval.string(num)


def extract_chapters_from_files(files: Any) -> dict:
    """Ports library.js `extractChaptersFromFiles`.

    *files* is an iterable of objects with a string "name". Returns
    {"chapters": dict, "ranges": list}: "chapters" is a dict used as an
    insertion-ordered set (the JS Set; values are None), "ranges" is
    [{"start": float, "end": float}] for combined files ("Title Ch 1-50.pdf").
    A non-string name raises TypeError, as `.replace` on it throws in JS.
    """
    chapters: dict = {}
    ranges: list = []
    for file in files:
        name = file["name"] if isinstance(file, dict) and "name" in file else jsval.UNDEFINED
        if not isinstance(name, str):
            raise TypeError("file.name is not a string")
        name_no_ext = _EXT_RE.sub("", name, count=1)

        km = KOMIKKU_CH_RE.match(name_no_ext)
        if km:
            normalized = normalize_chapter_token(km.group(1))
            if normalized is not None:
                chapters.setdefault(normalized, None)
                continue

        ch_idx = name_no_ext.rfind(" Ch ")
        if ch_idx == -1:
            continue
        ch_part = jsval.trim(name_no_ext[ch_idx + 4:])
        if not ch_part:
            continue
        rm = _RANGE_RE.match(ch_part)
        if rm:
            start = jsval.parse_float(rm.group(1).replace("~", ".", 1))
            end = jsval.parse_float(rm.group(2).replace("~", ".", 1))
            if start == start and end == end:
                ranges.append({"start": start, "end": end})
        else:
            chap_num = ch_part.replace("~", ".", 1)
            if jsval.parse_float(chap_num) == jsval.parse_float(chap_num):
                chapters.setdefault(chap_num, None)
    return {"chapters": chapters, "ranges": ranges}


def get_chapters_on_device(files: Any, site_chapters: Any) -> dict:
    """Ports library.js `getChaptersOnDevice`: the file chapters plus every
    site chapter (as String(ch)) that falls inside a combined-file range.
    Returns a dict used as an insertion-ordered set."""
    scan = extract_chapters_from_files(files)
    chapters, ranges = scan["chapters"], scan["ranges"]
    if ranges and jsval.truthy(site_chapters):
        for ch in site_chapters:
            num = jsval.parse_float(ch)
            if num != num:
                continue
            for r in ranges:
                if r["start"] <= num <= r["end"]:
                    chapters.setdefault(jsval.string(ch), None)
                    break
    return chapters


def image_chapter_token(dir_name: str) -> Optional[str]:
    """Ports library.js `_imageChapterToken` (exported as imageChapterToken):
    the raw number token of an images/ subfolder ("Chapter_5.0" -> "5.0",
    "ch_-1" -> "-1"), or None for a folder that is not a chapter."""
    m = _IMAGE_TOKEN_RE.match(dir_name)
    return m.group(1) if m else None


def get_image_chapters_on_device(folder_path: str) -> dict:
    """Ports library.js `getImageChaptersOnDevice`: String(parseFloat(token))
    for every chapter folder under <folder>/images/ (so "Chapter_5.0" and
    "Chapter_5" are both "5"). Empty when images/ cannot be listed. Returns a
    dict used as an insertion-ordered set, in readdir order."""
    out: dict = {}
    try:
        entries = _readdir(jsval.path_join(folder_path, "images"))
    except OSError:
        return out
    for name, kind in entries:
        if kind != "dir":
            continue
        token = image_chapter_token(name)
        if token is None:
            continue
        num = jsval.parse_float(token)
        if num == num:
            out.setdefault(jsval.string(num), None)
    return out
