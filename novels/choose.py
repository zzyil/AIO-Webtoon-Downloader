"""Which rows of a site's list a typed --chapters means: by the number the site prints, or
by name. Never by place in the list (user decision 2026-12-19): lists start at chapter 0,
lack volumes, and shift when the site puts a row in.

A number or name that fits several rows is an error that names them (Unclear), never a
guess. Numbers do repeat in about a third of the lists (a new count in every volume); two
rows with the same whole name were in none of 39.

Pure functions. Used by novels/run.py _download, which also keeps what was chosen for a
resume (grep `chosen` there).
"""
from __future__ import annotations

import re
import unicodedata
from typing import List, Optional, Tuple

from novels.titles import volume_of

SHOWN = 10  # candidates in a message

_TOKEN = re.compile(r"\d+(?:\.\d+)?|[^\W\d_]+")
_SAME = {"vol": "volume", "vols": "volume", "volumes": "volume", "ch": "chapter", "chap": "chapter", "chapters": "chapter",
         "ep": "episode", "pt": "part"}
# "Chapter 12", or a name that is only a number or begins with one set off: "12. The Lamp".
# Not "3000 Years Later".
_CHAPTER = re.compile(r"\b(?:ch(?:apter|ap)?|ep(?:isode)?)\b\.?\s*(\d+(?:\.\d+)?)|^\W*(\d+(?:\.\d+)?)\s*(?:$|[.:)\]\u2013\u2014-])", re.I)
_NUMBER = r"\d+(?:\.\d+)?"


class Unclear(ValueError):
    """What was typed names no single row; the message is for the user."""


def tokens(name: str) -> List[str]:
    """Comparable words: "Vol. 06: So-Called" is volume 6 so called."""
    s = re.sub("['\u2018\u2019\u02bc`\u00b4]", "", unicodedata.normalize("NFKC", name).casefold())
    return [f"{float(t):.10g}" if t[0].isdecimal() else _SAME.get(t, t) for t in _TOKEN.findall(s)]


def number(row: dict) -> Optional[float]:
    """The volume's number in a series of volumes, else the chapter's; None without one."""
    if row["volume"]:
        v = volume_of(f"X {row['volume']}")  # it wants a story before the number
        return v.number if v else None
    m = _CHAPTER.search(unicodedata.normalize("NFKC", row["label"]))
    return float(m[1] or m[2]) if m else None


def choose(spec: str, rows: List[dict]) -> Tuple[List[int], List[str]]:
    """(positions in `rows`, in their order; parts of `spec` that the site does not have).
    `spec`: "all", "-3" (the latest three), or parts between commas, each a number, a name or
    enough of it, or a range of those ("1-10", "20-", "part 5 volume 1 - part 5 volume 6").
    A range takes every row listed between its ends, also those without a number."""
    spec = (spec or "all").strip()
    if spec.lower() in ("", "all"):
        return list(range(len(rows))), []
    if re.fullmatch(r"-\d+", spec):
        return list(range(len(rows)))[int(spec):] if int(spec) else [], []
    pick = _Picker(rows)
    # A name can have commas of its own, and end with a dash.
    whole = [i for i, r in enumerate(rows) if r["label"].casefold() == spec.casefold()]
    if len(whole) == 1 and not re.fullmatch(_NUMBER, spec):
        return whole, []
    whole = [i for i, t in enumerate(pick.names) if t == tokens(spec)] if re.search(r"[^\W\d_].*[^-]$", spec) else []
    if len(whole) == 1:
        return whole, []
    out, lacking = set(), []
    for part in filter(None, (p.strip() for p in spec.split(","))):
        got = pick.part(part)
        out.update(got)
        if not got:
            lacking.append(part)
    return sorted(out), lacking


class _Picker:
    def __init__(self, rows: List[dict]) -> None:
        self.rows = rows
        self.names = [tokens(r["label"]) for r in rows]
        self.numbers = [number(r) for r in rows]
        self.real = [x for x in self.numbers if x is not None]
        self.what = "volume" if any(r["volume"] for r in rows) else "chapter"

    def part(self, part: str) -> List[int]:
        m = re.fullmatch(rf"({_NUMBER})(?:\s*(-)\s*({_NUMBER})?)?", part)
        if m:
            if not self.real:
                raise Unclear(f"The {self.what}s of this novel have no numbers on the site. Use their names instead of \"{part}\", "
                              "all, or -3 for the latest three.")
            if not m[2]:
                return self._single(part)
            return self._numbers(part, float(m[1]), float(m[3]) if m[3] else float("inf"))
        if not re.search(r"[^\W\d_]", part):
            raise Unclear(f"\"{part}\" cannot be read. Use numbers such as 1-10,15 or 20-, or names.")
        # "volume 3 -" is open at its end; a dash inside may belong to a name.
        found = [] if part.endswith("-") else self._single(part, must=False)
        if found:
            return found
        ends = re.fullmatch(r"(.+?)\s*-", part) or re.fullmatch(r"(.+?)\s+-\s+(.+)", part)
        if not ends:
            self._nobody(part)
        first, last = self._single(ends[1])[:1], self._single(ends[2])[:1] if ends.re.groups == 2 else [len(self.rows) - 1]
        if not first or not last:  # a number the site does not have; an unknown name has raised
            return []
        return self._between(part, first[0], last[0])

    def _single(self, text: str, must: bool = True) -> List[int]:
        """The one row, [] for a number that no row has."""
        if re.fullmatch(_NUMBER, text):
            found = [i for i, x in enumerate(self.numbers) if x == float(text)]
        else:
            found = self._called(text)
            if not found and must:
                self._nobody(text)
        if len(found) > 1:
            self._several(text, found)
        return found

    def _called(self, text: str) -> List[int]:
        """The whole name first, then names that begin like that, then those with all of it in
        this order: "volume 6" is not "Year 2 Volume 6" when there is a plain Volume 6."""
        typed = tokens(text)
        if not typed:
            return []
        groups: List[List[str]] = []  # a number belongs to the word before it
        for t in typed:
            if t[0].isdecimal() and groups and len(groups[-1]) == 1 and not groups[-1][0][0].isdecimal():
                groups[-1].append(t)
            else:
                groups.append([t])

        def holds(name: List[str]) -> bool:
            at = 0
            for g in groups:
                at = next((i + len(g) for i in range(at, len(name) - len(g) + 1) if name[i:i + len(g)] == g), -1)
                if at < 0:
                    return False
            return True
        for fits in (lambda n: n == typed, lambda n: n[:len(typed)] == typed, holds):
            found = [i for i, n in enumerate(self.names) if fits(n)]
            if found:
                return found
        return []

    def _numbers(self, part: str, a: float, b: float) -> List[int]:
        inside = [x for x in self.real if a <= x <= b]
        if not inside:
            return []
        if len(set(self.real)) < len(self.real):
            # A count that starts again says nothing about the rows between, only the ends do.
            first = self._end(part, min(inside))
            return self._between(part, first, len(self.rows) - 1 if b == float("inf") else self._end(part, max(inside)))
        out, waiting, taken = [], [], False  # waiting: rows without a number since the last one
        for i, x in enumerate(self.numbers):
            if x is None:
                waiting.append(i)
                continue
            was, taken = taken, a <= x <= b
            out += (waiting if was and taken else []) + ([i] if taken else [])
            waiting = []
        return out + (waiting if taken and b == float("inf") else [])

    def _end(self, part: str, x: float) -> int:
        found = [i for i, y in enumerate(self.numbers) if y == x]
        if len(found) > 1:
            self._several(f"{x:.10g}", found, f" in \"{part}\"")
        return found[0]

    def _between(self, part: str, first: int, last: int) -> List[int]:
        if first > last:
            raise Unclear(f"\"{part}\": the site lists \"{self.rows[last]['label']}\" before \"{self.rows[first]['label']}\".")
        return list(range(first, last + 1))

    def _nobody(self, text: str) -> None:
        raise Unclear(f"No {self.what} on the site is called \"{text}\".")

    def _several(self, text: str, found: List[int], where: str = "") -> None:
        names = [self.rows[i]["label"] for i in found]
        more = [f"... and {len(names) - SHOWN} more"] if len(names) > SHOWN else []
        twins = len({tuple(self.names[i]) for i in found}) == 1
        say = "They have the same name, so choose in the app, where they can be ticked" if twins else "Use more of the name"
        raise Unclear(f"\"{text}\"{where} fits several {self.what}s. {say}:" + "".join(f"\n  {n}" for n in [*names[:SHOWN], *more]))
