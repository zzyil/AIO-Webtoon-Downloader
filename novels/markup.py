"""A site's text as novels/text.py blocks, from HTML or from plain lines.

Copied HTML is careless: paragraphs that are never closed, text in no paragraph at all,
<br><br> in place of one. text.read already ends a paragraph at every block tag; this
adds what only a site's markup needs, so that a book's own files are read as before.

- A <br> is a line break inside <p>, once. Two in a row end the paragraph, and so does
  one outside any <p>: chapters exist that have nothing else between their paragraphs.
- <hr> is a scene break, and so is a line of nothing but ornaments.

Read by the modules of novels/sources/. Needs BeautifulSoup only where something is to be
dropped.
"""
from __future__ import annotations

import re

from novels import text

# Speech can be a line of "...", "?!" or a dash between quotes, so dots, marks and quotes
# are no ornaments; a short dash or a tilde needs company.
_ORNAMENTS = re.compile("[*\uff0a\u2042\u203b\u2605\u2606\u2014\u2015\u2500-\u257f\u25a0-\u25ff\u2660-\u2667\u2726\u2727\u2756\u2766\u2767]")
_STROKES = re.compile("[-\u2013~\uff5e\u301c\u223c=\uff1d#\uff03_+\u00b7\u2022]")
_HR = ["hr"]  # only between the reader and _breaks


def is_break(line: str) -> bool:
    signs = "".join(line.split())
    strokes = len(_STROKES.findall(signs))
    ornaments = len(_ORNAMENTS.findall(signs))
    return strokes + ornaments == len(signs) and bool(ornaments or strokes >= 3)


class _Html(text.Reader):
    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in ("br", "hr") and not (self.stack and self.stack[-1][3]):
            if tag == "hr":
                self._flush()
                self.parts[-1][1].append(_HR)
                return
            last = next((t for t in reversed(self.text) if t == "\n" or t.strip()), "")
            if last == "\n" or not any(s[0] == "p" for s in self.stack):
                self._flush()
                return
        super().handle_starttag(tag, attrs)


def html_blocks(html: str, drop: str = "") -> list:
    """`drop`: a CSS selector of what is not the chapter's (ad boxes). Canonical."""
    if drop:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")  # html.parser nests paragraphs that are not closed
        for tag in soup.select(drop):
            tag.decompose()
        html = str(soup)
    r = _Html()
    r.feed(html)
    r.close()
    r._flush()
    return _breaks([b for _marker, blocks in r.parts for b in blocks])


def line_blocks(lines: str) -> list:
    """Plain text with one paragraph a line. "<Name>" in it is the story's. Canonical."""
    return _breaks(text.canon([["p", "", line, []] for line in lines.splitlines()]))


def _breaks(blocks: list) -> list:
    """Marks the scene breaks. An <hr> at either end or beside another break is layout, and
    a paragraph of &nbsp; alone is none."""
    blocks = [b for b in blocks if b[0] not in ("p", "h") or b[2].strip()]
    for b in blocks:
        if b[0] == "p" and not b[1] and is_break(b[2]):
            b[1] = "break"
    out: list = []
    for i, b in enumerate(blocks):
        if b is _HR:
            around = (*out[-1:], *[x for x in blocks[i + 1:] if x is not _HR][:1])
            if len(around) < 2 or any(x[1] == "break" for x in around):
                continue
            b = ["p", "break", "* * *", []]
        out.append(b)
    return out


def html_text(html: str) -> str:
    """A synopsis, its paragraphs apart by an empty line."""
    return "\n\n".join(b[2] for b in html_blocks(html) if b[0] != "img")
