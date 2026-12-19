"""Our EPUB books: written, read back, and recovered (the `codec` of novels/store.py).

The book is the only place the text lives, so each one describes itself:
- META-INF/aio-novel.json, the manifest: what novels/store.py Book holds, plus for
  each chapter its record, page, checksums (CRC-32 of the page and its pictures),
  headings, and the lines the cleaner removed.
- each chapter page repeats its record in <meta name="aio-unit">, and its text sits
  in <section id="aio.<uid>.<rev>.<hash>">. The first survives a damaged zip
  directory or manifest, the second also most converters.

Reading is cheap: a page and pictures whose checksums match the manifest are
unchanged, so their hash is the recorded one. Only a page someone edited is parsed.
Writing is cheap: an unchanged page or picture is copied as compressed bytes.

Kinds of file `read` tells apart:
  ours               Book, pages edited by hand included
  ours and damaged   raises Damaged with every chapter that can still be read
  rebuilt elsewhere  (manifest gone, section ids left) Book(converted=True)
  anything else      None

What the user put into a book stays in it: edited pages, also under another file
name; pages of their own, at their place in the reading order; any other file; and
metadata fields. `_Source.extras` finds these, novels/store.py decides which book
they go to, and `_spare` there keeps the old file when something did not get through.

Depends on novels/text.py and novels/store.py; stdlib only, so metadata_editor.py
and the app core can import it. metadata_editor.py edits content.opf and
EPUB/images/cover.jpg of these books: their names are fixed.
"""
from __future__ import annotations

import errno
import functools
import json
import os
import posixpath
import re
import struct
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import OrderedDict
from dataclasses import dataclass
from html import escape, unescape
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote

from novels import text as T
from novels.store import Book, Copy, Damaged, DEFAULT_SETTINGS, INDEX, Stale

MANIFEST = "META-INF/aio-novel.json"
OPF = "EPUB/content.opf"
COVER = "EPUB/images/cover.jpg"
CSS = "EPUB/style.css"
FORMAT = 1
_FIXED = {"mimetype", "META-INF/container.xml", MANIFEST, OPF, COVER, CSS, "EPUB/nav.xhtml", "EPUB/toc.ncx",
          "EPUB/cover.xhtml"}
META_KEYS = ("title", "authors", "description", "tags", "publisher", "cover")
# Book.meta also has "language" and "more" (other metadata elements, one per line)
# when the user gave the book such.

# They describe the bytes of the one file they are in.
_BOUND = {"META-INF/signatures.xml", "META-INF/encryption.xml", "META-INF/rights.xml"}
# What a zip member raises that cannot be read, short of the disk itself failing.
_BROKEN = (zipfile.BadZipFile, zlib.error, EOFError, struct.error, NotImplementedError, RuntimeError)
_PAGES = (".xhtml", ".html", ".htm")
_DC, _OPFNS = "{http://purl.org/dc/elements/1.1/}", "{http://www.idpf.org/2007/opf}"
_FIELDS = (("title", "title"), ("authors", "creator"), ("description", "description"), ("tags", "subject"),
           ("publisher", "publisher"))

_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".gif": "image/gif", ".webp": "image/webp",
          ".svg": "image/svg+xml", ".avif": "image/avif", ".css": "text/css", ".xhtml": "application/xhtml+xml",
          ".html": "application/xhtml+xml", ".ttf": "font/ttf", ".otf": "font/otf", ".woff": "font/woff",
          ".woff2": "font/woff2"}

_CONTAINER = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
<rootfiles><rootfile full-path="EPUB/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>
"""

# No font, size or colour: those are the reader's to choose.
_STYLE = """body { margin: 0 4%; line-height: 1.5; }
p { margin: 0; text-indent: 1.2em; }
h2 { margin: 2em 0 1.5em; text-align: center; line-height: 1.25; }
h3 { margin: 2em 0 1em; text-align: center; line-height: 1.25; }
h2 + section > p:first-child, h3 + p { text-indent: 0; }
figure { margin: 1em 0; text-align: center; page-break-inside: avoid; }
img { max-width: 100%; max-height: 100%; }
figcaption { font-size: 0.85em; }
p.break { margin: 1em 0; text-align: center; text-indent: 0; }
p.quote, p.note { margin: 0.8em 1.5em; text-indent: 0; }
p.note { font-size: 0.9em; }
div.system, div.window { margin: 1em 0.5em; padding: 0.6em 0.8em; border: 1px solid; }
div.system p, div.window p { text-indent: 0; }
p.constellation, p.outerGod { text-indent: 0; font-style: italic; }
.aio-gap { margin-top: 30%; text-align: center; text-indent: 0; }
.cover { margin: 0; text-align: center; }
"""
_STYLE_CRC = zlib.crc32(_STYLE.encode())

_PAGE = """<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="{lang}" xml:lang="{lang}">
<head><title>{title}</title>{head}<link rel="stylesheet" type="text/css" href="{css}"/></head>
<body>{body}</body></html>
"""


@dataclass
class Raw:
    """A chapter as it sits in a book on disk."""
    path: str
    uid: str


@dataclass
class Loose:
    """A chapter page whose book cannot be opened normally any more."""
    page: bytes
    assets: Dict[str, bytes]  # full member name -> bytes
    entry: dict


@dataclass
class _Entry:
    """One chapter in the book being written."""
    uid: str
    file: str
    data: Optional[bytes]        # None: copy the member as it is from `zip`
    zip: Optional["_Source"]
    info: dict


def _text(v: Any) -> str:
    """A metadata value as content.opf gives it back."""
    if isinstance(v, (list, tuple)):
        v = ", ".join(str(x).replace(",", " ").strip() for x in v if str(x).strip())
    s = T.xml_safe(v).replace("\r\n", "\n").replace("\r", "\n")
    return "\n".join(re.sub(r"[ \t]+", " ", line).strip() for line in s.split("\n")).strip()


def _plain(rec: dict) -> dict:
    """The record without what only says where it is filed."""
    return {k: v for k, v in rec.items() if k not in ("part", "layout")}


def _json(v: Any) -> str:
    """For an attribute of a page. Letters XML cannot hold (a site's id may have any)
    become JSON escapes: the record stays the same, the page stays readable."""
    s = json.dumps(v, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return re.sub("[\\ud800-\\udfff\\ufffe\\uffff]", lambda m: f"\\\\u{ord(m[0]):04x}", s)


def _element(el: ET.Element) -> Optional[str]:
    """A metadata element the user or their program added, as text; None for what is
    ours or means nothing without the rest of its file."""
    attrs, text = "", _text(el.text)
    for k, v in el.attrib.items():
        k = k.replace(_OPFNS, "opf:")
        if k != "id" and "{" not in k:
            attrs += f' {k}="{escape(T.xml_safe(v))}"'
    if el.tag == _OPFNS + "meta":
        if el.get("refines") or el.get("name") == "cover" or el.get("property") == "dcterms:modified":
            return None
        return f"<meta{attrs}>{escape(text, quote=False)}</meta>".replace("\n", " ")
    if not isinstance(el.tag, str) or not el.tag.startswith(_DC) or not text:
        return None
    tag = el.tag[len(_DC):]
    if tag in ("language", *(t for _k, t in _FIELDS)) or text.startswith("urn:aio:"):
        return None
    return f"<dc:{tag}{attrs}>{escape(text, quote=False)}</dc:{tag}>".replace("\n", " ")


class _Source:
    """An open book and its manifest."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._renamed: Optional[Dict[str, str]] = None
        self._opf: Any = False
        self.z = zipfile.ZipFile(path)
        try:
            self.names = {i.filename: i for i in self.z.infolist()}
            self.man = json.loads(self.z.read(MANIFEST).decode("utf-8", "surrogatepass")) if MANIFEST in self.names else None
            self.entries = {e["rec"]["uid"]: e for e in (self.man or {}).get("units", ())}
        except BaseException:
            self.z.close()
            raise

    def crc(self, name: str) -> Optional[int]:
        info = self.names.get(name)
        return info.CRC if info else None

    def page(self, uid: str) -> Optional[str]:
        """The chapter's page: where we put it, or where a program that renames files
        (Sigil) has it now. None: the user took the chapter out."""
        file = self.entries[uid]["file"]
        if file in self.names:
            return file
        if self._renamed is None:
            strong, weak, ours = {}, {}, set(self.man["files"])
            for name in self.names:
                if name in ours or not name.lower().endswith(_PAGES):
                    continue
                try:
                    parts, metas = T.read(self.z.read(name).decode("utf-8", "replace"))
                    marks = {m[1] for m, _b in parts if m and not isinstance(m, str)}
                    if len(marks) == 1:
                        strong.setdefault(marks.pop(), name)
                    elif not marks and "aio-unit" in metas:
                        weak.setdefault(json.loads(metas["aio-unit"])["uid"], name)
                except (*_BROKEN, ValueError, KeyError, TypeError):
                    continue
            self._renamed = {**weak, **strong}
        return self._renamed.get(uid)

    def opf(self) -> Tuple[str, Optional[ET.Element]]:
        """(member name, parsed) of the package file; None when it cannot be read."""
        if self._opf is False:
            name, root = OPF, None
            try:
                found = re.search(rb'full-path\s*=\s*["\']([^"\']+)', self.z.read("META-INF/container.xml"))
                name = unescape(found[1].decode("utf-8")) if found else OPF
            except (*_BROKEN, KeyError, ValueError):
                name = next((n for n in self.names if n.lower().endswith(".opf")), OPF)
            try:
                root = ET.fromstring(self.z.read(name))
            except (*_BROKEN, KeyError, ValueError, ET.ParseError):
                pass
            self._opf = name, root
        return self._opf

    def items(self) -> Tuple[List[str], List[str]]:
        """(the pages in reading order, the tables of contents), as member names."""
        name, root = self.opf()
        if root is None:
            return [], []
        base, at, tocs = posixpath.dirname(name), {}, []
        for i in root.iter(_OPFNS + "item"):
            member = posixpath.normpath(posixpath.join(base, unquote(i.get("href", ""))))
            at[i.get("id")] = member
            if i.get("media-type") == "application/x-dtbncx+xml" or "nav" in i.get("properties", "").split():
                tocs.append(member)
        return [at[r.get("idref")] for r in root.iter(_OPFNS + "itemref") if at.get(r.get("idref")) in self.names], tocs

    def extras(self, carried: Any = ()) -> Dict[str, list]:
        """Book.extra. `carried`: pictures that go with an edited chapter anyway."""
        spine, tocs = self.items()
        ours = {*self.man["files"], *_FIXED, *tocs, *carried, self.opf()[0]}
        pages = {self.page(u): u for u in self.entries}
        place, last = {}, ""
        for name in spine:
            last = pages.get(name, last)
            place[name] = last
        out = {n: [self.crc(n), False if n in _BOUND else place.get(n)]
               for n in self.names if n not in ours and n not in pages and not n.endswith("/")}
        if CSS in self.names and self.crc(CSS) != self.man["css"]:
            out[CSS] = [self.crc(CSS), False]
        if COVER in self.names and f"{self.crc(COVER):08x}" != self.man["written"].get("cover"):
            out[COVER] = [self.crc(COVER), False]
        return out

    def contents(self) -> Dict[str, str]:
        """member -> its title in the book's table of contents."""
        out: Dict[str, str] = {}
        for toc in self.items()[1]:
            try:
                root = ET.fromstring(self.z.read(toc))
            except (*_BROKEN, KeyError, ET.ParseError):
                continue
            for a in root.iter("{http://www.w3.org/1999/xhtml}a"):
                at = posixpath.normpath(posixpath.join(posixpath.dirname(toc), unquote(a.get("href", "").split("#")[0])))
                out.setdefault(at, " ".join("".join(a.itertext()).split()))
        return out

    def compressed(self, name: str) -> Tuple[zipfile.ZipInfo, bytes]:
        info = self.names[name]
        fp = self.z.fp
        fp.seek(info.header_offset)
        head = fp.read(30)
        skip = sum(struct.unpack("<HH", head[26:30]))
        fp.seek(info.header_offset + 30 + skip)
        return info, fp.read(info.compress_size)


class _Writer:
    """zipfile with two additions: a compressed member can be copied as it is, and
    each name is written once. Dates are fixed, so equal books are equal files."""
    _DATE = (1980, 1, 1, 0, 0, 0)

    def __init__(self, fh: Any) -> None:
        self.z = zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED, compresslevel=6)
        self.crcs: Dict[str, int] = {}

    def add(self, name: str, data: Any) -> None:
        data = data.encode("utf-8", "surrogatepass") if isinstance(data, str) else data
        info = zipfile.ZipInfo(name, self._DATE)
        packed = name == "mimetype" or posixpath.splitext(name)[1].lower() in (".jpg", ".jpeg", ".png", ".webp", ".avif", ".gif")
        info.compress_type = zipfile.ZIP_STORED if packed else zipfile.ZIP_DEFLATED
        self.z.writestr(info, data)
        self.crcs[name] = zlib.crc32(data)

    def copy(self, src: _Source, name: str, to: str) -> None:
        old, data = src.compressed(name)
        if old.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            return self.add(to, src.z.read(name))
        info = zipfile.ZipInfo(to, self._DATE)
        info.compress_type, info.CRC = old.compress_type, old.CRC
        info.compress_size, info.file_size = old.compress_size, old.file_size
        z = self.z
        z.fp.seek(z.start_dir)
        info.header_offset = z.fp.tell()
        z.fp.write(info.FileHeader(False))
        z.fp.write(data)
        z.start_dir = z.fp.tell()
        z.filelist.append(info)
        z.NameToInfo[to] = info
        z._didModify = True
        self.crcs[to] = old.CRC


def _refs(blocks: list, page: str) -> Dict[str, str]:
    """A page's pictures: address as written -> member name."""
    base = posixpath.dirname(page)
    out = {}
    for b in blocks:
        if b[0] == "img" and "://" not in b[1] and not b[1].startswith("data:"):
            out[b[1]] = posixpath.normpath(posixpath.join(base, unquote(b[1].split("#")[0])))
    return out


def _own(xhtml: str, uid: str, label: str) -> list:
    """The blocks of chapter `uid` in its page: all but the heading we put there, so
    that a changed heading or a note typed above the text is seen as an edit."""
    blocks, start = [], True  # start: before the chapter's section
    title = T.canon([["h", "", label, []]])
    for mark, some in T.read(xhtml)[0]:
        if mark and not isinstance(mark, str):
            if mark[1] != uid:
                continue
            start = False
        for b in some:
            if start and title and b[0] == "h" and b[2] == title[0][2]:
                title = []
                continue
            blocks.append(b)
    return blocks


_ADDRESS = re.compile(r"""(\b(?:src|href)\s*=\s*)(?:"([^"]*)"|'([^']*)')""")


def _readdress(xhtml: str, was: str, now: str, moved: Dict[str, str]) -> str:
    """The page `was` as it must read when it becomes `now` and the members in `moved`
    (old name -> new) have moved. Addresses stay as written where nothing changed."""
    a, b = posixpath.dirname(was), posixpath.dirname(now)

    def fix(m: "re.Match[str]") -> str:
        raw = unescape(m[2] if m[2] is not None else m[3])
        path, sep, tail = raw.partition("#")
        if not path or path.startswith("/") or re.match(r"[a-z][a-z0-9+.-]*:", path, re.I):
            return m[0]
        member = posixpath.normpath(posixpath.join(a, unquote(path)))
        to = moved.get(member, member)
        if to == member and a == b:
            return m[0]
        return f'{m[1]}"{escape(quote(posixpath.relpath(to, b or ".")) + sep + tail)}"'
    return re.sub(r"<[a-zA-Z][^>]*>", lambda t: _ADDRESS.sub(fix, t[0]), xhtml)


def _heads(xhtml: str) -> list:
    return [[m[1], " ".join(unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", " ", m[2]))).split())]
            for m in re.finditer(r'<h3 id="(s\d+)">(.*?)</h3>', xhtml, re.S)]


def seal(body: T.Body) -> str:
    """Brings `body` into canonical form and returns its hash, taken from the page it
    becomes, so it is by construction what reading that page back gives."""
    body.blocks = T.canon(body.blocks)
    blocks = T.read(T.render(body.blocks)[0])[0][0][1]
    return T.digest(blocks, lambda s: zlib.crc32(body.assets[s]))


@functools.lru_cache(maxsize=4)
def _tails(index: str, _stamp: Tuple[int, int]) -> frozenset:
    """Every chapter and volume name in a series' index (novels/store.py INDEX)."""
    with open(index, encoding="utf-8", errors="surrogatepass") as fh:
        units = json.load(fh)["units"].values()
    infos = [u.get("info") or {} for u in units]
    return frozenset(_text(i.get(k)) for i in infos for k in ("label", "volume") if i.get(k))


def is_generated_title(path: str, title: str) -> bool:
    """`title` is what we called one of the books of this novel ("X - Part 003",
    "X - Volume 2"), not something the user typed. Used by metadata_editor.py."""
    try:
        src = _Source(path)
        try:
            man = src.man
            names = {man["shown"], *(_text(s.get("title")) for s in (man["written"], man["settings"]) if s.get("title"))}
        finally:
            src.z.close()
        if man["slot"] == "book":
            return False
        if title == man["shown"]:
            return True
        tails = [title[len(n) + 3:] for n in names if title.startswith(f"{n} - ")]
        if any(re.fullmatch(r"Part \d{3,}", t) for t in tails):
            return True
        for folder in (os.path.dirname(path), os.path.dirname(os.path.dirname(path))):  # or Chapters/
            index = os.path.join(folder, INDEX)
            if tails and os.path.exists(index):
                st = os.stat(index)
                return any(t in _tails(index, (st.st_size, st.st_mtime_ns)) for t in tails)
    except (OSError, KeyError, TypeError, ValueError, AttributeError, *_BROKEN):
        pass
    return False


class Epub:
    """`title`: the series title, for file names and for the title inside a split
    book. `covers`: new cover pictures by the checksum used in Book.meta."""
    ext = ".epub"
    _OPEN = 4

    def __init__(self, title: str, *, language: str = "en", series: str = "", source: str = "",
                 sanitize: Any = None) -> None:
        self.title, self.language, self.series, self.source = title, language, series, source
        self.covers: Dict[str, bytes] = {}
        self.late_cover: Any = lambda: None
        self._sanitize = sanitize or (lambda s: re.sub(r'[\\/*?:"<>|]', "", s))
        self._books: "OrderedDict[str, _Source]" = OrderedDict()

    def add_cover(self, jpeg: bytes) -> str:
        key = f"{zlib.crc32(jpeg):08x}"
        self.covers[key] = jpeg
        return key

    def close(self) -> None:
        while self._books:
            self._books.popitem()[1].z.close()

    def _open(self, path: str) -> _Source:
        """Kept open between chapters; `close` before anything moves the file."""
        src = self._books.pop(path, None)
        if src is None:
            try:
                src = _Source(path)
            except (zipfile.BadZipFile, zlib.error, KeyError, ValueError, OSError) as e:
                raise Stale(path) from e
        self._books[path] = src
        while len(self._books) > self._OPEN:
            self._books.popitem(last=False)[1].z.close()
        return src

    def cover_of(self, path: str) -> Optional[bytes]:
        """The cover inside one of our books."""
        src = self._open_if_whole(path)
        return src.z.read(COVER) if src and src.crc(COVER) is not None else None

    def _open_if_whole(self, path: str) -> Optional[_Source]:
        try:
            return self._open(path) if path else None
        except Stale:
            return None  # a damaged book: its chapters were read another way

    # -- names ------------------------------------------------------------

    def _stem(self, title: str, tail: str = "") -> str:
        """A file name from any title. `tail` tells the books of a series apart, so a
        long title is cut before it. Android and Linux count a name in bytes."""
        def cut(s: str, chars: int, size: int) -> str:
            s = re.sub(r"\s+", " ", self._sanitize(T.xml_safe(s)))
            return s[:chars].encode("utf-8")[:size].decode("utf-8", "ignore")
        # The sanitizer may trim the space a tail starts with.
        tail = " " + cut(tail, 60, 90).strip(" .") if tail else ""
        s = cut(title, 110 - len(tail), 200 - len(tail.encode("utf-8"))).rstrip(" .") + tail
        # " Ch 5" and a final "Vol.5" are how the comic side reads a number from a
        # file name (library_state.CHAPTER_FILE_RE, item_kinds.VOLUME_FILE_RE).
        s = re.sub(r"(?i)\bCh[ _.](?=\d)", "Ch-", s)
        s = re.sub(r"(?i)\bVol\.(?=\d+(?:~\d+)?$)", "Vol ", s)
        # store.py passes over names with a leading dot: they are programs' own files.
        s = s.strip(" .") or "novel"
        return s + "_" if re.fullmatch(r"(?i)con|prn|aux|nul|com\d|lpt\d", s) else s

    def _slot_title(self, slot: str, title: str, label: str = "") -> str:
        kind, _, which = slot.partition(":")
        return {"book": title, "part": f"{title} - Part {which.zfill(3)}",
                "vol": f"{title} - {which}" if which else title, "ch": f"{title} - {label}"}[kind]

    def name(self, slot: str, rec: Optional[dict]) -> str:
        if rec is not None:  # led by the sort key, so any program lists them in order
            return self._stem(f"{rec['key']} {(rec.get('info') or {}).get('label', '')}".strip())
        if slot.startswith("vol:"):
            slot = "vol:" + re.sub(r"\d+", lambda m: m[0].zfill(2), slot[4:], count=1)
        return self._stem(self.title, self._slot_title(slot, ""))

    # -- reading ----------------------------------------------------------

    def fetch(self, path: str, uid: str) -> Raw:
        return Raw(path, uid)

    def blocks(self, c: Copy) -> list:
        """A copy's text, to compare with; its pictures keep whatever address they have.
        The book stays open: `close`."""
        got = c.fetch()
        if isinstance(got, T.Body):
            return got.blocks
        if isinstance(got, Raw):
            src = self._open(got.path)
            page = src.page(got.uid) if got.uid in src.entries else None
            if page is None:
                raise Stale(got.path)
            data, entry = src.z.read(page), src.entries[got.uid]
        else:
            data, entry = got.page, got.entry
        return _own(data.decode("utf-8", "replace"), c.rec["uid"], entry["label"])

    def read(self, path: str) -> Optional[Book]:
        self.close()
        try:
            src = _Source(path)
        except (zipfile.BadZipFile, KeyError, ValueError, NotImplementedError, zlib.error):
            return self._salvage(path)
        try:
            if src.man is None:
                return self._converted(src)
            if not isinstance(src.man, dict):
                return self._salvage(path)
            if src.man.get("format") != FORMAT:
                raise OSError(f"{path} was written by a newer version of this app")
            try:
                return self._ours(src)
            except (KeyError, TypeError, ValueError, AttributeError):
                return self._salvage(path)
        finally:
            src.z.close()

    def _ours(self, src: _Source) -> Book:
        m = src.man
        damaged = False
        units: Dict[str, Copy] = {}

        def whole(name: str) -> bool:
            try:
                src.z.read(name)
                return True
            except _BROKEN:
                return False
            except OSError as e:
                if e.errno == errno.EINVAL:  # a broken directory sends the reader nowhere
                    return False
                raise  # a network drive that went away is no damage

        carried: set = set()
        for e in m["units"]:
            uid, page = e["rec"]["uid"], src.page(e["rec"]["uid"])
            if page is None:
                continue
            same = src.crc(page) == e["crc"] and all(src.crc(n) == c for n, c in e["assets"])
            if not all(whole(n) for n in (page, *(n for n, _c in e["assets"])) if n in src.names):
                damaged = True
                continue
            hash_ = e["rec"]["hash"]
            if not same:
                hash_, pictures = self._look(src, page, uid, e["label"])
                carried.update(pictures)
            units[uid] = Copy(e["rec"], hash_, lambda u=uid, p=src.path: Raw(p, u), src.path)
        meta = self._meta(src, m)
        book = Book(m["slot"], m["layout"], m["gen"], m["settings"], units, m["dead"], m["gaps"], meta, m["written"],
                    extra=src.extras(carried))
        if damaged:
            raise Damaged(book)
        return book

    @staticmethod
    def _look(src: _Source, page: str, uid: str, label: str) -> Tuple[str, List[str]]:
        """(hash, pictures) of a page someone changed."""
        blocks = _own(src.z.read(page).decode("utf-8", "replace"), uid, label)
        refs = _refs(blocks, page)
        return T.digest(blocks, lambda s: src.crc(refs.get(s, "")) or s), list(refs.values())

    @staticmethod
    def _meta(src: _Source, m: dict) -> dict:
        """What content.opf says now, in the terms of `written`. A title the app made
        for a part or volume stands for the series title."""
        out = dict(m["written"])
        root = src.opf()[1]
        fields = root.find(_OPFNS + "metadata") if root is not None else None
        if fields is None:
            return out
        got: Dict[str, List[str]] = {}
        more = []
        for el in fields:
            if isinstance(el.tag, str) and el.tag.startswith(_DC):
                got.setdefault(el.tag[len(_DC):], []).append(_text(el.text))
            line = _element(el)
            if line and line != m["source"]:
                more.append(line)
        if more:
            out["more"] = "\n".join(more)
        if got.get("language", [""])[0] not in ("", m["lang"]):
            out["language"] = got["language"][0]
        for key, tag in _FIELDS:
            val = ", ".join(filter(None, got.get(tag, ())))
            if key == "title" and val == m["shown"]:
                continue
            if val != out.get(key, ""):
                out[key] = val
        crc = src.crc(COVER)
        if crc is not None or out.get("cover"):
            out["cover"] = f"{crc:08x}" if crc is not None else ""
        return out

    def _converted(self, src: _Source) -> Optional[Book]:
        pages = src.items()[0] or [n for n in src.names if n.lower().endswith(_PAGES)]
        root = src.opf()[1]
        if root is not None and self._foreign(ET.tostring(root, encoding="unicode")):
            return None
        parts: Dict[str, Tuple[Any, list, Dict[str, str]]] = {}
        recs: Dict[str, dict] = {}
        now = None
        for page in pages:
            try:
                data = src.z.read(page)
            except _BROKEN:
                continue
            if now is None and b"aio." not in data:
                continue
            read, metas = T.read(data.decode("utf-8", "replace"))
            try:
                rec = json.loads(metas.get("aio-unit", "{}"))
                recs.setdefault(rec["uid"], rec)
            except (ValueError, KeyError, TypeError):
                pass
            above: list = []  # what someone typed between our heading and the text
            for mark, blocks in read:
                if isinstance(mark, str):
                    now, above = None, blocks[1:] if mark.startswith("aio-t.") else []
                elif mark:
                    now, blocks, above = mark[1], above + blocks, []
                    parts.setdefault(now, (mark, [], {}))
                if now:
                    for b in blocks:
                        if b[0] == "img":
                            b[1] = parts[now][2].setdefault(b[1], _refs([b], page).get(b[1], ""))
                        parts[now][1].append(b)
        if not parts:
            return None
        units = {}
        for uid, (mark, blocks, _r) in parts.items():
            blocks = [b for b in T.canon(blocks) if b[0] != "img" or b[1] in src.names]
            h = T.digest(blocks, lambda s: src.crc(s) or s)
            rec = {**recs.get(uid, {}), "uid": uid, "rev": int(mark[2]), "hash": mark[3]}
            # A converter changes markup, not letters: the same letters are not an edit.
            units[uid] = Copy(rec, mark[3] if T.same_text(h, mark[3]) else h,
                              lambda b=blocks, p=src.path: self._import(p, b), src.path, real=h)
        return Book("", 0, 0, {**DEFAULT_SETTINGS, "rev": -1}, units, converted=True)

    def _foreign(self, opf: str) -> bool:
        """The package file names another novel of ours (its manifest is gone)."""
        found = re.search(r"urn:aio:(.+?):(?:book|part:|vol:|ch:)", unescape(opf))
        return bool(self.series and found and found[1] != self.series)

    @staticmethod
    def _import(path: str, blocks: list) -> T.Body:
        with zipfile.ZipFile(path) as z:
            names = {b[1]: f"{n:03d}{posixpath.splitext(b[1])[1].lower()}"
                     for n, b in enumerate(b for b in blocks if b[0] == "img")}
            assets = {new: z.read(old) for old, new in names.items()}
        return T.Body([["img", names[b[1]], *b[2:]] if b[0] == "img" else b for b in blocks], assets)

    def _salvage(self, path: str) -> Optional[Book]:
        """Chapters out of a file whose directory or manifest is unusable: walk the
        members' own headers and trust each page by its checksum and its record."""
        with open(path, "rb") as fh:
            data = fh.read()
        members: Dict[str, bytes] = {}
        at = data.find(b"PK\x03\x04")
        while at >= 0:
            nxt = data.find(b"PK\x03\x04", at + 4)
            try:
                flags, method, _t, _d, crc, size, _full, n, x = struct.unpack("<HHHHIIIHH", data[at + 6:at + 30])
                name = data[at + 30:at + 30 + n].decode("utf-8")
                body = data[at + 30 + n + x:]
                if method == zipfile.ZIP_DEFLATED:
                    body = zlib.decompressobj(-15).decompress(body)
                elif method == zipfile.ZIP_STORED and not flags & 8:
                    body = body[:size]
                else:
                    raise ValueError
                # With flag 8 the header holds no checksum; the record's hash decides.
                if flags & 8 or zlib.crc32(body) == crc:
                    members[name] = body
            except (struct.error, zlib.error, ValueError, UnicodeDecodeError):
                pass
            at = nxt
        if self._foreign(members.get(OPF, b"").decode("utf-8", "replace")):
            return None
        units: Dict[str, Copy] = {}
        for name, page in members.items():
            if b"aio-unit" not in page:
                continue
            xhtml = page.decode("utf-8", "replace")
            try:
                rec = json.loads(T.read(xhtml)[1]["aio-unit"])
                label = (rec.get("info") or {}).get("label", "")
                blocks = _own(xhtml, rec["uid"], label)
                refs = _refs(blocks, name)
                assets = {n: members[n] for n in refs.values()}
                h = T.digest(blocks, lambda s: zlib.crc32(assets[refs[s]]) if s in refs else s)
                rec["rev"], rec["hash"]
            except (KeyError, ValueError, TypeError):
                continue
            if "</html>" not in xhtml:
                continue
            entry = {"rec": rec, "file": name, "removed": [], "label": label}
            units[rec["uid"]] = Copy(rec, h, lambda p=page, a=assets, e=entry: Loose(p, a, e), path)
        if not units and MANIFEST not in members:
            return None
        raise Damaged(Book("", 0, 0, {**DEFAULT_SETTINGS, "rev": -1}, units) if units else None)

    # -- writing ----------------------------------------------------------

    def write(self, path: str, book: Book) -> None:
        try:
            with open(path, "wb") as fh:
                w = _Writer(fh)
                try:
                    self._compose(w, book)
                    w.z.close()
                except BaseException:
                    w.z.fp = None  # or its destructor writes to the closed file
                    raise
                fh.flush()
                os.fsync(fh.fileno())
        except _BROKEN as e:
            raise Stale(path) from e  # a source book is damaged inside: read it again properly
        finally:
            self.close()

    def _compose(self, w: _Writer, book: Book) -> None:
        w.add("mimetype", "application/epub+zip")
        w.add("META-INF/container.xml", _CONTAINER)
        base = self._open_if_whole(book.base)
        cover = self._cover(book, base)
        if cover is not None:
            w.add(COVER, cover)
            w.add("EPUB/cover.xhtml", self._page("Cover", '<div class="cover" id="aio-cover">'
                                                 '<img src="images/cover.jpg" alt="Cover"/></div>', "style.css"))
        entries: List[_Entry] = []
        for uid, c in book.units.items():
            e = self._chapter(w, c)
            entries.append(e)
            if e.data is None:
                w.copy(e.zip, e.info.pop("from"), e.file)
            else:
                w.add(e.file, e.data)
            e.info["crc"] = w.crcs[e.file]
        ours = set(w.crcs)
        pages = self._extras(w, book)
        extra = set(w.crcs) - ours
        base = self._open_if_whole(book.base)  # _open closes the least recent
        if base and base.man and CSS in base.names and base.crc(CSS) != base.man["css"]:
            w.copy(base, CSS, CSS)
        else:
            w.add(CSS, _STYLE)

        toc: List[tuple] = []  # (address, title, [(address, heading)])
        spine: List[Tuple[str, str]] = []

        def place(uids: Any) -> None:
            for uid in uids:
                for name, title in pages.pop(uid, ()):
                    rel = posixpath.relpath(name, "EPUB")
                    spine.append((f"e{len(spine)}", rel))
                    if title:
                        toc.append((quote(rel), title, []))
        place([""])
        gaps = sorted([list(g) for g in book.gaps], key=lambda g: g[0])
        for e in entries:
            before = []
            while gaps and gaps[0][0] < e.info["rec"]["key"]:
                before.append(gaps.pop(0))
            if before:
                spine.append(self._gap(w, before, toc))
            rel = e.file[len("EPUB/"):]
            spine.append((f"c{e.uid}", rel))
            toc.append((rel, e.info["label"] or "Untitled", [(f"{rel}#{i}", h) for i, h in e.info["heads"]]))
            place([e.uid])
        place(list(pages))  # the chapter they followed has left the book
        label = entries[0].info["label"] if entries else ""
        shown = self._slot_title(book.slot, book.meta.get("title") or self.title, label)
        if book.meta.get("title") != book.written.get("title"):
            shown = book.meta.get("title") or self.title
        if len(toc) == 1 and not toc[0][2]:
            toc[0] = (toc[0][0], toc[0][1] if book.slot.startswith("ch:") else shown, [])
        w.add("EPUB/nav.xhtml", self._nav(toc))
        w.add("EPUB/toc.ncx", self._ncx(toc, shown, book))
        w.add(OPF, self._opf(w, book, shown, spine, cover is not None))
        w.add(MANIFEST, json.dumps({
            "format": FORMAT, "slot": book.slot, "layout": book.layout, "gen": book.gen, "settings": book.settings,
            "units": [e.info for e in entries], "dead": book.dead, "gaps": book.gaps, "written": book.written,
            "shown": _text(shown), "lang": self.language, "source": self._source_line(), "css": _STYLE_CRC, "files": sorted(n for n in w.crcs if n not in extra),
        }, ensure_ascii=False, separators=(",", ":")))

    def _extras(self, w: _Writer, book: Book) -> Dict[str, List[Tuple[str, str]]]:
        """Copies what the user added (Book.sources). Returns their pages by the
        chapter they follow: uid -> [(member, title in the contents or "")]."""
        pages: Dict[str, List[Tuple[str, str]]] = {}
        taken: Dict[str, int] = {}  # name in the new book -> checksum of what asked for it
        placed: Dict[str, str] = {}  # page in the new book -> the chapter it follows
        for path, names in book.sources:
            src = self._open_if_whole(path)
            if src is None or not src.man:
                continue
            extras, moved = src.extras(), {}
            for uid in src.entries:
                page = src.page(uid)
                if page and page != f"EPUB/text/{uid}.xhtml":
                    moved[page] = f"EPUB/text/{uid}.xhtml"
            todo: Dict[str, str] = {}
            titles = src.contents() if any(isinstance(e[1], str) for e in extras.values()) else {}
            order = {n: i for i, n in enumerate(src.items()[0])}
            # Pages last (see below), and as they follow each other in the book.
            for name in sorted(names, key=lambda n: (n.lower().endswith(_PAGES), order.get(n, -1))):
                if name not in extras or name in _FIXED or name in _BOUND:
                    continue  # the cover and the style go their own ways
                crc, after = src.crc(name), extras[name][1]
                if moved and name.lower().endswith(_PAGES):
                    # Two equal pages that show different pictures are two pages.
                    page = src.z.read(name).decode("utf-8", "replace")
                    now = _readdress(page, name, name, moved)
                    crc = crc if now == page else zlib.crc32(now.encode("utf-8", "surrogatepass"))
                stem, ext = posixpath.splitext(name)
                to, k = name, 0
                # One file can stand at one place of the reading order only.
                while taken.get(to, w.crcs.get(to, crc)) != crc or placed.get(to, after) != after:
                    k += 1
                    to = f"{stem}-{k}{ext}"
                todo[name], taken[to] = to, crc
                if isinstance(after, str):
                    if to not in placed:
                        pages.setdefault(after, []).append((to, titles.get(name, "")))
                    placed[to] = after
                if to != name:
                    moved[name] = to
            for name, to in todo.items():
                if to not in w.crcs:
                    page = src.z.read(name).decode("utf-8", "replace") if moved and name.lower().endswith(_PAGES) else ""
                    now = _readdress(page, name, to, moved)
                    if now != page:
                        w.add(to, now)
                    else:
                        w.copy(src, name, to)
        return pages

    def _cover(self, book: Book, base: Optional[_Source]) -> Optional[bytes]:
        key = book.meta.get("cover")
        if not key:
            return None
        if key in self.covers:
            return self.covers[key]
        near = next((c.path for c in book.units.values() if c.path), "")
        for src in filter(None, (base, self._open_if_whole(near))):
            if src.crc(COVER) is not None and f"{src.crc(COVER):08x}" == key:
                return src.z.read(COVER)
        # Out of reach (its book is damaged or gone): the site's, as ours.
        data = self.covers.get(book.written.get("cover") or "") or self.late_cover()
        if data:
            book.meta["cover"] = book.written["cover"] = self.add_cover(data)
        return data

    def _chapter(self, w: _Writer, c: Copy) -> _Entry:
        """Puts the chapter's pictures into the book and returns its page."""
        rec, uid = c.rec, c.rec["uid"]
        label = (rec.get("info") or {}).get("label", "")
        file, pics = f"EPUB/text/{uid}.xhtml", f"EPUB/images/{uid}/"
        got = c.fetch()
        if isinstance(got, T.Body):
            blocks, names = T.canon(got.blocks), {}
            for b in blocks:
                if b[0] == "img" and b[1] not in names:
                    names[b[1]] = f"{pics}{b[1]}"
                    w.add(names[b[1]], got.assets[b[1]])
            inner, heads = T.render(blocks, lambda s: posixpath.relpath(names[s], "EPUB/text"))
            body = (f'<h2 id="aio-t.{uid}">{escape(label, quote=False)}</h2>\n'
                    f'<section id="aio.{uid}.{rec["rev"]}.{rec["hash"]}">\n{inner}\n</section>')
            page = self._page(label, body, "../style.css", f'<meta name="aio-unit" content="{escape(_json(_plain(rec)))}"/>')
            return _Entry(uid, file, page.encode("utf-8"), None, {
                "rec": rec, "file": file, "assets": [[n, w.crcs[n]] for n in names.values()], "removed": got.removed,
                "heads": heads, "label": label})

        src: Optional[_Source] = None
        if isinstance(got, Raw):
            src = self._open(got.path)
            entry = src.entries.get(uid)
            at = src.page(uid) if entry else None
            if at is None:
                raise Stale(got.path)
            crc, load = src.crc, src.z.read
        else:
            entry = got.entry
            at = entry["file"]
            crc = lambda n: zlib.crc32(got.assets[n]) if n in got.assets else None  # noqa: E731
            load = lambda n: got.page if n == at else got.assets[n]  # noqa: E731
        untouched = src is not None and crc(at) == entry["crc"]
        if untouched:
            heads = entry["heads"]
            wanted = [n for n, _crc in entry["assets"] if crc(n) is not None]
        else:
            xhtml = load(at).decode("utf-8", "replace")
            heads = _heads(xhtml)
            wanted = [n for n in dict.fromkeys(_refs(_own(xhtml, uid, entry["label"]), at).values()) if crc(n) is not None]
        moved = {}
        for n in wanted:
            to, k = n, 0
            while to in w.crcs and w.crcs[to] != crc(n):
                k += 1
                to = f"{pics}{k}-{posixpath.basename(n)}"
            if to != n:
                moved[n] = to
            if to not in w.crcs:
                w.copy(src, n, to) if src else w.add(to, load(n))
        assets = [[moved.get(n, n), crc(n)] for n in wanted]
        info = {"rec": rec, "file": file, "assets": assets, "removed": entry.get("removed", []), "heads": heads,
                "label": label}
        if untouched and not moved and _plain(entry["rec"]) == _plain(rec) and at == file:
            return _Entry(uid, file, None, src, {**info, "from": at})
        xhtml = _readdress(load(at).decode("utf-8", "replace"), at, file, moved)
        return _Entry(uid, file, self._stamp(xhtml, rec, entry.get("label", ""), label).encode("utf-8"), None, info)

    @staticmethod
    def _stamp(xhtml: str, rec: dict, old_label: str, label: str) -> str:
        """The page with this record in its markers; its text stays as it is."""
        uid = rec["uid"]
        meta = f'<meta name="aio-unit" content="{escape(_json(_plain(rec)))}"/>'
        xhtml, n = re.subn(r'<meta\b[^>]*\bname="aio-unit"[^>]*>', lambda _m: meta, xhtml, count=1)
        if not n:
            xhtml = re.sub(r"(<head\b[^>]*>)", lambda m: m[1] + meta, xhtml, count=1)
        xhtml = re.sub(rf'\bid="aio\.{uid}\.\d+\.[0-9a-f]{{32}}"', f'id="aio.{uid}.{rec["rev"]}.{rec["hash"]}"', xhtml, count=1)
        if old_label != label:
            a, b = escape(old_label, quote=False), escape(label, quote=False)
            xhtml = xhtml.replace(f">{a}</title>", f">{b}</title>", 1).replace(f">{a}</h2>", f">{b}</h2>", 1)
        return xhtml

    # -- the book's own pages ----------------------------------------------

    def _page(self, title: str, body: str, css: str, head: str = "") -> str:
        return _PAGE.format(lang=escape(self.language), title=escape(title, quote=False) or "Untitled", head=head, css=css, body=body)

    def _gap(self, w: _Writer, gaps: list, toc: list) -> Tuple[str, str]:
        name = f"text/gap-{gaps[0][0]}.xhtml"
        words = {"missing": "could not be downloaded", "locked": "locked on the site", "gone": "no longer on the site",
                 "empty": "the site has no text for it"}
        lines = [f"{label or 'A chapter'}: {words.get(state, 'could not be downloaded')}" for _k, label, state in gaps[:40]]
        if len(gaps) > 40:
            lines.append(f"and {len(gaps) - 40} more")
        title = "Missing: " + (gaps[0][1] or "a chapter") + (f" and {len(gaps) - 1} more" if len(gaps) > 1 else "")
        w.add("EPUB/" + name, self._page(title, '<div id="aio-gap"><p class="aio-gap">Not in this book:</p>'
              + "".join(f'<p class="aio-gap">{escape(s, quote=False)}</p>' for s in lines) + "</div>", "../style.css"))
        toc.append((name, title, []))
        return f"g{gaps[0][0]}", name

    def _nav(self, toc: list) -> str:
        def li(href: str, title: str, subs: list) -> str:
            inner = "<ol>" + "".join(li(h, t, []) for h, t in subs) + "</ol>" if subs else ""
            return f'<li><a href="{escape(href)}">{escape(title, quote=False)}</a>{inner}</li>'
        return self._page("Contents", '<nav epub:type="toc" id="aio-toc"><h1>Contents</h1><ol>'
                          + "\n".join(li(*t) for t in toc) + "</ol></nav>", "style.css")

    def _ident(self, book: Book) -> str:
        return f"urn:aio:{self.series}:{book.slot}"

    def _ncx(self, toc: list, title: str, book: Book) -> str:
        n = 0

        def point(href: str, name: str, subs: list) -> str:
            nonlocal n
            n += 1
            return (f'<navPoint id="n{n}" playOrder="{n}"><navLabel><text>{escape(name, quote=False)}</text></navLabel>'
                    f'<content src="{escape(href)}"/>' + "".join(point(h, t, []) for h, t in subs) + "</navPoint>")
        points = "\n".join(point(*t) for t in toc)
        depth = 2 if any(t[2] for t in toc) else 1
        return (f'<?xml version="1.0" encoding="utf-8"?>\n<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">'
                f'<head><meta name="dtb:uid" content="{escape(self._ident(book))}"/><meta name="dtb:depth" content="{depth}"/>'
                f'<meta name="dtb:totalPageCount" content="0"/><meta name="dtb:maxPageNumber" content="0"/></head>'
                f"<docTitle><text>{escape(title, quote=False)}</text></docTitle><navMap>\n{points}\n</navMap></ncx>")

    def _source_line(self) -> str:
        return f"<dc:source>{escape(_text(self.source), quote=False)}</dc:source>" if self.source else ""

    def _opf(self, w: _Writer, book: Book, shown: str, spine: List[Tuple[str, str]], cover: bool) -> str:
        m = {k: _text(book.meta.get(k, "")) for k in META_KEYS}
        esc = lambda s: escape(s, quote=False)  # noqa: E731
        dc = [f"<dc:identifier id=\"id\">{esc(self._ident(book))}</dc:identifier>", f"<dc:title>{esc(_text(shown))}</dc:title>",
              f"<dc:language>{esc(book.meta.get('language') or self.language)}</dc:language>"]
        dc += [f"<dc:creator>{esc(a)}</dc:creator>" for a in m["authors"].split(", ") if a]
        dc += [f"<dc:subject>{esc(t)}</dc:subject>" for t in m["tags"].split(", ") if t]
        for tag in ("description", "publisher"):
            if m[tag]:
                dc.append(f"<dc:{tag}>{esc(m[tag])}</dc:{tag}>")
        more = book.meta.get("more") or ""
        if self.source and "<dc:source" not in more:
            dc.append(self._source_line())
        if more:
            dc.append(more)
        dc.append(f'<meta property="dcterms:modified">{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}</meta>')
        if cover:
            dc.append('<meta name="cover" content="cover-image"/>')
        in_spine = {rel: i for i, rel in spine}
        items = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
                 '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>']
        n = 0
        for name in w.crcs:
            if name.startswith("META-INF/") or name in ("mimetype", "EPUB/nav.xhtml", "EPUB/toc.ncx", OPF):
                continue
            rel = posixpath.relpath(name, "EPUB")
            n += 1
            props = ' properties="cover-image"' if name == COVER else ""
            ident = "cover-image" if name == COVER else "cover" if rel == "cover.xhtml" else in_spine.get(rel, f"x{n}")
            kind = _TYPES.get(posixpath.splitext(rel)[1].lower(), "application/octet-stream")
            items.append(f'<item id="{ident}" href="{escape(quote(rel))}" media-type="{kind}"{props}/>')
        refs = (['<itemref idref="cover" linear="yes"/>'] if cover else []) + [f'<itemref idref="{i}"/>' for i, _r in spine]
        sep = "\n"
        return (f'<?xml version="1.0" encoding="utf-8"?>\n<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
                f'unique-identifier="id" xml:lang="{escape(self.language)}"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/" '
                f'xmlns:opf="{_OPFNS[1:-1]}">\n'
                f"{sep.join(dc)}\n</metadata><manifest>\n{sep.join(items)}\n</manifest>"
                f'<spine toc="ncx">\n{sep.join(refs)}\n</spine></package>')
