"""JavaScript value semantics for JSON data, so ported JS logic stays exact.

The recipe and argv builders (aio_core/recipe.py, aio_core/argv.py) are ports of
renderer/main-process JavaScript whose behaviour users already rely on: which
flags a saved settings dict produces, and how a number is written on the
command line. Python's truthiness, `str()` and number parsing differ from JS in
ways that change those results (`str(1.0)` is "1.0" where JS writes "1", `[]` is
falsy in Python and truthy in JS, `"90" < 100` raises instead of coercing).
Every JS idiom the ports need lives here, named after the JS operator it copies,
so a reader can check a port line by line against the JS it replaced.

Consumers: aio_core/argv.py, recipe.py, search.py, updates.py, logfilter.py,
hosts/proc_engine.py and aio_core/library/ (filesystem idioms: parseFloat, Node's
stat dates, path.join, JSON.parse of a file). stdlib only (Chaquopy imports this
unchanged). Fixture test against real Node: tests/test_aio_core_jsval.py.
"""

from __future__ import annotations

import datetime as _dt
import json
import math
import ntpath
import os
import posixpath
import re
from decimal import Decimal
from typing import Any, Callable

# A distinct "key absent" marker: JS distinguishes `undefined` (absent) from
# `null`, and a few ported checks (`!= null`) treat both alike while others
# (`=== undefined`) do not.
UNDEFINED = object()


def falsy(v: Any) -> bool:
    """`!v` in JS for JSON values. Unlike Python, [] and {} are truthy."""
    if v is None or v is False or v is UNDEFINED:
        return True
    if isinstance(v, bool):
        return False
    if isinstance(v, (int, float)):
        return v == 0 or v != v  # 0 or NaN
    if isinstance(v, str):
        return v == ""
    return False


def truthy(v: Any) -> bool:
    return not falsy(v)


def nullish(v: Any) -> bool:
    """`v == null` in JS (null or undefined)."""
    return v is None or v is UNDEFINED


def or_(v: Any, default: Any) -> Any:
    """`v || default`."""
    return default if falsy(v) else v


def nullish_or(v: Any, default: Any) -> Any:
    """`v ?? default`."""
    return default if nullish(v) else v


def number(v: Any) -> float:
    """`Number(v)`. NaN for anything JS would not parse; comparisons with NaN
    are False in both languages, which the ported guards rely on."""
    if v is None:
        return 0.0
    if v is UNDEFINED:
        return math.nan
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        s = v.strip(JS_WS)
        if s == "":
            return 0.0
        if not s.isascii():
            return math.nan  # float() reads other scripts' digits ("١٢"); JS does not
        try:
            if s.lower().startswith(("0x", "0o", "0b")):
                return float(int(s, 0))
            if s in ("Infinity", "+Infinity"):
                return math.inf
            if s == "-Infinity":
                return -math.inf
            if s.lower() in ("inf", "+inf", "-inf", "nan", "infinity", "+infinity", "-infinity") or "_" in s:
                return math.nan  # spellings JS rejects but float() accepts ("1_0" too)
            return float(s)
        except ValueError:
            return math.nan
    if isinstance(v, list):
        if not v:
            return 0.0
        if len(v) == 1:
            return number(string(v[0]))
        return math.nan
    return math.nan


def strict_eq(a: Any, b: Any) -> bool:
    """`a === b` for JSON scalars: numbers compare by value across int/float,
    but a bool never equals a number (Python's True == 1 does)."""
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if a is UNDEFINED or b is UNDEFINED:
        return a is b
    if a is None or b is None:
        return a is b
    if type(a) is not type(b):
        return False
    if isinstance(a, (list, dict)):
        return a is b  # JS compares objects by identity
    return a == b


def _number_string(v: float) -> str:
    """JS Number.prototype.toString for a finite float."""
    if v == 0:
        return "0"
    r = repr(v)
    if v.is_integer() and abs(v) < 1e21:
        # JS writes the SHORTEST round-trip digits then zeros (1.2345678901234568e20
        # -> "123456789012345680000"); str(int(v)) would print the exact binary
        # value's digits instead.
        return format(Decimal(r), "f") if "e" in r else str(int(v))
    if 1e-6 <= abs(v) < 1e21:
        # Plain notation in this range (Python switches to exponents earlier).
        return format(Decimal(r), "f") if "e" in r else r
    # Exponent notation: JS writes "1e-7" / "1.5e+21", Python "1e-07" / "1.5e+21".
    mant, exp = r.split("e")
    sign = "-" if exp.startswith("-") else "+"
    return f"{mant}e{sign}{int(exp.lstrip('+-'))}"


def string(v: Any) -> str:
    """`String(v)`."""
    if v is UNDEFINED:
        return "undefined"
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:
            return "NaN"
        if math.isinf(v):
            return "Infinity" if v > 0 else "-Infinity"
        return _number_string(v)
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return ",".join("" if x is None or x is UNDEFINED else string(x) for x in v)
    return "[object Object]"


def parse_int(v: Any) -> float:
    """`parseInt(v, 10)`: the leading decimal integer of String(v), else NaN.
    Returned as a float so NaN can be represented; integral values are written
    without a fraction by string()."""
    s = string(v).lstrip(" \t\n\r\v\f ﻿")
    sign = 1
    if s[:1] in ("+", "-"):
        sign = -1 if s[0] == "-" else 1
        s = s[1:]
    digits = ""
    for ch in s:
        if "0" <= ch <= "9":
            digits += ch
        else:
            break
    return float(sign * int(digits)) if digits else math.nan


def gt(a: Any, b: Any) -> bool:
    """`a > b` for the JSON values the ports compare (two strings compare by
    code unit, anything else numerically)."""
    if isinstance(a, str) and isinstance(b, str):
        return a > b
    return number(a) > number(b)


def spread(v: Any) -> dict:
    """`{...v}` for the values the ports spread: an object copies, null and
    undefined give {}. Arrays and strings would spread index keys in JS; no
    stored setting has that shape, so they are treated as {} (documented
    divergence, not reachable from the UI)."""
    return dict(v) if isinstance(v, dict) else {}


def without_undefined(d: dict) -> dict:
    """Drop keys whose value is UNDEFINED, which is what JSON.stringify (and so
    every IPC hop and download_queue.json) does with an `undefined` property."""
    return {k: v for k, v in d.items() if v is not UNDEFINED}


def get(obj: Any, key: str) -> Any:
    """`obj?.[key]`: UNDEFINED when obj is not an object or lacks the key."""
    if isinstance(obj, dict) and key in obj:
        return obj[key]
    return UNDEFINED


# ── Filesystem and parsing idioms (the library port, aio_core/library/) ──

# The characters JS's String.prototype.trim / parseFloat skip: WhiteSpace plus
# LineTerminator (ECMA-262 §12.2-12.3), which is narrower than Python's
# str.isspace (no \x1c-\x1f, no \x85).
JS_WS = ("\t\n\v\f\r \xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008"
         "\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")
_PARSE_FLOAT_RE = re.compile(r"[+-]?(?:Infinity|(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)", re.ASCII)


def trim(s: str) -> str:
    """`s.trim()`."""
    return s.strip(JS_WS)


def parse_float(v: Any) -> float:
    """`parseFloat(v)`: the LONGEST numeric prefix of String(v) after leading
    whitespace ("12abc" -> 12, "1e5x" -> 100000, "abc" -> NaN). Unlike number(),
    trailing junk is ignored — the old library.js parsed chapter tokens this
    way (library/chapters.py keeps it)."""
    m = _PARSE_FLOAT_RE.match(string(v).lstrip(JS_WS))
    if not m:
        return math.nan
    t = m.group(0)
    if t.lstrip("+-") == "Infinity":
        return -math.inf if t.startswith("-") else math.inf
    return float(t)


def _js_round(x: float) -> int:
    """Math.round for a finite non-negative-or-negative double: halves go UP
    (toward +Infinity), computed exactly (no x + 0.5 precision loss)."""
    f = math.floor(x)
    return int(f + 1) if x - f >= 0.5 else int(f)


_EPOCH = _dt.datetime(1970, 1, 1, tzinfo=_dt.timezone.utc)


def stat_ms(st_ns: int) -> float:
    """Node's `stats.mtimeMs` from st_mtime_ns: sec * 1e3 + nsec / 1e6 in
    doubles (lib/internal/fs/utils.js msFromTimeSpec), INCLUDING its rounding
    (…212.4999 ms becomes 212.5 there; measured)."""
    sec, nsec = divmod(st_ns, 1_000_000_000)
    return sec * 1e3 + nsec / 1e6


def stat_iso(st_ns: int) -> str:
    """`stats.mtime.toISOString()`: Node builds the Date from
    Math.round(mtimeMs) (dateFromMs), so sub-millisecond times round to the
    NEAREST millisecond, half up (measured on Node 24: .2125 ms -> .213Z)."""
    ms = _js_round(stat_ms(st_ns))
    d = _EPOCH + _dt.timedelta(milliseconds=ms)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"


def path_join(*parts: str, win: bool = os.name == "nt") -> str:
    """Node's `path.join` (path.win32 on Windows): empty parts are skipped, the
    rest joined with the separator and NORMALIZED (forward slashes become
    backslashes on Windows, `.`/`..` and doubled separators collapse), and a
    trailing separator survives. os.path.join does none of the normalizing, so
    a root saved as "D:/AIO/manga" would give different folderPath strings."""
    joined = ("\\" if win else "/").join(p for p in parts if p)
    if not joined:
        return "."
    mod = ntpath if win else posixpath
    seps = ("\\", "/") if win else ("/",)
    out = mod.normpath(joined)
    if joined.endswith(seps) and not out.endswith(seps):
        out += "\\" if win else "/"
    return out


def is_absolute(p: str, win: bool = os.name == "nt") -> bool:
    r"""Node's `path.isAbsolute` (path.win32 on Windows): a leading separator
    ("\x", "/x") or a drive plus separator ("C:\x"). Not os.path.isabs:
    Python 3.13 stopped calling "\x" absolute on Windows, and "C:x" never was."""
    if not p:
        return False
    if not win:
        return p.startswith("/")
    seps = ("\\", "/")
    if p[0] in seps:
        return True
    return len(p) > 2 and p[1] == ":" and p[2] in seps and ("a" <= p[0].lower() <= "z")


def extname(name: str) -> str:
    """`path.extname(name)` for a bare file name: from the LAST dot, "" when the
    only dot leads the name (".hidden") or there is none."""
    i = name.rfind(".")
    return "" if i <= 0 else name[i:]


def scrub_text(s: str) -> str:
    """What Node does to a Windows name holding a lone UTF-16 surrogate: libuv
    hands V8 WTF-8, whose decoder replaces each bad byte with U+FFFD. Without
    this the core's UTF-8 writer would raise on such a name."""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", "surrogatepass").decode("utf-8", "replace")


# JS's whitespace class in a regular expression: exactly the trim() set above
# (Python's own class adds the ASCII separators 0x1C-0x1F and NEL, and drops the BOM).
RE_WS = "[" + re.escape(JS_WS) + "]"


def utf8(s: str) -> bytes:
    """`Buffer.from(s, "utf8")` (what crypto's update(string) hashes): each lone
    UTF-16 surrogate becomes ONE U+FFFD. scrub_text is different on purpose:
    it copies what a NAME read from disk turns into."""
    try:
        return s.encode("utf-8")
    except UnicodeEncodeError:
        return s.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode("utf-8")


def utf16_key(s: str) -> bytes:
    """Sort key for JS's `a < b` on strings, which compares UTF-16 code units
    (Python compares code points: they differ above U+FFFF vs U+E000-U+FFFF)."""
    return s.encode("utf-16-be", "surrogatepass")


def length(v: Any) -> Any:
    """`v.length`: UTF-16 units for a string, items for an array, UNDEFINED otherwise."""
    if isinstance(v, str):
        return len(utf16_key(v)) // 2
    if isinstance(v, list):
        return len(v)
    return UNDEFINED


def _reject_constant(name: str) -> Any:
    raise ValueError(f"JSON.parse rejects {name}")


def json_parse_file(path: str) -> Any:
    """`JSON.parse(fs.readFileSync(path, "utf8"))`: invalid UTF-8 decodes to
    U+FFFD (as Node's decoder does), a BOM is NOT stripped (JSON.parse fails on
    it, so does json.loads), NaN/Infinity are refused. Raises on any failure,
    like the JS pair."""
    with open(path, "rb") as fh:
        text = fh.read().decode("utf-8", "replace")
    return json.loads(text, parse_constant=_reject_constant)


# ── Array.prototype.sort(comparefn), exactly as V8 runs it ──
#
# A consistent comparator gives the same result under any stable sort, so
# sorted(key=cmp_to_key(...)) is enough for those. An INCONSISTENT one does
# not: the update check's `(a, b) => parseFloat(a) - parseFloat(b)` returns NaN
# (treated as "equal") for every non-numeric label ("extra", "Special"), and
# where such a label lands then depends on which pairs the algorithm happened
# to compare. CPython's TimSort differs from V8's in those details (measured:
# 232 of 760 random label lists ordered differently), so the ported checks use
# this transcription of V8's TimSort (v8/src/builtins/array-sort.tq:
# ArrayTimSortImpl, CountAndMakeRun, BinaryInsertionSort, MergeCollapse,
# MergeAt, GallopLeft/Right, MergeLow/High). Proof:
# tests/test_aio_core_update_check.py runs it against node on random lists.
# Holes/undefined (which V8 moves to the end first) never occur in the ported
# inputs: every caller sorts a list of strings.

_MIN_GALLOP = 7


def sort(values: list, cmp: Callable[[Any, Any], Any]) -> list:
    """`[...values].sort(cmp)`: a new list. cmp returns a number; NaN counts as 0
    (V8 SortCompareUserFn)."""
    a = list(values)
    n = len(a)
    if n < 2:
        return a

    def compare(x: Any, y: Any) -> float:
        v = number(cmp(x, y))
        return 0.0 if v != v else v

    state = {"min_gallop": _MIN_GALLOP}
    runs: list[list[int]] = []  # [base, length]

    def binary_insertion(low: int, start: int, high: int) -> None:
        if low == start:
            start += 1
        while start < high:
            left, right = low, start
            pivot = a[start]
            while left < right:
                mid = left + ((right - left) >> 1)
                if compare(pivot, a[mid]) < 0:
                    right = mid
                else:
                    left = mid + 1
            a[left + 1:start + 1] = a[left:start]
            a[left] = pivot
            start += 1

    def count_and_make_run(low_arg: int, high: int) -> int:
        low = low_arg + 1
        if low == high:
            return 1
        run = 2
        desc = compare(a[low], a[low - 1]) < 0
        prev = a[low]
        for idx in range(low + 1, high):
            cur = a[idx]
            order = compare(cur, prev)
            if desc:
                if order >= 0:
                    break
            elif order < 0:
                break
            prev = cur
            run += 1
        if desc:
            a[low_arg:low_arg + run] = a[low_arg:low_arg + run][::-1]
        return run

    def gallop_left(arr: list, key: Any, base: int, length: int, hint: int) -> int:
        last, ofs = 0, 1
        if compare(arr[base + hint], key) < 0:
            max_ofs = length - hint
            while ofs < max_ofs:
                if compare(arr[base + hint + ofs], key) >= 0:
                    break
                last = ofs
                ofs = (ofs << 1) + 1
            ofs = min(ofs, max_ofs)
            last, ofs = last + hint, ofs + hint
        else:
            max_ofs = hint + 1
            while ofs < max_ofs:
                if compare(arr[base + hint - ofs], key) < 0:
                    break
                last = ofs
                ofs = (ofs << 1) + 1
            ofs = min(ofs, max_ofs)
            last, ofs = hint - ofs, hint - last
        last += 1
        while last < ofs:
            m = last + ((ofs - last) >> 1)
            if compare(arr[base + m], key) < 0:
                last = m + 1
            else:
                ofs = m
        return ofs

    def gallop_right(arr: list, key: Any, base: int, length: int, hint: int) -> int:
        last, ofs = 0, 1
        if compare(key, arr[base + hint]) < 0:
            max_ofs = hint + 1
            while ofs < max_ofs:
                if compare(key, arr[base + hint - ofs]) >= 0:
                    break
                last = ofs
                ofs = (ofs << 1) + 1
            ofs = min(ofs, max_ofs)
            last, ofs = hint - ofs, hint - last
        else:
            max_ofs = length - hint
            while ofs < max_ofs:
                if compare(key, arr[base + hint + ofs]) < 0:
                    break
                last = ofs
                ofs = (ofs << 1) + 1
            ofs = min(ofs, max_ofs)
            last, ofs = last + hint, ofs + hint
        last += 1
        while last < ofs:
            m = last + ((ofs - last) >> 1)
            if compare(key, arr[base + m]) < 0:
                ofs = m
            else:
                last = m + 1
        return ofs

    def merge_low(base_a: int, len_a: int, base_b: int, len_b: int) -> None:
        tmp = a[base_a:base_a + len_a]
        dest, ct, cb = base_a, 0, base_b
        a[dest] = a[cb]
        dest += 1
        cb += 1
        len_b -= 1

        def succeed() -> None:
            if len_a > 0:
                a[dest:dest + len_a] = tmp[ct:ct + len_a]

        def copy_b() -> None:
            a[dest:dest + len_b] = a[cb:cb + len_b]
            a[dest + len_b] = tmp[ct]

        if len_b == 0:
            return succeed()
        if len_a == 1:
            return copy_b()
        min_gallop = state["min_gallop"]
        while True:
            wins_a = wins_b = 0
            while True:
                if compare(a[cb], tmp[ct]) < 0:
                    a[dest] = a[cb]
                    dest += 1
                    cb += 1
                    wins_b += 1
                    len_b -= 1
                    wins_a = 0
                    if len_b == 0:
                        return succeed()
                    if wins_b >= min_gallop:
                        break
                else:
                    a[dest] = tmp[ct]
                    dest += 1
                    ct += 1
                    wins_a += 1
                    len_a -= 1
                    wins_b = 0
                    if len_a == 1:
                        return copy_b()
                    if wins_a >= min_gallop:
                        break
            min_gallop += 1
            first = True
            while wins_a >= _MIN_GALLOP or wins_b >= _MIN_GALLOP or first:
                first = False
                min_gallop = max(1, min_gallop - 1)
                state["min_gallop"] = min_gallop
                wins_a = gallop_right(tmp, a[cb], ct, len_a, 0)
                if wins_a > 0:
                    a[dest:dest + wins_a] = tmp[ct:ct + wins_a]
                    dest += wins_a
                    ct += wins_a
                    len_a -= wins_a
                    if len_a == 1:
                        return copy_b()
                    if len_a == 0:
                        return succeed()
                a[dest] = a[cb]
                dest += 1
                cb += 1
                len_b -= 1
                if len_b == 0:
                    return succeed()
                wins_b = gallop_left(a, tmp[ct], cb, len_b, 0)
                if wins_b > 0:
                    a[dest:dest + wins_b] = a[cb:cb + wins_b]
                    dest += wins_b
                    cb += wins_b
                    len_b -= wins_b
                    if len_b == 0:
                        return succeed()
                a[dest] = tmp[ct]
                dest += 1
                ct += 1
                len_a -= 1
                if len_a == 1:
                    return copy_b()
            min_gallop += 1
            state["min_gallop"] = min_gallop

    def merge_high(base_a: int, len_a: int, base_b: int, len_b: int) -> None:
        tmp = a[base_b:base_b + len_b]
        dest, ct, ca = base_b + len_b - 1, len_b - 1, base_a + len_a - 1
        a[dest] = a[ca]
        dest -= 1
        ca -= 1
        len_a -= 1

        def succeed() -> None:
            if len_b > 0:
                a[dest - (len_b - 1):dest + 1] = tmp[0:len_b]

        def copy_a() -> None:
            d, c = dest - len_a, ca - len_a
            a[d + 1:d + 1 + len_a] = a[c + 1:c + 1 + len_a]
            a[d] = tmp[ct]

        if len_a == 0:
            return succeed()
        if len_b == 1:
            return copy_a()
        min_gallop = state["min_gallop"]
        while True:
            wins_a = wins_b = 0
            while True:
                if compare(tmp[ct], a[ca]) < 0:
                    a[dest] = a[ca]
                    dest -= 1
                    ca -= 1
                    wins_a += 1
                    len_a -= 1
                    wins_b = 0
                    if len_a == 0:
                        return succeed()
                    if wins_a >= min_gallop:
                        break
                else:
                    a[dest] = tmp[ct]
                    dest -= 1
                    ct -= 1
                    wins_b += 1
                    len_b -= 1
                    wins_a = 0
                    if len_b == 1:
                        return copy_a()
                    if wins_b >= min_gallop:
                        break
            min_gallop += 1
            first = True
            while wins_a >= _MIN_GALLOP or wins_b >= _MIN_GALLOP or first:
                first = False
                min_gallop = max(1, min_gallop - 1)
                state["min_gallop"] = min_gallop
                k = gallop_right(a, tmp[ct], base_a, len_a, len_a - 1)
                wins_a = len_a - k
                if wins_a > 0:
                    dest -= wins_a
                    ca -= wins_a
                    a[dest + 1:dest + 1 + wins_a] = a[ca + 1:ca + 1 + wins_a]
                    len_a -= wins_a
                    if len_a == 0:
                        return succeed()
                a[dest] = tmp[ct]
                dest -= 1
                ct -= 1
                len_b -= 1
                if len_b == 1:
                    return copy_a()
                k = gallop_left(tmp, a[ca], 0, len_b, len_b - 1)
                wins_b = len_b - k
                if wins_b > 0:
                    dest -= wins_b
                    ct -= wins_b
                    a[dest + 1:dest + 1 + wins_b] = tmp[ct + 1:ct + 1 + wins_b]
                    len_b -= wins_b
                    if len_b == 1:
                        return copy_a()
                    if len_b == 0:
                        return succeed()
                a[dest] = a[ca]
                dest -= 1
                ca -= 1
                len_a -= 1
                if len_a == 0:
                    return succeed()
            min_gallop += 1
            state["min_gallop"] = min_gallop

    def merge_at(i: int) -> None:
        base_a, len_a = runs[i]
        base_b, len_b = runs[i + 1]
        runs[i][1] = len_a + len_b
        del runs[i + 1]
        k = gallop_right(a, a[base_b], base_a, len_a, 0)
        base_a += k
        len_a -= k
        if len_a == 0:
            return
        len_b = gallop_left(a, a[base_a + len_a - 1], base_b, len_b, len_b - 1)
        if len_b == 0:
            return
        if len_a <= len_b:
            merge_low(base_a, len_a, base_b, len_b)
        else:
            merge_high(base_a, len_a, base_b, len_b)

    def invariant(k: int) -> bool:
        if k < 2:
            return True
        return runs[k - 2][1] > runs[k - 1][1] + runs[k][1]

    def merge_collapse() -> None:
        while len(runs) > 1:
            k = len(runs) - 2
            if not invariant(k + 1) or not invariant(k):
                if runs[k - 1][1] < runs[k + 1][1]:
                    k -= 1
                merge_at(k)
            elif runs[k][1] <= runs[k + 1][1]:
                merge_at(k)
            else:
                break

    nn, r = n, 0
    while nn >= 64:
        r |= nn & 1
        nn >>= 1
    min_run = nn + r
    low, remaining = 0, n
    while remaining:
        run = count_and_make_run(low, low + remaining)
        if run < min_run:
            forced = min(min_run, remaining)
            binary_insertion(low, low + run, low + forced)
            run = forced
        runs.append([low, run])
        merge_collapse()
        low += run
        remaining -= run
    while len(runs) > 1:
        k = len(runs) - 2
        if k > 0 and runs[k - 1][1] < runs[k + 1][1]:
            k -= 1
        merge_at(k)
    return a
