"""Engine log-line hygiene: the Python twin of UI-source/electron/log-filter.js.

On desktop the Electron host reads an engine process's stdout/stderr and
filters each line (runs-host.js `_logLine` → download_line here, engine-host.js
`_line` → op_line) before it reaches the LogPanel or the Search tab's log. On Android the core's process reads the
engine processes' pipes (hosts/proc_engine.py), so the same three steps run
here: strip ANSI colour escapes, drop Playwright-teardown noise, classify the
level the LogPanel colours by.

This is a PORT, kept identical on purpose (one LogPanel, one set of colours):
tests/test_aio_core_logfilter.py runs log-filter.js under node over a fixture
and compares every line's verdict. Change both files together.

JS regex semantics that matter in the port:
- `\\w`, `\\d`, `\\b` and the `i` flag are ASCII-only in a JS regex without the
  `u` flag → re.ASCII here;
- `\\s` and String.trim() use ECMAScript's whitespace set (jsval.JS_WS), which
  re.ASCII's `\\s` would narrow, so the set is spelled out.

Read by: aio_core/hosts/proc_engine.py. Depends on: jsval.py (JS_WS).
"""

from __future__ import annotations

import re
from typing import Optional

from .jsval import JS_WS

_S = "[" + re.escape(JS_WS) + "]"  # JS \s

# log-filter.js NOISY_LINE_RE, alternative for alternative.
NOISY_LINE_RE = re.compile(
    "|".join([
        r"\b(EPIPE|BrokenPipeError|ConnectionResetError)\b",
        r"node:events:\d",
        r"node:internal/(net|streams|process|timers|destroy)",
        r"playwright[\\/]driver",
        r"\bPipeTransport\b",
        r"\bDispatcherConnection\b",
        r"\bBrowserContextDispatcher\b",
        r"\bCRBrowserContext\b",
        rf"^{_S}*throw{_S}+er\b",
        r"(Unhandled|Emitted) '\w+' event",
        rf"^{_S}*errno:{_S}*-?\d+",
        rf"^{_S}*syscall:{_S}*['\"]",
        r"^Node\.js v\d",
        rf"^{_S}*\^{_S}*$",
        rf"^{_S}*[{{}}],?{_S}*$",
    ]),
    re.ASCII,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# runs-host.js DOWNLOAD_SUCCESS_RE: the download stream's "paint this green".
DOWNLOAD_SUCCESS_RE = re.compile(r"Done\.|saved →|✓|Completed|recovered", re.ASCII | re.IGNORECASE)

_BANG_RE = re.compile(r"^\[!\]")
_TRACEBACK_RE = re.compile(r"^Traceback ")
_ERROR_RE = re.compile(r"^\w*?Error:", re.ASCII)
_FAILED_RE = re.compile(r"\bFAILED\b", re.ASCII)
_WARNING_RE = re.compile(r"Warning:|warning:|⚠", re.ASCII | re.IGNORECASE)
_INDENT_RE = re.compile(rf"^{_S}{{2,}}")


def strip_ansi(raw: str) -> str:
    return _ANSI_RE.sub("", raw) if "\x1b" in raw else raw


def classify(line: str, success_re: "re.Pattern[str]" = DOWNLOAD_SUCCESS_RE) -> str:
    """log-filter.js classifyLogLevel: error | warning | success | verbose | info."""
    trimmed = line.strip(JS_WS)
    if _BANG_RE.search(trimmed) or _TRACEBACK_RE.search(trimmed) or _ERROR_RE.search(trimmed):
        return "error"
    if _FAILED_RE.search(line):
        return "error"
    if _WARNING_RE.search(line):
        return "warning"
    if success_re.search(line):
        return "success"
    if _INDENT_RE.search(line):
        return "verbose"
    return "info"


# engine-host.js SUCCESS_RE, per streaming op kind; other kinds paint nothing green.
OP_SUCCESS_RE = {"search": re.compile(r"--auto-pick selected|alignment", re.ASCII | re.IGNORECASE)}
_NEVER_RE = re.compile(r"(?!)")


def op_line(raw: str, kind: str) -> Optional[tuple[str, str]]:
    """engine-host.js `_line` (a streamed op's stderr line): (line, level), or
    None when dropped (empty before or after stripping ANSI, or noise). Unlike
    download_line, a whitespace-only line is kept and the tail is not special."""
    if not raw:
        return None
    line = strip_ansi(raw)
    if not line or NOISY_LINE_RE.search(line):
        return None
    return line, classify(line, OP_SUCCESS_RE.get(kind, _NEVER_RE))


def download_line(raw: str, is_tail: bool = False) -> Optional[tuple[str, str]]:
    """runs-host.js `_logLine`: (line, level) for the LogPanel, or None when the
    line is dropped (empty, noise, or a whitespace-only trailing partial line)."""
    if not raw:
        return None
    line = strip_ansi(raw)
    if is_tail and not line.strip(JS_WS):
        return None
    if NOISY_LINE_RE.search(line):
        return None
    return line, classify(line)
