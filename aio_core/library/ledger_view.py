"""The `.aio_series.json` reading rules the library scan and the ledger writes
use, with JavaScript semantics: a port of UI-source/electron/series-ledger.js.

Why not series_ledger.py / item_kinds.py / library_state.py (the engine's
twins of the same rules): those normalize labels through float/Decimal and
Python's str, and their regexes use Python's \\d and \\s. The library scan's
output goes to the renderer, which gets EXACTLY what the old library.js
produced (plan §15.4: deep-equal on the real library), so every coercion here
is the JS one (aio_core/jsval.py). The engine twins keep their own semantics.

Behaviour a reader might "fix" but must not:
- itemLabel uses Number(), so "0x10" is "16" and "" is "0" (callers skip blank
  items before labelling, as series-ledger.js does);
- `(list || []).map(...)` throws on a truthy non-list (a string ledger field):
  _js_list raises TypeError the same way, and the scan isolates that folder.

Read by: aio_core/library/scan.py, writes.py (cross-outs), merge.py,
update_check.py. Tests: tests/test_aio_core_library.py checks these against
series-ledger.js itself through node (deleted in P3; its git 1d8e8b5 copy), and
tests/test_series_ledger.py runs tracked_kinds / kind_view on the cases the
engine's series_ledger.py must pass (tests/fixtures/series_ledger_cases.json),
so the engine and the Library tab agree on what a ledger tracks.
"""

from __future__ import annotations

import math
import re
from functools import cmp_to_key
from typing import Any, Optional

from .. import jsval

CHAPTER = "chapter"
VOLUME = "volume"
VOLUMES_KEY = "volumes"
VOLUME_SCHEMA = 1
NOVEL = "novel"
NOVEL_KEY = "novel"

# series-ledger.js VOLUME_FILE_RE / RAW_VOLUME_DIR_RE, with JS's \s and \d
# ([0-9]) and `$` as end-of-string (Python's `$` also matches before a final "\n").
_VOLUME_FILE_RE = re.compile(r"(?:^|" + jsval.RE_WS + r")Vol\.([0-9]+(?:~[0-9]+)?)\Z", re.I | re.ASCII)
_RAW_VOLUME_DIR_RE = re.compile(r"\AVolume_([0-9]+(?:[.~][0-9]+)?)\Z", re.I | re.ASCII)
_ARCHIVE_EXT_RE = re.compile(r"\.(?:cbz|pdf|epub|zip)\Z", re.I | re.ASCII)
_ILLEGAL_RE = re.compile(r'[\\/*?:"<>|]')
_WS_RUN_RE = re.compile(jsval.RE_WS + "+")
_TRAIL_RE = re.compile(r"[ .]+\Z")


def _js_list(v: Any) -> list:
    """`(v || []).map(...)`'s input: [] for a falsy value, the list itself, and
    TypeError for anything else truthy (JS: "v.map is not a function")."""
    if jsval.falsy(v):
        return []
    if isinstance(v, list):
        return v
    raise TypeError(f"{type(v).__name__} has no .map")


def item_label(c: Any) -> str:
    """itemLabel: Number(c) when finite, else String(c)."""
    n = jsval.number(c)
    return jsval.string(n) if math.isfinite(n) else jsval.string(c)


def compare_item_labels(a: str, b: str) -> int:
    fa, fb = jsval.parse_float(a), jsval.parse_float(b)
    if fa != fa or fb != fb:
        if fa != fa and fb != fb:
            ka, kb = jsval.utf16_key(a), jsval.utf16_key(b)
            return -1 if ka < kb else 1 if ka > kb else 0
        return 1 if fa != fa else -1
    d = fa - fb
    return -1 if d < 0 else 1 if d > 0 else 0


def sorted_labels(labels: Any) -> list:
    """sortedLabels: unique itemLabels (first occurrence kept, as a JS Set),
    sorted by compare_item_labels (stable, like V8's TimSort)."""
    seen: dict = {}
    for c in labels or []:
        seen.setdefault(item_label(c), None)
    return sorted(seen, key=cmp_to_key(compare_item_labels))


def _is_plain_object(v: Any) -> bool:
    return isinstance(v, dict)


def volume_block(meta: Any) -> Optional[dict]:
    b = meta.get(VOLUMES_KEY) if _is_plain_object(meta) else None
    return b if _is_plain_object(b) else None


def novel_block(meta: Any) -> Optional[dict]:
    """The summary a novel run leaves (series_ledger.py merge_novel_run)."""
    b = meta.get(NOVEL_KEY) if _is_plain_object(meta) else None
    return b if _is_plain_object(b) else None


def _nullish_or_none(v: Any) -> Any:
    return None if jsval.nullish(v) else v


def kind_view(meta: Any, kind: str) -> dict:
    m = meta if _is_plain_object(meta) else {}
    if kind == CHAPTER:
        return {
            "downloaded": [item_label(c) for c in _js_list(m.get("chapters_downloaded"))],
            "ignored": [item_label(c) for c in _js_list(m.get("chapters_ignored"))],
            "format": _nullish_or_none(m.get("format")),
            "language": _nullish_or_none(m.get("language")),
        }
    if kind == VOLUME:
        b = volume_block(m) or {}
        return {
            "downloaded": [item_label(c) for c in _js_list(b.get("downloaded"))],
            "ignored": [item_label(c) for c in _js_list(b.get("ignored"))],
            "format": _nullish_or_none(b.get("format")),
            "language": jsval.or_(jsval.or_(b.get("language"), m.get("language")), None),
        }
    if kind == NOVEL:
        b = novel_block(m) or {}
        return {"downloaded": [], "ignored": [], "format": _nullish_or_none(b.get("format")),
                "language": _nullish_or_none(b.get("language"))}
    raise ValueError(f"unknown item kind: {kind!r}")


def tracked_kinds(meta: Any, *, volume_files_present: bool = False) -> list:
    m = meta if _is_plain_object(meta) else {}
    if novel_block(m) is not None:
        return [NOVEL]  # its folder never holds comic chapters
    has_volumes = volume_block(m) is not None or bool(volume_files_present)
    out = []
    chapters = m.get("chapters_downloaded")
    if (isinstance(chapters, list) and len(chapters) > 0) or not has_volumes:
        out.append(CHAPTER)
    if has_volumes:
        out.append(VOLUME)
    return out


def volume_file_base(title: Any) -> Optional[str]:
    """volumeFileBase: aio-dl.py sanitize_filename's shape, JS whitespace rules."""
    s = jsval.string(jsval.or_(title, ""))
    s = _ILLEGAL_RE.sub("", s).replace("_", " ")
    s = _TRAIL_RE.sub("", jsval.trim(_WS_RUN_RE.sub(" ", s)))
    return s or None


def _finite_label(token: str) -> Optional[str]:
    n = jsval.number(token.replace("~", ".", 1))
    return jsval.string(n) if math.isfinite(n) else None


def parse_volume_number_from_name(filename: Any, base: Any = None) -> Optional[str]:
    stem = _ARCHIVE_EXT_RE.sub("", jsval.string(filename), count=1)
    m = _VOLUME_FILE_RE.search(stem)
    if not m:
        return None
    if not jsval.nullish(base):
        if jsval.trim(stem[: m.start()]) != jsval.trim(jsval.string(base)):
            return None
    return _finite_label(m.group(1))


def parse_raw_volume_dir(name: Any) -> Optional[str]:
    m = _RAW_VOLUME_DIR_RE.search(jsval.string(name))
    return _finite_label(m.group(1)) if m else None


def apply_ignored(meta: Any, kind: str, items: Any, ignored: Any) -> tuple:
    """applyIgnored: (new ledger dict, the kind's sorted ignore list).

    A DELTA, not a replacement: *items* are added to (ignored truthy) or
    removed from the list already in *meta*, so two cross-outs computed from
    the same stale copy both survive when each is applied to the ledger as
    it is on disk (the core runs it inside update_series_meta). Blank items
    are skipped; an emptied list removes its key (chapters_ignored, or
    volumes.ignored).
    """
    if kind not in (CHAPTER, VOLUME):
        raise ValueError(f"nothing to ignore by number in kind {kind!r}")
    out = dict(meta) if _is_plain_object(meta) else {}
    current = kind_view(out, kind)["ignored"]
    nxt: dict = dict.fromkeys(current)
    for c in items if isinstance(items, list) else [items]:
        if c is None or jsval.trim(jsval.string(c)) == "":
            continue
        label = item_label(c)
        if jsval.truthy(ignored):
            nxt.setdefault(label, None)
        else:
            nxt.pop(label, None)
    lst = sorted(nxt, key=cmp_to_key(compare_item_labels))
    if kind == CHAPTER:
        if lst:
            out["chapters_ignored"] = lst
        else:
            out.pop("chapters_ignored", None)
    else:  # VOLUME
        existing = volume_block(out)
        if existing is not None or lst:
            block = dict(existing if existing is not None else {"schema": VOLUME_SCHEMA, "downloaded": []})
            if lst:
                block["ignored"] = lst
            else:
                block.pop("ignored", None)
            out[VOLUMES_KEY] = block
    return out, lst
