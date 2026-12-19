"""The library scan: a port of UI-source/electron/library.js scanLibrary (and
the identity / duplicate rules it attaches), producing the SAME entries the
renderer has always received (plan §15.4; proof: tools/_smoke_p3_library_dev.js
compares both on the real library inside the dev app). library.js was deleted
in P3; it lives at git 1d8e8b5, the tests' oracle (tests/test_aio_core_library.py).

Shape of the work, and why it is two passes:
  1. walk the root and every series folder (filesystem only);
  2. ONE `collate` call with every string group that needs ordering;
  3. sort with those ranks and build the entries.
Ordering asks the host (Intl.Collator on desktop) instead of copying ICU: a
different order would change which folder is "primary" for an update check
and so the `--series-dir` a download writes into. `collate(groups)` takes
[{options, strings}] and returns, per group, a dense rank per string (equal
under the collator = equal rank).

Node semantics kept on purpose (each one changes output if "fixed"):
- directory entries are typed like libuv: on Windows ANY reparse point
  (symlink, junction) is a link, so it is neither a folder nor a file and is
  skipped, as `Dirent.isDirectory()` / `isFile()` said;
- names read from disk pass through jsval.scrub_text (what Node's WTF-8 makes of
  a lone surrogate), and fs calls then use that same string, so a folder Node
  could not open is skipped here too;
- dates are Node's (jsval.stat_iso), paths are path.join's (jsval.path_join),
  ledger JSON is JSON.parse's (jsval.json_parse_file);
- the image-chapter folder order is library.js's comparator (number, else
  localeCompare), which is NOT a consistent order when a folder name has no
  number: it is run as a comparator, exact for consistent inputs; with
  non-numeric folder names and 64+ folders the merge order of CPython's and
  V8's TimSort may differ (known, accepted: image-only series only).

Departure from library.js (plan D-P3-9): one folder whose ledger breaks a
derivation (a truthy non-list chapter field, a non-string cover) no longer
fails the whole scan; that folder is listed as if it had no ledger and the
problem is logged.

Read by: aio_core/library/service.py (the scan); chapters.py, covers.py, merge.py,
update_check.py, writes.py and aio_core/queue.py use its readdir typing, cache
names and series identity rules. Depends on: jsval, ledger_view.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat as _stat
import sys
from typing import Any, Callable, Optional

from .. import jsval
from .ledger_view import (kind_view, parse_raw_volume_dir, parse_volume_number_from_name, sorted_labels,
                          tracked_kinds, volume_file_base)

OUTPUT_EXTENSIONS = frozenset({"pdf", "epub", "cbz"})
IMAGE_EXTENSIONS = frozenset({"jpg", "jpeg", "png", "webp", "avif", "gif"})
COVER_NAMES = ("cover.jpg", "cover.png", "cover.webp", "cover.jpeg")
# library.js naturalCompare (titles, archive names) vs localeCompare(…, {numeric})
# (image chapter folders and pages): different strengths, so different groups.
NATURAL = {"numeric": True, "sensitivity": "base"}
NUMERIC = {"numeric": True}

Collate = Callable[[list], list]

_IMAGE_TOKEN_RE = re.compile(r"\A(?:Chapter_|ch_)(-?[0-9]+(?:\.[0-9]+)?)", re.I | re.ASCII)
# JS `.` stops at line terminators; `$` is end of string.
_URL_RE = re.compile(r"\A(https?://)(?:www\.)?([^/]+)([^\n\r  ]*)\Z", re.I | re.ASCII)
_TRAILING_SLASHES = re.compile(r"/+\Z")
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400


# ── small Node idioms ──

def _kind(entry: os.DirEntry) -> str:
    """'dir' | 'file' | 'link' | 'other', as libuv types a readdir entry."""
    try:
        st = entry.stat(follow_symlinks=False)  # cached from the listing on Windows
    except OSError:
        return "other"
    if os.name == "nt" and getattr(st, "st_file_attributes", 0) & _FILE_ATTRIBUTE_REPARSE_POINT:
        return "link"
    if _stat.S_ISLNK(st.st_mode):
        return "link"
    if _stat.S_ISDIR(st.st_mode):
        return "dir"
    if _stat.S_ISREG(st.st_mode):
        return "file"
    return "other"


def _readdir(path: str) -> list:
    """`fs.readdirSync(path, {withFileTypes: true})` as [(name, kind)]; raises like it."""
    with os.scandir(path) as it:
        return [(jsval.scrub_text(e.name), _kind(e)) for e in it]


def _ext(name: str) -> str:
    """`path.extname(name).toLowerCase().slice(1)`."""
    return jsval.extname(name).lower()[1:]


def cache_key_hash(source: str) -> str:
    """library.js cacheKeyHash: md5 hex of the UTF-8 string. TypeError for a
    non-string, as crypto's update() throws."""
    if not isinstance(source, str):
        raise TypeError(f"cover key must be a string, not {type(source).__name__}")
    return hashlib.md5(jsval.utf8(source)).hexdigest()


def cache_path(thumb_cache_dir: str, source: str, prefix: str = "") -> str:
    return jsval.path_join(thumb_cache_dir, prefix + cache_key_hash(source) + ".jpg")


def archive_thumb_path(thumb_cache_dir: str, archive: str) -> str:
    """Where the cover made from *archive* lives: `arc_<md5 of its path>_<its
    mtime>.jpg`. The mtime makes an edited or replaced archive a new picture
    under a new URL (the page caches images by URL); covers.py deletes the older
    ones. OSError when the archive is gone."""
    return jsval.path_join(thumb_cache_dir,
                           f"arc_{cache_key_hash(archive)}_{os.stat(archive).st_mtime_ns // 1_000_000:x}.jpg")


def cover_archive(entry: dict) -> Optional[str]:
    """The CBZ/EPUB whose first page stands in for a missing cover (the first in
    the entry's own file order), or None when the entry has a better picture."""
    if entry["coverPdfPath"] or entry["coverImagePath"]:
        return None
    return next((f["path"] for f in entry["files"] if f["ext"] in ("cbz", "epub")), None)


# ── series identity (library.js; twins: aio-dl.py, library_state.py,
#    electron/shared/series-identity.js) ──

def normalize_series_url(value: Any) -> str:
    raw = (value[0] if value else jsval.UNDEFINED) if isinstance(value, list) else value
    text = _TRAILING_SLASHES.sub("", jsval.trim(jsval.string(jsval.or_(raw, ""))))
    if not text:
        return ""
    m = _URL_RE.match(text)
    if not m:
        return text.lower()
    return m.group(1).lower() + m.group(2).lower() + m.group(3)


def series_identity_key(meta: Any) -> Optional[str]:
    if jsval.falsy(meta) or not isinstance(meta, (dict, list)):
        return None
    site = jsval.trim(jsval.string(jsval.or_(jsval.get(meta, "site"), "")))
    hid = jsval.trim(jsval.string(jsval.or_(jsval.get(meta, "hid"), "")))
    if site and hid:
        return f"hid:{site}:{hid}"
    url = normalize_series_url(jsval.get(meta, "url"))
    return f"url:{url}" if url else None


def _map_key(v: Any) -> tuple:
    """A JS Map key: SameValueZero, so 5 and 5.0 are one key but true and 1 are not."""
    if isinstance(v, bool):
        return ("b", v)
    if isinstance(v, (int, float)):
        return ("n", float(v))
    if isinstance(v, str):
        return ("s", v)
    return ("o", id(v))


def find_duplicate_series(entries: list) -> dict:
    """library.js findDuplicateSeries: folderPath → {reason, peers}."""
    out: dict = {}
    by_key: dict = {}
    by_anilist: dict = {}
    for entry in entries:
        key = entry.get("seriesKey")
        if jsval.truthy(key):
            by_key.setdefault(_map_key(key), []).append(entry)
        anilist_id = entry.get("anilistId")
        if jsval.truthy(anilist_id):
            by_anilist.setdefault(_map_key(anilist_id), []).append(entry)

    def peer_of(e: dict) -> dict:
        meta = e.get("seriesMeta")
        n = jsval.length(jsval.or_(jsval.get(meta, "chapters_downloaded"), []))
        return {
            "folderPath": e["folderPath"],
            "title": e["title"],
            "site": jsval.or_(jsval.get(meta, "site"), None),
            "chapterCount": jsval.or_(jsval.or_(None if n is jsval.UNDEFINED else n, e.get("chapterCount")), 0),
        }

    def record(group: list, reason: str) -> None:
        if len(group) < 2:
            return
        for entry in group:
            existing = out.get(entry["folderPath"])
            if existing and existing["reason"] == "same-series":
                continue
            out[entry["folderPath"]] = {"reason": reason, "peers": [peer_of(e) for e in group if e is not entry]}

    for group in by_key.values():
        record(group, "same-series")
    for group in by_anilist.values():
        record(group, "same-anilist")
    return out


# ── pass 1: the filesystem ──

def _image_token(name: str) -> Optional[str]:
    m = _IMAGE_TOKEN_RE.match(name)
    return m.group(1) if m else None


def _is_chapter_dir(name: str, kind: str) -> bool:
    return kind == "dir" and (name.startswith("Chapter_") or name.startswith("ch_"))


def _walk_images(images_dir: str) -> Optional[list]:
    """scanImagesTree's raw material: [(chapterDirName, path, [(image, size, iso)])]
    in readdir order, or None when images/ cannot be read. A prose chapter has no
    images, only <n>.txt (aio-dl.py, grep none_dir); its text files stand in, so
    the series is listed at all."""
    try:
        listing = _readdir(images_dir)
    except OSError:
        return None
    out = []
    for name, kind in listing:
        if not _is_chapter_dir(name, kind):
            continue
        chapter_path = jsval.path_join(images_dir, name)
        try:
            inner = _readdir(chapter_path)
        except OSError:
            out.append((name, chapter_path, None))
            continue
        pages = []
        names = [fname for fname, fkind in inner if fkind == "file"]
        for fname in [f for f in names if _ext(f) in IMAGE_EXTENSIONS] or [f for f in names if _ext(f) == "txt"]:
            try:
                st = os.stat(jsval.path_join(chapter_path, fname))
                pages.append((fname, st.st_size, jsval.stat_iso(st.st_mtime_ns)))
            except OSError:
                pages.append((fname, None, None))
        out.append((name, chapter_path, pages))
    return out


def _read_ledger(path: str) -> Any:
    """JSON.parse of .aio_series.json or None; one retry, because aio-dl.py's
    fallback write (when the atomic swap is refused) rewrites in place and a
    read can land in the middle (series_ledger.py _write_atomic)."""
    if not os.path.exists(path):
        return None
    for attempt in (0, 1):
        try:
            return jsval.json_parse_file(path)
        except Exception:  # noqa: BLE001 - JSON.parse/readFileSync failures all mean "no ledger"
            if attempt == 0:
                continue
    return None


def _walk_folder(root: str, name: str) -> Optional[dict]:
    folder_path = jsval.path_join(root, name)
    try:
        contents = _readdir(folder_path)
    except OSError:
        return None
    files = []
    for item, kind in contents:
        if kind != "file" or item.startswith("."):
            continue
        ext = _ext(item)
        if ext not in OUTPUT_EXTENSIONS:
            continue
        file_path = jsval.path_join(folder_path, item)
        try:
            st = os.stat(file_path)
        except OSError:
            continue
        files.append({"name": item, "path": file_path, "ext": ext, "size": st.st_size,
                      "modifiedAt": jsval.stat_iso(st.st_mtime_ns)})
    images_dir = jsval.path_join(folder_path, "images")
    raw_volume_labels = []
    image_dirs = 0
    try:
        listing = _readdir(images_dir)
    except OSError:
        listing = []
    for d, kind in listing:
        if kind == "dir":
            n = parse_raw_volume_dir(d)
            if n is not None:
                raw_volume_labels.append(n)
        if _is_chapter_dir(d, kind):
            image_dirs += 1
    return {
        "name": name, "folderPath": folder_path, "files": files, "imagesDir": images_dir,
        "rawVolumeLabels": raw_volume_labels, "imageDirCount": image_dirs,
        # Deep walk only for image-only folders (library.js's rule: a walk of
        # every page is too slow to run on archive series).
        "tree": _walk_images(images_dir) if not files else None,
        "meta": _read_ledger(jsval.path_join(folder_path, ".aio_series.json")),
        "novelIndex": os.path.exists(jsval.path_join(folder_path, ".aio_novel.json")),
        "covers": [c for c in COVER_NAMES if os.path.exists(jsval.path_join(folder_path, c))],
    }


def walk(root: str) -> list:
    """Pass 1 for every series folder under *root*, in readdir order."""
    if not root or not os.path.exists(root):
        return []
    try:
        folders = _readdir(root)
    except OSError:
        return []
    out = []
    for name, kind in folders:
        if kind != "dir" or name.startswith("."):
            continue
        raw = _walk_folder(root, name)
        if raw is not None:
            out.append(raw)
    return out


# ── pass 2: ordering + entries ──

class _Ranks:
    """Collects string groups, then answers ranks after one collate call."""

    def __init__(self) -> None:
        self.groups: list = []

    def add(self, options: dict, strings: list) -> int:
        self.groups.append({"options": options, "strings": list(strings)})
        return len(self.groups) - 1

    def resolve(self, collate: Collate) -> None:
        answers = collate(self.groups) if self.groups else []
        if len(answers) != len(self.groups):
            raise RuntimeError("host.collate answered the wrong number of groups")
        self.maps = []
        for g, ranks in zip(self.groups, answers):
            if len(ranks) != len(g["strings"]):
                raise RuntimeError("host.collate answered the wrong number of ranks")
            self.maps.append(dict(zip(g["strings"], ranks)))

    def key(self, gid: int) -> Callable[[str], int]:
        return self.maps[gid].__getitem__


def _chapter_dir_cmp(rank: Callable[[str], int]):
    def cmp(a: str, b: str) -> int:
        na = jsval.parse_float(_image_token(a) if _image_token(a) is not None else "null")
        nb = jsval.parse_float(_image_token(b) if _image_token(b) is not None else "null")
        if na == na and nb == nb and na != nb:
            return -1 if na < nb else 1
        ra, rb = rank(a), rank(b)
        return -1 if ra < rb else 1 if ra > rb else 0
    return cmp


def _image_tree(raw_tree: Optional[list], ranks: _Ranks, gids: dict) -> dict:
    """scanImagesTree's result from the pass-1 walk and the collated ranks."""
    result = {"chapters": [], "chapterCount": 0, "imageCount": 0, "imageBytes": 0,
              "firstImagePath": None, "latestMtime": ""}
    if not raw_tree:
        return result
    by_name = {name: (path, pages) for name, path, pages in raw_tree}
    # jsval.sort, not sorted(): this comparator is inconsistent (number, else
    # localeCompare: Chapter_10 / ch_20 / ch_x cycle), so only V8's own
    # algorithm, fed the same readdir order, is guaranteed to reproduce
    # library.js's order (on name-ordered input CPython's happened to agree).
    names = jsval.sort(list(by_name), _chapter_dir_cmp(ranks.key(gids["dirs"])))
    for name in names:
        chapter_path, pages = by_name[name]
        if pages is None:
            continue
        page_rank = ranks.key(gids[("pages", name)])
        ordered = sorted(pages, key=lambda p: page_rank(p[0]))
        if not ordered:
            continue
        size, mtime = 0, ""
        for _, psize, iso in ordered:
            if psize is None:
                continue
            size += psize
            if iso > mtime:
                mtime = iso
        images = sum(1 for p in ordered if _ext(p[0]) in IMAGE_EXTENSIONS)  # 0 for prose
        if images and result["firstImagePath"] is None:
            result["firstImagePath"] = jsval.path_join(chapter_path, ordered[0][0])
        result["chapters"].append({"name": name, "path": chapter_path, "imageCount": images,
                                   "size": size, "mtime": mtime})
        result["chapterCount"] += 1
        result["imageCount"] += images
        result["imageBytes"] += size
        if mtime > result["latestMtime"]:
            result["latestMtime"] = mtime
    return result


def _entry(raw: dict, meta: Any, thumb_cache_dir: Optional[str], ranks: _Ranks, gids: dict) -> Optional[dict]:
    files = raw["files"]
    # A novel's folder before its first book: shown, so that it can be resumed or deleted.
    no_book = len(files) == 0 and raw["novelIndex"]
    is_image_only = len(files) == 0 and not no_book
    cover_pdf_path = next((f["path"] for f in files if f["ext"] == "pdf"), None)
    raw_volume_labels = raw["rawVolumeLabels"]
    image_count, cover_image_path, image_chapters = 0, None, None
    if is_image_only:
        tree = _image_tree(raw["tree"], ranks, gids)
        if tree["chapterCount"] == 0 and not raw_volume_labels:
            return None
        chapter_count = tree["chapterCount"]
        image_count = tree["imageCount"]
        total_size = tree["imageBytes"]
        cover_image_path = tree["firstImagePath"]
        image_chapters = tree["chapters"]
        last_modified: Any = tree["latestMtime"]
    else:
        chapter_count = raw["imageDirCount"]
        total_size = sum(f["size"] for f in files)
        last_modified = ""
        for f in files:
            if f["modifiedAt"] > last_modified:
                last_modified = f["modifiedAt"]

    vol_base = volume_file_base(jsval.get(meta, "title")) or volume_file_base(raw["name"])
    volume_labels_on_disk = list(raw_volume_labels)
    for f in files:
        n = parse_volume_number_from_name(f["name"], vol_base)
        if n is not None:
            volume_labels_on_disk.append(n)
    meta_or_empty = jsval.or_(meta, {})
    volume_numbers = sorted_labels(kind_view(meta_or_empty, "volume")["downloaded"] + volume_labels_on_disk)
    kinds = tracked_kinds(meta_or_empty, volume_files_present=len(volume_labels_on_disk) > 0)

    if is_image_only and not last_modified and jsval.truthy(jsval.get(meta, "last_downloaded_at")):
        last_modified = jsval.get(meta, "last_downloaded_at")
    if raw["covers"]:
        cover_image_path = jsval.path_join(raw["folderPath"], raw["covers"][0])

    thumb_path, web_cover_cached = None, False
    cover = jsval.get(meta, "cover")
    if jsval.truthy(cover) and thumb_cache_dir:
        candidate = cache_path(thumb_cache_dir, cover, "cover_")
        if os.path.exists(candidate):
            thumb_path, web_cover_cached = candidate, True
    if not thumb_path and cover_pdf_path and thumb_cache_dir:
        candidate = cache_path(thumb_cache_dir, cover_pdf_path)
        if os.path.exists(candidate):
            thumb_path = candidate

    file_rank = ranks.key(gids["files"])
    entry = {
        "title": raw["name"],
        "folderPath": raw["folderPath"],
        "files": sorted(files, key=lambda f: file_rank(f["name"])),
        "coverPdfPath": cover_pdf_path,
        "thumbPath": thumb_path,
        "webCoverCached": web_cover_cached,
        "chapterCount": chapter_count,
        "totalSize": total_size,
        "lastModified": last_modified,
        "seriesMeta": meta,
        "seriesKey": series_identity_key(meta),
        "anilistId": jsval.or_(jsval.get(meta, "anilist_id"), None),
        "isImageOnly": is_image_only,
        "imageCount": image_count,
        "coverImagePath": cover_image_path,
        "imageChapters": image_chapters,
        "volumeNumbers": volume_numbers,
        "volumeCount": len(volume_numbers),
        "trackedKinds": ["novel"] if no_book else kinds,
        **({"noBook": True} if no_book else {}),
    }
    archive = cover_archive(entry) if not thumb_path and thumb_cache_dir else None
    if archive:
        try:
            candidate = archive_thumb_path(thumb_cache_dir, archive)
            if os.path.exists(candidate):
                entry["thumbPath"] = candidate
        except OSError:
            pass  # deleted since the walk
    return entry


def build(raws: list, thumb_cache_dir: Optional[str], collate: Collate,
          log: Callable[[str], None] = lambda m: print(m, file=sys.stderr, flush=True)) -> list:
    """Pass 2 (+ the collate call) over walk()'s output → library.js entries."""
    ranks = _Ranks()
    per_folder = []
    for raw in raws:
        gids = {"files": ranks.add(NATURAL, [f["name"] for f in raw["files"]])}
        if raw["tree"]:
            gids["dirs"] = ranks.add(NUMERIC, [name for name, _, _ in raw["tree"]])
            for name, _, pages in raw["tree"]:
                if pages is not None:
                    gids[("pages", name)] = ranks.add(NUMERIC, [p[0] for p in pages])
        per_folder.append(gids)
    title_gid = ranks.add(NATURAL, [raw["name"] for raw in raws])
    ranks.resolve(collate)

    entries = []
    for raw, gids in zip(raws, per_folder):
        try:
            entry = _entry(raw, raw["meta"], thumb_cache_dir, ranks, gids)
        except (TypeError, ValueError) as e:
            log(f"[library] {raw['folderPath']}: .aio_series.json could not be used ({e}); listed without it")
            entry = _entry(raw, None, thumb_cache_dir, ranks, gids)
        if entry is not None:
            entries.append(entry)

    title_rank = ranks.key(title_gid)
    entries.sort(key=lambda e: title_rank(e["title"]))
    duplicates = find_duplicate_series(entries)
    for entry in entries:
        dup = duplicates.get(entry["folderPath"])
        if dup:
            entry["duplicate"] = dup
    return entries


def scan_library(root: str, thumb_cache_dir: Optional[str], collate: Collate) -> list:
    return build(walk(root), thumb_cache_dir, collate)
