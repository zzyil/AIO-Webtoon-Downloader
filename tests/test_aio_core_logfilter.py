"""aio_core/logfilter.py against its original, UI-source/electron/log-filter.js.

Runs the JS under node over a fixture of log lines (real engine wording, the
Playwright crash dump the noise filter exists for, and the regex edge cases
where JS and Python differ by default: Unicode whitespace, non-ASCII word
characters, case folding) and expects the same verdict for every line.
Skipped without node on PATH.
"""

import json
import os
import shutil
import subprocess

import pytest

from aio_core import logfilter

NODE = shutil.which("node")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

LINES = [
    "",
    "   ",
    "Fetching chapter list…",
    "Chapter 12 (34 pages)",
    "  page 3/34 retry 1",
    "\tindented with a tab",
    " \tspace then tab",
    "\u00a0\u00a0two no-break spaces then text",
    "\u3000\u3000ideographic spaces",
    "\x1c\x1cfile separators are not JS whitespace",
    "[!] Failed to fetch comic data",
    "   [!] indented bang",
    "[!?] not really",
    "Traceback (most recent call last):",
    '  File "aio-dl.py", line 12, in main',
    "ValueError: bad chapter",
    "Error: write EPIPE",
    "requests.exceptions.ConnectionError: boom",
    "KeyError: 'WEBP'",
    "ÉError: non-ascii word char before Error",
    "First variant failed, trying 9 more",
    "3 tests FAILED",
    "FAILEDX is not a word",
    "DeprecationWarning: old flag",
    "warning: slow host",
    "WARNING: shouting",
    "⚠ rate limited",
    "Done.",
    "DONE. in capitals",
    "CBZ saved → Chapter_1.cbz",
    "✓ Chapter 5",
    "completed 3 of 4",
    "Recovered 2 chapters",
    "\x1b[90m    errno: -4047,\x1b[39m",
    "\x1b[31m[!] red error\x1b[0m",
    "    at PipeTransport.send (C:\\x\\playwright\\driver\\package\\lib\\server\\pipeTransport.js:1:1)",
    "    at node:internal/streams/destroy:1",
    "node:events:497",
    "      throw er; // Unhandled 'error' event",
    "      ^",
    "{",
    "},",
    "}  ",
    "  syscall: 'write'",
    '  syscall: "write"',
    "Emitted 'error' event on Socket instance at:",
    "Node.js v20.11.0",
    "BrokenPipeError: [Errno 32] Broken pipe",
    "xEPIPEx no word boundary",
    "ConnectionResetError(104)",
    "DispatcherConnection closed",
    "playwright/driver/node",
    "errno: 5",
    "a line with errno: 5 inside",
    "\u2028line separator first",
    "ſaved → long s does not fold to s",
    "K is the Kelvin sign: no fold to k in warning: text",
]


def _js_verdicts(tail: bool) -> list:
    script = r"""
const { NOISY_LINE_RE, stripAnsi, classifyLogLevel } = require(process.argv[1]);
const SUCCESS = /Done\.|saved →|✓|Completed|recovered/i;
const lines = JSON.parse(require("fs").readFileSync(0, "utf8"));
const tail = process.argv[2] === "1";
const out = lines.map((raw) => {
  if (!raw) return null;
  const line = stripAnsi(raw);
  if (tail && !line.trim()) return null;
  if (NOISY_LINE_RE.test(line)) return null;
  return [line, classifyLogLevel(line, SUCCESS)];
});
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run(
        [NODE, "-e", script, os.path.join(ROOT, "UI-source", "electron", "log-filter.js"), "1" if tail else "0"],
        input=json.dumps(LINES), capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(res.stdout)


@pytest.mark.skipif(not NODE, reason="node not on PATH")
@pytest.mark.parametrize("tail", [False, True])
def test_every_line_gets_the_js_verdict(tail):
    want = _js_verdicts(tail)
    got = [logfilter.download_line(raw, tail) for raw in LINES]
    got = [list(v) if v is not None else None for v in got]
    diff = [(raw, w, g) for raw, w, g in zip(LINES, want, got) if w != g]
    assert not diff, diff


@pytest.mark.skipif(not NODE, reason="node not on PATH")
def test_success_regex_matches_runs_host():
    """The fixture's JS side spells DOWNLOAD_SUCCESS_RE out; this pins it to runs-host.js."""
    with open(os.path.join(ROOT, "UI-source", "electron", "core", "runs-host.js"), encoding="utf-8") as f:
        src = f.read()
    assert r"const DOWNLOAD_SUCCESS_RE = /Done\.|saved →|✓|Completed|recovered/i;" in src


def test_levels_without_node():
    assert logfilter.download_line("[!] x") == ("[!] x", "error")
    assert logfilter.download_line("  detail") == ("  detail", "verbose")
    assert logfilter.download_line("Error: write EPIPE") is None
    assert logfilter.download_line("") is None
    assert logfilter.download_line("  ", is_tail=True) is None
    assert logfilter.download_line("  ") == ("  ", "verbose")


def _js_op_verdicts(kind: str) -> list:
    """engine-host.js `_line`, transcribed (it is a method on a class that
    spawns processes): the same three steps with its SUCCESS_RE table."""
    script = r"""
const { NOISY_LINE_RE, stripAnsi, classifyLogLevel } = require(process.argv[1]);
const SUCCESS_RE = { search: /--auto-pick selected|alignment/i };
const NEVER_RE = /(?!)/;
const successRe = SUCCESS_RE[process.argv[2]] || NEVER_RE;
const lines = JSON.parse(require("fs").readFileSync(0, "utf8"));
const out = lines.map((raw) => {
  if (!raw) return null;
  const line = stripAnsi(raw);
  if (!line || NOISY_LINE_RE.test(line)) return null;
  return [line, classifyLogLevel(line, successRe)];
});
process.stdout.write(JSON.stringify(out));
"""
    res = subprocess.run(
        [NODE, "-e", script, os.path.join(ROOT, "UI-source", "electron", "log-filter.js"), kind],
        input=json.dumps(OP_LINES), capture_output=True, text=True, encoding="utf-8", check=True)
    return json.loads(res.stdout)


OP_LINES = LINES + ["[*] --auto-pick selected MangaDex", "page Alignment 0.93", "\x1b[0m", "   ", "list ALIGNMENT"]


@pytest.mark.skipif(not NODE, reason="node not on PATH")
@pytest.mark.parametrize("kind", ["search", "list", "caps"])
def test_op_lines_get_engine_hosts_verdict(kind):
    want = _js_op_verdicts(kind)
    got = [logfilter.op_line(raw, kind) for raw in OP_LINES]
    got = [list(v) if v is not None else None for v in got]
    diff = [(raw, w, g) for raw, w, g in zip(OP_LINES, want, got) if w != g]
    assert not diff, diff


@pytest.mark.skipif(not NODE, reason="node not on PATH")
def test_op_success_regex_matches_engine_host():
    with open(os.path.join(ROOT, "UI-source", "electron", "core", "engine-host.js"), encoding="utf-8") as f:
        src = f.read()
    assert "const SUCCESS_RE = { search: /--auto-pick selected|alignment/i };" in src
    assert "if (!line || NOISY_LINE_RE.test(line)) return;" in src
