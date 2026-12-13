"""The core's argv read by aio-dl.py's REAL argparse parser (plan §14.4,
"semantic argv check").

tests/test_aio_core_argv.py proves the core builds the same TOKENS the old JS
built; this proves the engine reads them as meant: every argv the golden corpus
produces (plus resume argv), with the host's --events-jsonl in front as
electron/core/runs-host.js spawns it, must parse without error, put the URL(s)
in comic_url, and give each flag's dest the value the core emitted (converted
by the flag's own argparse `type`). A flag the engine does not know, a value
argparse would swallow as a URL, or a nargs mismatch fails here.

The parser is built inline in aio-dl.py main(); it is captured by replacing
ArgumentParser.parse_args for the duration of one main() call (main stops
there, before any side effect: the first statement after parse_args is list
normalisation).
"""

from __future__ import annotations

import argparse
import importlib
import json
import sys
import tempfile
from pathlib import Path

import pytest

from aio_core import argv as A
from aio_core import recipe as R

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "fixtures" / "aio_core_argv_golden.json").read_text(encoding="utf-8"))


class _Parsed(Exception):
    def __init__(self, parser, ns):
        self.parser, self.ns = parser, ns


@pytest.fixture(scope="module")
def parse():
    sys.path.insert(0, str(ROOT))
    mod = importlib.import_module("aio-dl")
    real = argparse.ArgumentParser.parse_args

    def run(argv):
        def fake(self, args=None, namespace=None):
            raise _Parsed(self, real(self, argv))
        argparse.ArgumentParser.parse_args = fake
        try:
            mod.main()
        except _Parsed as p:
            return p.parser, p.ns
        finally:
            argparse.ArgumentParser.parse_args = real
        raise AssertionError("aio-dl.py main() never reached parse_args")
    return run


def _check(parser, ns, argv, urls):
    assert ns.comic_url == urls, argv
    actions = parser._option_string_actions
    i = 0
    while i < len(argv) - len(urls):
        tok = argv[i]
        assert tok.startswith("--"), (tok, argv)
        flag, _, attached = tok.partition("=")
        act = actions.get(flag)
        assert act is not None, f"engine has no {flag}"
        if act.nargs == 0:  # store_true / store_false / store_const
            assert getattr(ns, act.dest) == act.const, (flag, getattr(ns, act.dest))
            i += 1
            continue
        if attached:
            raw = attached
            i += 1
        else:
            raw = argv[i + 1]
            i += 2
        want = act.type(raw) if callable(act.type) else raw
        got = getattr(ns, act.dest)
        if isinstance(got, list):
            assert want in got or [want] == got, (flag, raw, got)
        elif act.choices is None and isinstance(want, float):
            assert float(got) == want, (flag, raw, got)
        else:
            assert got == want, (flag, raw, got)


@pytest.mark.parametrize("i", [i for i, c in enumerate(GOLDEN["cases"]) if not c.get("error")])
def test_golden_argv_parses_as_meant(parse, i):
    case = GOLDEN["cases"][i]
    settings = GOLDEN["settings"][case["s"]]
    final = R.final_args(case["recipe"], settings)
    argv = A.build_engine_argv(final, case["url"], settings)
    urls = case["url"] if isinstance(case["url"], list) else [case["url"]]
    w = argv[argv.index("--width") + 1] if "--width" in argv else None
    if w is not None and not w.lstrip("-").isdigit():
        # The fuzz corpus's junk widths ("abc", NaN from parseInt): the New tab's
        # width box is type="number" (the browser hands "" for junk), so only a
        # hand-edited settings file or saved queue gets here — and the engine
        # refuses at spawn with a usage error, never silently mis-reads it.
        with pytest.raises(SystemExit):
            parse(["--events-jsonl", *argv])
        return
    parser, ns = parse(["--events-jsonl", *argv])
    assert ns.events_jsonl is True
    _check(parser, ns, argv, urls)


@pytest.mark.parametrize("kind,fmt,layout", [("chapter", None, None), ("volume", "epub", "page"), ("chapter", "cbz", None)])
def test_resume_argv_parses_as_meant(parse, kind, fmt, layout):
    with tempfile.TemporaryDirectory() as d:
        for s in GOLDEN["settings"][:6]:
            argv = A.build_resume_argv(url="https://x.example/s", tmp_dir=d, kind=kind, fmt=fmt,
                                       epub_layout=layout, settings=s)
            parser, ns = parse(["--events-jsonl", *argv])
            _check(parser, ns, argv, ["https://x.example/s"])
            assert ns.restore_parameters is True
            assert ns.download_volumes is (kind == "volume")


def test_every_flag_the_builder_knows_parses(parse):
    """The corpus never reaches some flags (the --jobs supervisor knobs, the
    non-default modernize knobs…): set every key argv.py maps, with a value
    the engine's own action accepts, and parse the lot."""
    parser, _ = parse(["--events-jsonl", "https://x.example/s"])
    actions = parser._option_string_actions

    def sample(flag):
        act = actions[flag]
        if act.choices:
            return list(act.choices)[-1]
        if act.type in (int, float) or getattr(act.type, "__name__", "") in ("int", "float"):
            return 3
        return "x"

    args = {key: sample(flag) for key, flag in A._VALUED_FLAGS}
    args.update({key: True for key, _ in A._BOOL_FLAGS})
    args.update({
        "format": "cbz", "quality": 100, "scaling": 100, "width": "", "aspectRatio": "", "noProcessing": False,
        "chapters": "1-3", "mtl": "exclude", "disabledSites": ["a", "b"], "collapseSplits": True,
        "cbzPreserveOriginals": True, "multiSourceLazy": True,
        "webtoonRecompressQuality": 70, "webtoonRecompressMethod": 5,
        "modernizeFormat": "avif", "modernizeDistance": 2, "modernizeQuality": 80,
        "modernizeAvifSpeed": 0, "modernizeMinSaving": 0.8, "modernizeEffort": 5,
    })
    argv = A.build_cli_args(args) + ["https://x.example/s"]
    emitted = {t.split("=")[0] for t in argv if t.startswith("--")}
    for flag in ("--job-hard-timeout", "--coord-dir", "--modernize-avif-speed", "--modernize-effort",
                 "--modernize-min-saving", "--webtoon-recompress-method", "--multi-source-lazy", "--disable-sites"):
        assert flag in emitted, flag
    parser, ns = parse(["--events-jsonl", *argv])
    _check(parser, ns, argv, ["https://x.example/s"])


def test_check_catches_a_flag_the_engine_lacks(parse):
    """The checker itself: an unknown flag must fail the parse, not pass."""
    with pytest.raises(SystemExit):
        parse(["--events-jsonl", "--no-such-flag", "https://x.example/s"])
