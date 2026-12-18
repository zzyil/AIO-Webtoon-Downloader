"""Merging duplicate series folders: a port of UI-source/electron/series-merge.js.

One series, two folders (a site renamed it and an old aio-dl.py forked a second
folder). A dry run returns the plan the user confirms; the real run moves the
files, writes the merged `.aio_series.json` and removes the emptied source
folders. This is the one piece of the core that DELETES user data, so the
result objects (keys, array order, error codes) are series-merge.js's for the
same disk state, and the safety rules below are stricter than the JS's.

The rules (series-merge.js header): nothing is ever overwritten (a chapter in
both folders is a collision and the source copy stays); a source folder is
removed only when nothing of value is left in it; both folders are direct
children of the library root; they are provably the same series (site+hid or
URL, or a shared anilist_id); refused while a download writes into them.

DELIBERATE DEPARTURES from series-merge.js (each is a safety fix or an
injected dependency; everything else is exact):
1. Containment: the JS compared strings (`path.dirname(folder) !== root`).
   Here a folder is inside when the realpath of its parent equals the realpath
   of the root (os.path.normcase), AND the folder itself is not a reparse
   point / symlink (a junction named like a series would otherwise let the
   merge move or delete files elsewhere). Same codes: `outside_library`,
   `missing_folder`. Consequence: a case-only spelling difference from the
   root is accepted here where the JS refused it.
2. Same-folder aliases: because of (1), "C:\\m\\A" and "C:\\m\\a" are both
   inside, and the JS's exact-string `target_is_source` / Set dedupe would let
   a case variant of the target be "merged" into it, planned as all
   collisions + redundant files, and then removed: the TARGET deleted. Sources
   are deduped and compared with the target by normcase(realpath); first
   spelling kept. Same code: `target_is_source`.
3. Running downloads are an injected `busy(folders, metas) -> title | None`
   (the core decides the busy rule) instead of the JS runningDownloads loop.
   Same position in the sequence: after identity, BEFORE the dry-run return,
   so a dry run is refused while busy exactly as the JS refused it.
4. The ledger write is series_ledger.update_series_meta(target, mutate,
   strict=True): mutate recomputes the merge from the ledger AS ON DISK NOW,
   so a write that landed since the plan is kept. Still only when the target
   HAD a ledger at plan time (the JS condition). The bytes differ from
   JSON.stringify(…, 2) (Python's json); values are what JSON.stringify
   writes (a non-finite number becomes null). A missing/corrupt ledger at
   write time raises series_ledger.LedgerError (after the moves, before any
   removal), as a failed writeFile rejected the JS call at the same point.
5. Removing a source: shutil.rmtree, clearing the read-only bit and retrying
   once per entry (Windows). A failure does not raise: the folder goes to
   `kept` and the result gains `removeErrors: [{folder, error}]`, a key that
   is present ONLY when non-empty. (The JS fs.rm would have rejected.)
6. move_entry never overwrites. The JS fs.rename replaces an existing FILE on
   both Windows (libuv MoveFileExW with REPLACE_EXISTING) and POSIX, so a
   file appearing between plan and move was overwritten; and its EXDEV path
   (fs.cp with errorOnExist but force left at true) overwrote too. Here a
   rename onto an existing name raises FileExistsError, and the cross-device
   copy creates every file exclusively. Known consequence: singletons are not
   claimed across sources (the JS plan's rule, kept so dry runs stay equal),
   so two sources that both hold cover.jpg both plan a move; the JS replaced
   the first copy with the second, the port raises on the second move (after
   the earlier moves, before the ledger write and any removal).
7. Freshest member (display fields): the JS sorted last_downloaded_at with
   String.localeCompare (series-merge.js, `.sort((a, b) => String(b...)
   .localeCompare(...))`). ICU order cannot be copied, so the caller injects
   `collate` (scan.py's contract: [{options, strings}] -> dense ranks per
   group, host.collate on desktop). It is called only when two or more
   DIFFERENT stamps compete; ties keep `all` order (V8's sort is stable).
   In a real run that call happens inside the ledger lock (the merge is
   recomputed there, see 4), so the host round trip holds the lock.
8. A combined-range file whose bounds exceed 2**53 made the JS range loop
   (`n += 1` on a double that no longer changes) spin forever; the expansion
   here stops when `n + 1 == n`. The JS had no result to match there.
9. A source that cannot be listed reports a Node-style message
   ("ENOENT: no such file or directory, scandir '<path>'") for the common
   errnos; other errors use Python's text. The JS used Node's err.message.
10. Destinations are claimed across sources: an entry whose target path an
   EARLIER source already plans to fill is redundant (one-per-series files)
   or a collision (archives, image chapter dirs), as if the target held it.
   The JS checked only the target as it is, so two sources with cover.jpg (or
   same-named archives with no chapter number) both planned a move and the
   second rename REPLACED the first. Dry runs differ from the JS only there.
11. Kill-safe write temps (`.tmp_<name>_<rand>`, atomic_io.is_temp_name) are
   bookkeeping like METADATA_FILES: never moved, never block removing the
   source. Merging is refused while a download writes into either folder, so
   any such temp is an orphan a Stop (process kill) left mid-write; the JS
   counted it as a leftover, which kept an emptied source folder forever.

Read by: aio_core/library/writes.py (core.library.merge). Depends on: jsval,
scan (identity rules, readdir typing), ledger_view (label rules), chapters
(file-name chapter numbers), series_ledger (repo root; the locked write),
atomic_io (repo root; its temp-name shape).
Tests: tests/test_aio_core_merge.py (runs series-merge.js as the oracle; the
JS was deleted in P3 and is loaded from its git 1d8e8b5 copy).
"""

from __future__ import annotations

import errno as _errno
import math
import ntpath
import os
import posixpath
import shutil
import stat as _stat
import sys
from functools import cmp_to_key
from typing import Any, Callable, Optional

import atomic_io
import series_ledger

from .. import jsval
from .chapters import extract_chapters_from_files, get_image_chapters_on_device, image_chapter_token
from .ledger_view import (
    VOLUME_SCHEMA, VOLUMES_KEY, compare_item_labels, item_label, novel_block, sorted_labels, volume_block)
from .scan import _readdir, series_identity_key

# series-merge.js re-exports the series-ledger.js label rules under these names.
chapter_label = item_label
compare_chapter_labels = compare_item_labels

SERIES_META_FILE = ".aio_series.json"
PAYLOAD_EXTS = frozenset({".pdf", ".epub", ".cbz"})
# One per series: a source copy is redundant, moved only when the target has none.
SINGLETON_FILES = frozenset({"cover.jpg", "cover.jpeg", "cover.png", "cover.webp",
                             "details.json", ".cover.jpg", "download_params.json"})
# Identity/bookkeeping: never moved, never block removing the source.
METADATA_FILES = frozenset({SERIES_META_FILE, ".series_hid", ".mangafire_hid", ".DS_Store"})
FRESHEST_KEYS = ("title", "status", "cover", "authors", "genres", "last_downloaded_at",
                 "anilist_id", "mal_id", "country_of_origin", "media_format",
                 "anilist_synonyms", "anilist_tags", "anilist_spoiler_tags")
_RANGE_SPAN_LIMIT = 5000
_REPARSE_POINT = 0x400
_WIN = os.name == "nt"

Collate = Callable[[list], list]
Busy = Callable[[list, list], Optional[str]]


# ── Node idioms ──

def _path_exists(p: str) -> bool:
    """`fs.promises.access(p)` succeeding (follows links; a dangling one is absent)."""
    return os.path.exists(p)


def _resolve(p: str) -> str:
    """Node's `path.resolve(p)` for one argument (path.win32 on Windows):
    absolute, normalized, no trailing separator except at a root. Not
    os.path.abspath: on Windows that calls GetFullPathName, which also strips
    trailing dots and spaces from the last component; Node does not."""
    if _WIN:
        drive = ntpath.splitdrive(p)[0]
        if not drive:
            # "\x" is rooted on the cwd's drive; "x" is relative to the cwd.
            p = ntpath.splitdrive(os.getcwd())[0] + p if jsval.is_absolute(p) else ntpath.join(os.getcwd(), p)
        elif not jsval.is_absolute(p):
            p = ntpath.abspath(p)  # drive-relative "C:x": only the OS knows that drive's cwd
        return ntpath.normpath(p)
    out = posixpath.normpath(p if p.startswith("/") else posixpath.join(os.getcwd(), p))
    return "/" + out.lstrip("/") if out.startswith("//") else out


def _real(p: str) -> str:
    return os.path.normcase(os.path.realpath(p))


def _is_link(p: str) -> bool:
    try:
        st = os.lstat(p)
    except OSError:
        return False
    return bool(getattr(st, "st_file_attributes", 0) & _REPARSE_POINT) or _stat.S_ISLNK(st.st_mode)


def _contained(folder: str, root_real: str) -> bool:
    """Departure 1: a direct child of the root by realpath, and not itself a link."""
    if _is_link(folder):
        return False
    return os.path.normcase(os.path.dirname(os.path.realpath(folder))) == root_real


_NODE_ERRNO = {
    _errno.ENOENT: ("ENOENT", "no such file or directory"),
    _errno.ENOTDIR: ("ENOTDIR", "not a directory"),
    _errno.EACCES: ("EACCES", "permission denied"),
    _errno.EPERM: ("EPERM", "operation not permitted"),
    _errno.EBUSY: ("EBUSY", "resource busy or locked"),
}


def _node_scandir_message(e: OSError, path: str) -> str:
    """Departure 9: Node's err.message for a failed readdir, best effort."""
    known = _NODE_ERRNO.get(e.errno)
    return f"{known[0]}: {known[1]}, scandir '{path}'" if known else str(e)


def _prop(obj: Any, key: str) -> Any:
    """`obj[key]` on a JSON value (only objects have the keys this module reads)."""
    return jsval.get(obj, key)


def _iterate(v: Any) -> list:
    """`for (const c of v || [])`: arrays and strings (by code point) iterate;
    any other truthy value throws in JS ("is not iterable")."""
    if jsval.falsy(v):
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        return list(v)
    raise TypeError(f"{type(v).__name__} is not iterable")


def _map_array(v: Any) -> list:
    """`(v || []).map(...)`'s input: only arrays have .map."""
    if jsval.falsy(v):
        return []
    if isinstance(v, list):
        return v
    raise TypeError(f"{type(v).__name__} has no .map")


def _utf16_units(s: str) -> list:
    b = s.encode("utf-16-le", "surrogatepass")
    return [b[i:i + 2].decode("utf-16-le", "surrogatepass") for i in range(0, len(b), 2)]


def _is_index_key(k: str) -> bool:
    """An array-index property name, which JS objects order before the others."""
    return k.isascii() and k.isdigit() and (k == "0" or not k.startswith("0")) and int(k) < 2 ** 32 - 1


def _js_ordered(d: dict) -> dict:
    """The key order a JS object (and so JSON.stringify) has: index keys
    ascending, then the rest in insertion order."""
    idx = sorted((k for k in d if _is_index_key(k)), key=int)
    if not idx:
        return d
    out = {k: d[k] for k in idx}
    out.update((k, v) for k, v in d.items() if not _is_index_key(k))
    return out


def _spread(v: Any) -> dict:
    """`{...v}` for any JSON value: objects copy, arrays and strings spread
    their indices, everything else gives {}."""
    if isinstance(v, dict):
        return _js_ordered(dict(v))
    if isinstance(v, list):
        return {str(i): x for i, x in enumerate(v)}
    if isinstance(v, str):
        return {str(i): u for i, u in enumerate(_utf16_units(v))}
    return {}


def _entries(v: Any) -> list:
    """`Object.entries(v || {})`."""
    if jsval.falsy(v):
        return []
    return list(_spread(v).items())


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _js_max(values: list) -> Any:
    """Math.max over JSON numbers (NaN cannot come out of JSON.parse)."""
    best = values[0]
    for v in values[1:]:
        if v > best:
            best = v
    return best


def _json_values(v: Any) -> Any:
    """What JSON.stringify writes for non-finite numbers: null."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {k: _json_values(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_json_values(x) for x in v]
    return v


# ── chapter numbers on disk ──

def _numbers(scan: dict) -> dict:
    """chapters + every whole number inside each sane range, as an ordered set."""
    out = dict(scan["chapters"])
    for r in scan["ranges"]:
        start, end = r["start"], r["end"]
        if not (math.isfinite(start) and math.isfinite(end)):
            continue
        if end < start or end - start > _RANGE_SPAN_LIMIT:
            continue
        n = float(math.ceil(start))
        last = float(math.floor(end))
        while n <= last:
            out.setdefault(jsval.string(n), None)
            if n + 1 == n:  # departure 8: the JS loop never ended here
                break
            n += 1
    return out


def chapter_numbers_for_file(name: str) -> dict:
    """series-merge.js chapterNumbersForFile: the chapter numbers one archive
    name covers (ordered set; empty when the name yields none)."""
    return _numbers(extract_chapters_from_files([{"name": name}]))


def chapter_numbers_in_folder(folder: str) -> dict:
    """series-merge.js chapterNumbersInFolder: every chapter number the
    folder's archives (.pdf/.epub/.cbz files) cover; empty when unlistable.
    Collisions are decided on these NUMBERS, not on file names, because one
    series does not keep one naming style ("Ch.002 - Title.cbz" vs "Ch.060.cbz")."""
    try:
        listing = _readdir(folder)
    except OSError:
        return {}
    names = [{"name": n} for n, kind in listing if kind == "file" and jsval.extname(n).lower() in PAYLOAD_EXTS]
    return _numbers(extract_chapters_from_files(names))


def read_series_meta_or_null(folder_path: str) -> Any:
    """series-merge.js readSeriesMetaOrNull: the parsed ledger when it is a JS
    object (a dict, or an array), else None (absent, unreadable, not JSON)."""
    try:
        parsed = jsval.json_parse_file(jsval.path_join(folder_path, SERIES_META_FILE))
    except Exception:  # noqa: BLE001 - the JS caught every read/parse failure
        return None
    return parsed if isinstance(parsed, (dict, list)) else None


# ── the plan ──

def plan_folder_merge(target_folder: str, source_folder: str, claims: Optional[dict] = None) -> dict:
    """series-merge.js planFolderMerge. Reads only.

    Every entry of the source lands in exactly one bucket: moves, collisions
    (the target already has that chapter, by number or by name), redundant (a
    singleton the target already has), leftovers (anything unrecognized,
    never touched). `claims` = {"archives": set, "images": set} of chapter
    numbers already spoken for; it is MUTATED as this plan claims more, which
    is how two sources holding the same chapter do not both move a copy in.
    Omitted, the archive claims are seeded from the target.
    """
    plan = {"sourceFolder": source_folder, "moves": [], "collisions": [], "redundant": [],
            "leftovers": [], "error": None, "canRemoveSource": False}
    # JS `claims?.archives || ...`: a Set is truthy even when empty, so only a
    # missing one is reseeded.
    claimed = claims.get("archives") if isinstance(claims, dict) else None
    if claimed is None:
        claimed = set(chapter_numbers_in_folder(target_folder))
    image_claimed = claims.get("images") if isinstance(claims, dict) else None
    if image_claimed is None:
        image_claimed = set()
    # Destinations an EARLIER source already plans to fill (departure 10). The
    # JS checked only what the target holds now, so two sources with a
    # cover.jpg, or with same-named archives that carry no chapter number,
    # both planned a move to one path and the second rename replaced the first.
    planned = claims.get("destinations") if isinstance(claims, dict) else None
    if planned is None:
        planned = set()
        if isinstance(claims, dict):
            claims["destinations"] = planned

    def taken(to: str) -> bool:
        return _path_exists(to) or os.path.normcase(to) in planned

    def claim(to: str) -> None:
        planned.add(os.path.normcase(to))

    try:
        listing = _readdir(source_folder)
    except OSError as e:
        plan["error"] = _node_scandir_message(e, source_folder)
        return plan

    for name, kind in listing:
        frm = jsval.path_join(source_folder, name)
        if kind == "file":
            if name in METADATA_FILES or atomic_io.is_temp_name(name):
                continue  # departure 11 for the temps
            to = jsval.path_join(target_folder, name)
            ext = jsval.extname(name).lower()
            if ext in PAYLOAD_EXTS:
                numbers = list(chapter_numbers_for_file(name))
                dup = next((n for n in numbers if n in claimed), None)
                if dup is not None:
                    plan["collisions"].append({"name": name, "from": frm, "to": to, "chapter": dup})
                elif taken(to):
                    plan["collisions"].append({"name": name, "from": frm, "to": to})
                else:
                    claimed.update(numbers)
                    claim(to)
                    plan["moves"].append({"name": name, "from": frm, "to": to})
            elif name.lower() in SINGLETON_FILES:
                if taken(to):
                    plan["redundant"].append({"name": name, "from": frm})
                else:
                    claim(to)
                    plan["moves"].append({"name": name, "from": frm, "to": to})
            else:
                plan["leftovers"].append({"name": name, "from": frm})
            continue

        # images/Chapter_<n>/ (--format none): one chapter dir at a time, so a
        # chapter in both folders is one reportable collision.
        if kind == "dir" and name.lower() == "images":
            try:
                chapter_dirs = _readdir(frm)
            except OSError:
                chapter_dirs = []
            target_image_chapters = get_image_chapters_on_device(target_folder)
            for child, child_kind in chapter_dirs:
                label = f"images/{child}"
                child_from = jsval.path_join(frm, child)
                if child_kind != "dir":
                    plan["leftovers"].append({"name": label, "from": child_from})
                    continue
                child_to = jsval.path_join(target_folder, "images", child)
                token = image_chapter_token(child)
                number = None if token is None else jsval.string(jsval.parse_float(token))
                already = (number is not None and (number in target_image_chapters or number in image_claimed)) \
                    or taken(child_to)
                if already:
                    plan["collisions"].append({"name": label, "from": child_from, "to": child_to, "chapter": number})
                else:
                    if number is not None:
                        image_claimed.add(number)
                    claim(child_to)
                    plan["moves"].append({"name": label, "from": child_from, "to": child_to})
            continue

        plan["leftovers"].append({"name": name, "from": frm})

    plan["canRemoveSource"] = not plan["collisions"] and not plan["leftovers"]
    return plan


# ── the merged ledger ──

def _union_labels(members: list, key: str) -> list:
    items: list = []
    for m in members:
        items.extend(_iterate(_prop(m, key)))
    return sorted_labels(items)


def _freshest(members: list, collate: Optional[Collate]) -> Any:
    """`all.filter(m => m.last_downloaded_at).sort(desc localeCompare)[0]`
    (departure 7): the member whose stamp ranks highest under the host's
    collator; the first such member when several tie."""
    cands = [m for m in members if jsval.truthy(_prop(m, "last_downloaded_at"))]
    if not cands:
        return None
    stamps = [jsval.string(_prop(m, "last_downloaded_at")) for m in cands]
    if len(set(stamps)) == 1:
        return cands[0]
    if collate is None:
        raise RuntimeError("merging these ledgers needs the host's collator (String.localeCompare order)")
    answers = collate([{"options": {}, "strings": stamps}])
    if len(answers) != 1 or len(answers[0]) != len(stamps):
        raise RuntimeError("host.collate answered the wrong number of ranks")
    ranks = answers[0]
    best = 0
    for i in range(1, len(cands)):
        if ranks[i] > ranks[best]:
            best = i
    return cands[best]


def merge_series_meta_objects(target_meta: Any, source_metas: list, collate: Optional[Collate] = None) -> dict:
    """series-merge.js mergeSeriesMetaObjects.

    Identity (url/hid/site/format/language) stays the target's; chapter
    bookkeeping is unioned (skipped/ignored kept disjoint from downloaded, an
    emptied chapters_ignored dropped); display fields come from the member
    downloaded most recently (`collate` decides "most recently" when stamps
    differ: departure 7, raises without it); the largest known total wins
    (all-unknown stays null); the volume block is merged by the same rules.
    Raises TypeError where the JS threw (a truthy non-list label field).
    """
    all_ = [jsval.or_(target_meta, {})] + [m for m in source_metas if jsval.truthy(m)]
    merged = _spread(jsval.or_(target_meta, {}))

    merged["chapters_downloaded"] = _union_labels(all_, "chapters_downloaded")
    downloaded = set(merged["chapters_downloaded"])
    merged["chapters_skipped_fragments"] = [c for c in _union_labels(all_, "chapters_skipped_fragments")
                                            if c not in downloaded]
    ignored = [c for c in _union_labels(all_, "chapters_ignored") if c not in downloaded]
    if ignored:
        merged["chapters_ignored"] = ignored
    else:
        merged.pop("chapters_ignored", None)

    final_files: dict = {}
    for m in all_:
        for fmt, labels in _entries(_prop(m, "final_file_chapters")):
            mapped = [chapter_label(c) for c in _map_array(labels)]
            final_files[fmt] = sorted(dict.fromkeys([*final_files.get(fmt, []), *mapped]),
                                      key=cmp_to_key(compare_chapter_labels))
    if final_files:
        merged["final_file_chapters"] = _js_ordered(final_files)

    freshest = _freshest(all_, collate)
    if freshest is not None:
        for key in FRESHEST_KEYS:
            if key in freshest:
                merged[key] = freshest[key]

    totals = [v for v in (_prop(m, "total_available_at_download") for m in all_) if _is_number(v)]
    merged["total_available_at_download"] = _js_max(totals) if totals else None

    blocks = [b for b in (volume_block(m) for m in all_) if b is not None]
    if blocks:
        own = volume_block(target_meta) or {}

        def first_with(key: str) -> Any:
            return next((b[key] for b in blocks if not jsval.nullish(b.get(key, jsval.UNDEFINED))), jsval.UNDEFINED)

        v_downloaded = _union_labels(blocks, "downloaded")
        v_downloaded_set = set(v_downloaded)
        v_ignored = [c for c in _union_labels(blocks, "ignored") if c not in v_downloaded_set]
        v_totals = [b["total_available_at_download"] for b in blocks
                    if _is_number(b.get("total_available_at_download"))]
        v_stamps = sorted((jsval.string(b["last_downloaded_at"]) for b in blocks
                           if jsval.truthy(b.get("last_downloaded_at", jsval.UNDEFINED))), key=jsval.utf16_key)
        block = _spread(own)
        block["schema"] = jsval.nullish_or(own.get("schema", jsval.UNDEFINED), VOLUME_SCHEMA)
        block["downloaded"] = v_downloaded
        block["format"] = jsval.nullish_or(jsval.nullish_or(own.get("format", jsval.UNDEFINED), first_with("format")),
                                           None)
        block["language"] = jsval.nullish_or(
            jsval.nullish_or(own.get("language", jsval.UNDEFINED), first_with("language")), None)
        block["total_available_at_download"] = _js_max(v_totals) if v_totals else None
        if v_stamps:
            block["last_downloaded_at"] = v_stamps[-1]
        if v_ignored:
            block["ignored"] = v_ignored
        else:
            block.pop("ignored", None)
        merged[VOLUMES_KEY] = _js_ordered(block)

    return _js_ordered(merged)


# ── moving and removing ──

def _copy_exclusive(src: str, dst: str) -> None:
    """Cross-device copy that never replaces anything: every directory and
    file is created exclusively (FileExistsError if it is there). Links
    (junctions included) are recreated as links, never followed, like fs.cp's
    default (dereference: false)."""
    if _is_link(src):
        os.symlink(os.readlink(src), dst, target_is_directory=os.path.isdir(src))
    elif os.path.isdir(src):
        os.mkdir(dst)
        for entry in os.listdir(src):
            _copy_exclusive(os.path.join(src, entry), os.path.join(dst, entry))
    else:
        with open(src, "rb") as fi, open(dst, "xb") as fo:
            shutil.copyfileobj(fi, fo)
        shutil.copystat(src, dst)


def _rename_no_replace(src: str, dst: str) -> None:
    if _WIN:
        os.rename(src, dst)  # MoveFileEx without REPLACE_EXISTING: refuses an existing dst
        return
    if not os.path.isdir(src):
        try:
            os.link(src, dst)  # atomic, and fails on an existing dst
        except FileExistsError:
            raise
        except OSError:
            pass  # no hard links on this filesystem (e.g. Android shared storage)
        else:
            os.unlink(src)
            return
    if os.path.lexists(dst):
        raise FileExistsError(_errno.EEXIST, "destination exists", dst)
    os.rename(src, dst)


def move_entry(frm: str, to: str) -> None:
    """series-merge.js moveEntry: create the parent, rename, and only on a
    cross-device error copy + delete. Never overwrites (departure 6): an
    existing destination raises FileExistsError and nothing moves."""
    os.makedirs(os.path.dirname(to), exist_ok=True)
    try:
        _rename_no_replace(frm, to)
        return
    except OSError as e:
        if e.errno != _errno.EXDEV:
            raise
    _copy_exclusive(frm, to)
    shutil.rmtree(frm) if os.path.isdir(frm) and not os.path.islink(frm) else os.remove(frm)


def _remove_tree(folder: str) -> Optional[str]:
    """Departure 5: rmtree with one read-only retry per entry; the error text,
    or None when removed (or already gone, as fs.rm's force:true allowed)."""
    def retry(func, path, _exc):
        if isinstance(_exc, tuple):  # onerror's exc_info (Python < 3.12)
            _exc = _exc[1]
        if isinstance(_exc, FileNotFoundError):
            return
        os.chmod(path, _stat.S_IWRITE | _stat.S_IREAD)
        func(path)

    if not os.path.lexists(folder):
        return None
    try:
        if sys.version_info >= (3, 12):
            shutil.rmtree(folder, onexc=retry)
        else:
            shutil.rmtree(folder, onerror=retry)
    except OSError as e:
        return str(e)
    return None


# ── the operation ──

def merge_series_folders(target_folder: Any, source_folders: Any, *, dry_run: bool = True,
                         library_root: Any, busy: Busy, collate: Collate) -> dict:
    """series-merge.js mergeSeriesFolders. See the module header for the
    rules and the departures.

    Returns {ok: False, error, ...} for a refusal (no_target, no_library_root,
    no_sources, outside_library, missing_folder, target_is_source,
    identity_mismatch, novel_unsupported, download_running, unreadable_source); a dry run returns
    {ok, dryRun, targetFolder, chaptersBefore, chaptersAfter, plans}; a real
    run adds moved, removed, kept (and removeErrors when a removal failed).
    `busy([target, *sources], [targetMeta, *sourceMetas])` returns the title
    of a live download writing into any of these folders, or None.
    `collate` is the host collator (scan.Collate), used only to order
    differing last_downloaded_at stamps. A failed move raises (as the JS
    rejected), leaving every source folder in place.
    """
    if jsval.falsy(target_folder) or not isinstance(target_folder, str):
        return {"ok": False, "error": "no_target"}
    if jsval.falsy(library_root) or not isinstance(library_root, str):
        return {"ok": False, "error": "no_library_root"}

    given = source_folders if isinstance(source_folders, list) else [source_folders]
    sources = [s for s in given if isinstance(s, str) and jsval.trim(s)]
    if not sources:
        return {"ok": False, "error": "no_sources"}

    root = _resolve(library_root)
    target = _resolve(target_folder)
    # Departure 2: dedupe by the folder itself, not by spelling.
    resolved_sources: list = []
    seen: set = set()
    for s in sources:
        r = _resolve(s)
        key = _real(r)
        if key not in seen:
            seen.add(key)
            resolved_sources.append(r)

    root_real = _real(root)
    for folder in [target, *resolved_sources]:
        if not _contained(folder, root_real):
            return {"ok": False, "error": "outside_library", "folder": folder}
        if not _path_exists(folder):
            return {"ok": False, "error": "missing_folder", "folder": folder}
    if _real(target) in seen:
        return {"ok": False, "error": "target_is_source"}

    target_meta = read_series_meta_or_null(target)
    source_metas = [read_series_meta_or_null(f) for f in resolved_sources]

    # Merging goes by chapter numbers in file names; a novel's books have none.
    for folder, meta in zip([target, *resolved_sources], [target_meta, *source_metas]):
        if novel_block(meta) is not None:
            return {"ok": False, "error": "novel_unsupported", "folder": folder}

    # Identity: what stops a mis-click folding two unrelated series together.
    target_key = series_identity_key(target_meta)
    target_anilist = _prop(target_meta, "anilist_id")
    for folder, meta in zip(resolved_sources, source_metas):
        key = series_identity_key(meta)
        same_series = bool(target_key and key and target_key == key)
        anilist = _prop(meta, "anilist_id")
        same_anilist = jsval.truthy(target_anilist) and jsval.truthy(anilist) and jsval.strict_eq(target_anilist, anilist)
        if not same_series and not same_anilist:
            return {"ok": False, "error": "identity_mismatch", "folder": folder}

    title = busy([target, *resolved_sources], [target_meta, *source_metas])
    if title is not None:
        return {"ok": False, "error": "download_running", "title": title}

    claims = {"archives": set(chapter_numbers_in_folder(target)), "images": set()}
    plans = [plan_folder_merge(target, folder, claims) for folder in resolved_sources]

    merged_meta = merge_series_meta_objects(target_meta, source_metas, collate)
    before = jsval.length(jsval.or_(_prop(target_meta, "chapters_downloaded"), []))
    summary = jsval.without_undefined({
        "targetFolder": target,
        "chaptersBefore": before,  # JS .length: undefined (so omitted) for a non-list
        "chaptersAfter": len(merged_meta["chapters_downloaded"]),
        "plans": [{
            "sourceFolder": p["sourceFolder"],
            "moves": [m["name"] for m in p["moves"]],
            "collisions": [m["name"] for m in p["collisions"]],
            "redundant": [m["name"] for m in p["redundant"]],
            "leftovers": [m["name"] for m in p["leftovers"]],
            "willRemoveSource": p["canRemoveSource"],
            "error": p["error"],
        } for p in plans],
    })

    if dry_run:
        return {"ok": True, "dryRun": True, **summary}

    unreadable = next((p for p in plans if p["error"]), None)
    if unreadable is not None:
        return {"ok": False, "error": "unreadable_source", "folder": unreadable["sourceFolder"]}

    # Files first, metadata second, removal last: a crash between steps leaves
    # a ledger that UNDERSTATES what is on disk, never one that over-claims.
    moved = []
    for plan in plans:
        for entry in plan["moves"]:
            move_entry(entry["from"], entry["to"])
            moved.append(entry["name"])

    if jsval.truthy(target_meta):
        series_ledger.update_series_meta(
            target, lambda current: _json_values(merge_series_meta_objects(current, source_metas, collate)),
            strict=True)

    removed, kept, remove_errors = [], [], []
    for plan in plans:
        if not plan["canRemoveSource"]:
            kept.append(plan["sourceFolder"])
            continue
        err = _remove_tree(plan["sourceFolder"])
        if err is None:
            removed.append(plan["sourceFolder"])
        else:
            kept.append(plan["sourceFolder"])
            remove_errors.append({"folder": plan["sourceFolder"], "error": err})

    out = {"ok": True, "dryRun": False, **summary, "moved": moved, "removed": removed, "kept": kept}
    if remove_errors:
        out["removeErrors"] = remove_errors
    return out
