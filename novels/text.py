"""A chapter's text as plain data: blocks, their XHTML, and what the text hashes to.

A chapter is a list of blocks, JSON-ready:
    ["p", kind, text, marks]        kind "" or one of KINDS
    ["h", "", text, marks]          a heading inside the chapter (a volume's sections)
    ["img", src, alt, caption]      src: a URL from a source, a member name in a book
marks: [[from, to, "b" | "i"], ...], offsets into text, `to` exclusive.

`canon` is the one normal form. `render` writes it, `read` gets it back from any
(X)HTML, also after another program rewrote the file: read(render(canon(b))) ==
canon(b) is what lets a book be checked against its own hashes.

`digest` is 32 hex digits in two halves. The first covers only the letters, so it
survives a converter that turns <i> into styled spans; the second also covers
emphasis, paragraph breaks and pictures. Compare halves with `same_text`.

Used by: novels/epub.py, clean.py, markup.py, pending.py, sources/. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from html import escape
from html.parser import HTMLParser
from typing import Callable, Dict, List, Optional, Tuple

# Paragraph roles a site can give; also the CSS classes in our books.
KINDS = ("system", "window", "constellation", "outerGod", "quote", "note", "break")
# Consecutive paragraphs of these form one box, as atsu.moe's reader draws them.
BOXED = ("system", "window")

# XML 1.0 has no way to write these, escaped or not.
_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_SPACE = " \t\r\n\f"


def xml_safe(s: object) -> str:
    return _ILLEGAL.sub("", str(s if s is not None else ""))


@dataclass
class Body:
    """A chapter on its way into a book. `assets`: picture name -> bytes, the names
    used as src in `blocks`. `removed`: [rule, text] lines the cleaner took out."""
    blocks: list
    assets: Dict[str, bytes] = field(default_factory=dict)
    removed: list = field(default_factory=list)


def _canon_text(text: str, marks: list) -> Tuple[str, list]:
    """Runs of white space become one space, or one line break when they hold one;
    marks follow their letters and lose white space at their ends."""
    flags = {"b": bytearray(len(text)), "i": bytearray(len(text))}
    for a, b, style in marks or ():
        a, b = max(0, int(a)), min(len(text), int(b))
        if style in flags and b > a:
            flags[style][a:b] = b"\1" * (b - a)
    out: List[str] = []
    src: List[int] = []
    gap = ""
    for i, ch in enumerate(text):
        if ch in _SPACE:
            gap = "\n" if ch == "\n" or gap == "\n" else " "
            continue
        if _ILLEGAL.match(ch):
            continue
        if gap and out:
            out.append(gap)
            src.append(i - 1)
        gap = ""
        out.append(ch)
        src.append(i)
    clean = []
    for style in ("b", "i"):
        on, n = flags[style], len(src)
        i = 0
        while i < n:
            if not on[src[i]] or out[i] in " \n":
                i += 1
                continue
            j = i
            while j < n and (on[src[j]] or (out[j] in " \n" and j + 1 < n and on[src[j + 1]])):
                j += 1
            while out[j - 1] in " \n":
                j -= 1
            clean.append([i, j, style])
            i = j
    return "".join(out), sorted(clean)


def canon(blocks: list) -> list:
    out = []
    for b in blocks:
        if b[0] == "img":
            out.append(["img", b[1], _canon_text(b[2] or "", [])[0].replace("\n", " "),
                        _canon_text(b[3] or "", [])[0].replace("\n", " ")])
            continue
        text, marks = _canon_text(b[2], b[3])
        if text:
            out.append([b[0], b[1] if b[0] == "p" and b[1] in KINDS else "", text, marks])
    return out


# --------------------------------------------------------------------------
# XHTML
# --------------------------------------------------------------------------

def _inline(text: str, marks: list) -> str:
    cuts = sorted({0, len(text), *(m[0] for m in marks), *(m[1] for m in marks)})
    out = []
    for a, b in zip(cuts, cuts[1:]):
        s = escape(text[a:b], quote=False).replace("\n", "<br/>")
        for style in ("i", "b"):
            if any(m[2] == style and m[0] <= a and b <= m[1] for m in marks):
                s = f"<{style}>{s}</{style}>"
        out.append(s)
    return "".join(out)


def render(blocks: list, src: Callable[[str], str] = lambda s: s) -> Tuple[str, list]:
    """(XHTML for inside a chapter's section, [[id, heading], ...]). `blocks` must
    be canonical; `src` maps a picture's name to the address the page uses."""
    out, heads, box = [], [], ""
    for b in blocks:
        kind = b[1] if b[0] == "p" else ""
        if box and kind != box:
            out.append("</div>")
            box = ""
        if b[0] == "img":
            cap = f"<figcaption>{escape(b[3], quote=False)}</figcaption>" if b[3] else ""
            out.append(f'<figure><img src="{escape(src(b[1]))}" alt="{escape(b[2])}"/>{cap}</figure>')
        elif b[0] == "h":
            hid = f"s{len(heads) + 1}"
            heads.append([hid, b[2].replace("\n", " ")])
            out.append(f'<h3 id="{hid}">{_inline(b[2], b[3])}</h3>')
        else:
            if kind in BOXED and not box:
                out.append(f'<div class="{kind}">')
                box = kind
            cls = f' class="{kind}"' if kind and not box else ""
            out.append(f"<p{cls}>{_inline(b[2], b[3])}</p>")
    if box:
        out.append("</div>")
    return "\n".join(out), heads


_BLOCK = {"p", "div", "section", "article", "figure", "figcaption", "blockquote", "li", "ul", "ol", "table", "tr", "td",
          "th", "h1", "h2", "h3", "h4", "h5", "h6", "body", "hr", "header", "footer", "aside", "main", "dl", "dt", "dd", "pre"}
_HEAD = {"h1", "h2", "h3", "h4", "h5", "h6"}
_VOID = {"br", "img", "hr", "meta", "link", "input", "image", "col", "source", "wbr"}
_MUTE = {"head", "script", "style", "title", "template"}
_STYLE = {"b": "b", "strong": "b", "i": "i", "em": "i"}

# novels/epub.py writes these ids: the start of a chapter's text (uid, revision,
# hash), and anything of ours that is not chapter text.
MARK = re.compile(r"aio\.([0-9a-f]{16})\.(\d+)\.([0-9a-f]{32})\Z")
STOP = "aio-"


class Reader(HTMLParser):
    """read() for a book's pages; novels/markup.py builds its reader of a site's on it."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list = [(None, [])]  # (marker, blocks), see read()
        self.metas: Dict[str, str] = {}
        self.stack: List[tuple] = []  # (tag, style, kind, muted)
        self.text: List[str] = []
        self.marks: list = []
        self.length = 0
        self.fig: Optional[list] = None

    def _flush(self) -> None:
        text, marks = _canon_text("".join(self.text), self.marks)
        self.text, self.marks, self.length = [], [], 0
        if not text:
            return
        tags = [s[0] for s in self.stack]
        if "figcaption" in tags and self.fig is not None:
            self.fig[3] = " ".join(filter(None, (self.fig[3], text.replace("\n", " "))))
            return
        kind = next((s[2] for s in reversed(self.stack) if s[2]), "")
        self.parts[-1][1].append(["h", "", text, marks] if _HEAD.intersection(tags) else ["p", kind, text, marks])

    def handle_starttag(self, tag: str, attrs: list) -> None:
        a = {k: v or "" for k, v in attrs}
        if tag == "meta" and a.get("name"):
            self.metas.setdefault(a["name"], a.get("content", ""))
        ident = a.get("id", "")
        mark = MARK.match(ident)
        if mark or ident.startswith(STOP):
            self._flush()
            self.parts.append((mark or ident, []))
        if self.stack and self.stack[-1][3] and tag not in _VOID:
            self.stack.append((tag, "", "", True))
            return
        if tag in _BLOCK:
            self._flush()
            if tag == "p":  # unclosed <p>
                while self.stack and self.stack[-1][0] == "p":
                    self.stack.pop()
        if self.stack and self.stack[-1][3]:
            return
        if tag == "br":
            self._add("\n")
        elif tag in ("img", "image"):
            self._flush()
            src = a.get("src") or a.get("href") or a.get("xlink:href") or ""
            if src:
                self.fig = ["img", src, _canon_text(a.get("alt", ""), [])[0].replace("\n", " "), ""]
                self.parts[-1][1].append(self.fig)
        if tag in _VOID:
            return
        classes = a.get("class", "").split()
        kind = next((c for c in classes if c in KINDS), "")
        self.stack.append((tag, _STYLE.get(tag, ""), kind, tag in _MUTE))

    def handle_startendtag(self, tag: str, attrs: list) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in _VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag in _BLOCK and not (self.stack and self.stack[-1][3]):
            self._flush()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag == "figure":
            self.fig = None

    def handle_data(self, data: str) -> None:
        if self.stack and self.stack[-1][3]:
            return
        if not any(s[0] == "pre" for s in self.stack):
            data = re.sub(r"[\t\r\n]", " ", data)  # a wrapped source line is no line break
        self._add(data)

    def _add(self, data: str) -> None:
        for style in {s[1] for s in self.stack if s[1]}:
            self.marks.append([self.length, self.length + len(data), style])
        self.text.append(data)
        self.length += len(data)


def read(xhtml: str) -> Tuple[list, Dict[str, str]]:
    """([(marker, blocks), ...], meta tags). A part runs from one `aio` id to the next.
    marker: the MARK match of a chapter's start, the id itself (a str) after a STOP
    id, None for what comes before the first id (a converter may have cut a chapter in
    two there)."""
    r = Reader()
    r.feed(xhtml)
    r.close()
    r._flush()
    return r.parts, r.metas


# --------------------------------------------------------------------------
# Hash
# --------------------------------------------------------------------------

def digest(blocks: list, crc: Callable[[str], object] = lambda s: s) -> str:
    """`crc` maps a picture's src to something that stands for its bytes."""
    letters = hashlib.sha1()
    full = []
    for b in blocks:
        if b[0] == "img":
            full.append(["img", str(crc(b[1])), b[2], b[3]])
            continue
        text = unicodedata.normalize("NFC", b[2])
        letters.update(re.sub(r"[\s\u00ad\u200b\ufeff]+", "", text).encode("utf-8"))
        full.append([b[0], b[2], b[3]])
    return letters.hexdigest()[:16] + hashlib.sha1(json.dumps(full, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


def same_text(a: Optional[str], b: Optional[str]) -> bool:
    return bool(a and b) and a[:16] == b[:16]


def words(blocks: list) -> int:
    return sum(len(b[2].split()) for b in blocks if b[0] != "img")
