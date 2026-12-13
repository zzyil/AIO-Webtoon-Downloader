"""aio_core argv + recipe port vs the JavaScript it replaced.

tests/fixtures/aio_core_argv_golden.json was produced by running the pre-P2 JS
builders (lib/queueRecipe.js finalArgsFor, main.js start-download's resource
limits, downloader.js buildCliArgs, resource-limits.js resumeThrottleFlags) over
a seeded corpus at 1d8e8b5; see tools/_gen_aio_core_goldens.js. All of those
except resource-limits.js were deleted in P2, so the fixture is the only
remaining record of the JS behaviour. Every case must come out
the same from aio_core/recipe.py + aio_core/argv.py, with one intended
difference: --group / --exclude-group are emitted attached (`--group=A, B`), the
same stored value without the URL-swallowing nargs hazard (argv.py header).
The fixture's own form defaults must also equal recipe.DEFAULT_FORM.
"""

from __future__ import annotations

import json
import math
import subprocess
import shutil
import tempfile
from pathlib import Path

import pytest

from aio_core import argv as A
from aio_core import recipe as R

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = json.loads((ROOT / "tests" / "fixtures" / "aio_core_argv_golden.json").read_text(encoding="utf-8"))


def _canon(v):
    """JSON as the JS side wrote it: integral floats as ints, NaN as null."""
    if isinstance(v, float):
        if v != v or math.isinf(v):
            return None
        return int(v) if v.is_integer() else v
    if isinstance(v, list):
        return [_canon(x) for x in v]
    if isinstance(v, dict):
        return {k: _canon(x) for k, x in v.items()}
    return v


def _detach(argv):
    """The attached --group=/--exclude-group= form back to the JS's two tokens."""
    out = []
    for tok in argv:
        for flag in ("--group=", "--exclude-group="):
            if tok.startswith(flag):
                out.extend([flag[:-1], tok[len(flag):]])
                break
        else:
            out.append(tok)
    return out


@pytest.mark.parametrize("i", range(len(GOLDEN["cases"])))
def test_recipe_and_argv_match_old_js(i):
    case = GOLDEN["cases"][i]
    settings = GOLDEN["settings"][case["s"]]
    if case.get("error"):
        with pytest.raises((R.RecipeError, ValueError)):
            R.final_args(case["recipe"], settings)
        return
    final = R.final_args(case["recipe"], settings)
    assert _canon(json.loads(json.dumps(_canon(final)))) == case["final"], case["recipe"]
    argv = A.build_engine_argv(final, case["url"], settings)
    assert _detach(argv) == case["argv"]


def test_resume_throttle_flags_match_old_js():
    for s, want in zip(GOLDEN["settings"], GOLDEN["resumeThrottle"]):
        assert A.resume_throttle_flags(s) == want, s


def test_resource_tables_match_old_js():
    t = GOLDEN["tables"]
    assert A.NET_DEFAULTS == t["NET_DEFAULTS"]
    assert A.NETWORK_PRESETS == t["NETWORK_PRESETS"]
    assert A.CPU_PRESETS == t["CPU_PRESETS"]


def test_default_form_matches_old_js():
    assert _canon(R.DEFAULT_FORM) == GOLDEN["defaultForm"]


def test_default_form_twin_matches_the_renderer():
    """Live twin, not the frozen golden: the New tab's form starts from
    lib/downloadForm.js DEFAULT_FORM, the core resolves recipes against
    recipe.DEFAULT_FORM. A field added to one and not the other fails here."""
    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    url = (ROOT / "UI-source" / "src" / "lib" / "downloadForm.js").as_uri()
    script = f"const m = await import({json.dumps(url)}); process.stdout.write(JSON.stringify(m.DEFAULT_FORM));"
    r = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    assert _canon(R.DEFAULT_FORM) == json.loads(r.stdout)


def test_js_limit_tables_equal_the_python():
    """Two JS copies of the presets remain: electron/resource-limits.js (read by
    Device Sync, sync/service.js) and the Settings display twin
    src/lib/resourceLimits.js. They must equal aio_core/argv.py."""
    if not shutil.which("node"):
        pytest.skip("node not on PATH")
    script = r"""
      const rl = require(process.argv[1]);
      process.stdout.write(JSON.stringify({NET_DEFAULTS: rl.NET_DEFAULTS, NETWORK_PRESETS: rl.NETWORK_PRESETS, CPU_PRESETS: rl.CPU_PRESETS}));
    """
    main_copy = ROOT / "UI-source" / "electron" / "resource-limits.js"
    got = json.loads(subprocess.run(["node", "-e", script, str(main_copy)], capture_output=True, text=True, check=True).stdout)
    assert got == {"NET_DEFAULTS": A.NET_DEFAULTS, "NETWORK_PRESETS": A.NETWORK_PRESETS, "CPU_PRESETS": A.CPU_PRESETS}
    # The renderer twin is an ES module: read its object literals as JSON-ish.
    src = (ROOT / "UI-source" / "src" / "lib" / "resourceLimits.js").read_text(encoding="utf-8")
    for name in ("high", "balanced", "low"):
        for knob, value in A.NETWORK_PRESETS[name].items():
            assert f"{knob}: {value}" in src, (name, knob)


def test_group_attached_form_keeps_url_positional():
    """The hazard the attached form exists for: --group as the last flag."""
    argv = A.build_cli_args({"group": "A, B", "verbose": False}) + ["https://x.example/s"]
    assert argv == ["--group=A, B", "https://x.example/s"]


def test_resume_argv_reads_format_fallbacks_in_order():
    with tempfile.TemporaryDirectory() as d:
        assert A.resume_format(d) == "pdf"
        Path(d, "run_params.json").write_text(json.dumps({"format": "epub"}), encoding="utf-8")
        assert A.resume_format(d) == "epub"
        Path(d, "ui_meta.json").write_text(json.dumps({"format": "cbz"}), encoding="utf-8")
        assert A.resume_format(d) == "cbz"
        Path(d, "run_meta.json").write_text("{not json", encoding="utf-8")
        assert A.resume_format(d) == "cbz"
        Path(d, "run_meta.json").write_text(json.dumps({"format": "pdf"}), encoding="utf-8")
        assert A.resume_format(d) == "pdf"
        argv = A.build_resume_argv(url="u", tmp_dir=d, kind="volume", fmt="epub", epub_layout="page",
                                   settings={"cpuLimit": "low"})
        assert argv[:6] == ["--restore-parameters", "--format", "epub", "--download-volumes", "--epub-layout", "page"]
        assert argv[-2:] == ["--verbose", "u"] and "--max-cpu-percent" in argv
