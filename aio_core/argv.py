"""Download args dict -> aio-dl.py argv, plus the Resource Limits resolver.

Owns the single chokepoint every download spawn goes through on every
platform: the New tab, a search result, a library update, a Sync row and a
resume all end up in build_engine_argv / build_resume_argv. Ported from the
old UI-source/electron/downloader.js:buildCliArgs + resume() (deleted in P2)
and the download half of UI-source/electron/resource-limits.js (that file
survives only for Device Sync's CPU level); the JS was the
reference, so every quirk below is deliberate behaviour users already have
(golden fixtures: tests/fixtures/aio_core_argv_golden.json, regenerated from the
old JS by tools/_gen_aio_core_goldens.js).

The argv returned here EXCLUDES the interpreter and the script path: the host
adds those (desktop: `python -u aio-dl.py`, electron/core/runs-host.js; Android:
hosts/proc_engine.py hands it to an engine process, hosts/engine_child.py). Values are ported
with JS semantics (aio_core/jsval.py) so a saved settings dict produces the
same command line it always did.

One deliberate change from the JS: --group / --exclude-group are emitted in the
attached `--group=<value>` form. Both flags are `nargs="+"` in aio-dl.py, so the
detached form swallows the positional URL whenever nothing follows it (a group
set with verbose off and no other boolean flag); the attached form stores the
SAME single string, so the run's saved params and resume gating are unchanged.

Consumers: aio_core/downloads.py (every download and resume, both platforms),
aio_core/search.py (the network presets).
"""

from __future__ import annotations

import json
import os
from typing import Any

from . import jsval as js
from .store.settings_schema import platform_default

# ── Resource Limits (Settings → Resource Limits) ──
# HARD OVERRIDE: a level other than "unlimited" REPLACES the manual concurrency
# knobs; "unlimited" leaves them alone. aio_core/search.py caps searches from
# these tables too. Twins: UI-source/src/lib/resourceLimits.js shows the numbers
# in Settings, UI-source/electron/resource-limits.js gives Device Sync its CPU
# level; tests/test_aio_core_argv.py checks all three tables agree.

# Python argparse defaults for the network knobs (aio-dl.py --image-*).
NET_DEFAULTS = {
    "imageConcurrency": 8,
    "imageWorkers": 3,
    "imagePrefetchParallel": 2,
    "imagePrefetchDepth": 2,
    "searchParallelism": 6,
}

NETWORK_PRESETS = {
    "high": {"imageConcurrency": 6, "imageWorkers": 3, "imagePrefetchParallel": 2, "imagePrefetchDepth": 2, "searchParallelism": 5},
    "balanced": {"imageConcurrency": 4, "imageWorkers": 2, "imagePrefetchParallel": 1, "imagePrefetchDepth": 1, "searchParallelism": 3},
    "low": {"imageConcurrency": 2, "imageWorkers": 1, "imagePrefetchParallel": 1, "imagePrefetchDepth": 1, "searchParallelism": 2},
}

# Max-CPU level -> --max-cpu-percent. 100 = no budget (the flag is omitted).
CPU_PRESETS = {"high": 75, "balanced": 50, "low": 25}

_NETWORK_KNOBS = ("imageConcurrency", "imageWorkers", "imagePrefetchParallel", "imagePrefetchDepth")


def norm_level(level: Any) -> str:
    """Any stored level -> a known key; unknown or absent -> "unlimited"."""
    v = level.lower() if isinstance(level, str) else "unlimited"
    return v if v in ("high", "balanced", "low") else "unlimited"


def apply_network_limit(args: dict, level: Any) -> dict:
    """The four download concurrency knobs replaced by the preset (a copy), or
    `args` itself when unlimited."""
    lvl = norm_level(level)
    if lvl == "unlimited":
        return args
    p = NETWORK_PRESETS[lvl]
    return {**args, **{k: p[k] for k in _NETWORK_KNOBS}}


def cpu_percent_for_level(level: Any) -> int:
    lvl = norm_level(level)
    return 100 if lvl == "unlimited" else CPU_PRESETS[lvl]


def apply_resource_limits(args: dict, settings: dict) -> dict:
    """What the old main.js start-download handler (retired in P2) did before
    spawning; build_engine_argv now runs it for every fresh download: network
    preset over the knobs, then maxCpuPercent only below 100 so an Unlimited
    spawn line stays exactly as it was."""
    out = apply_network_limit(args, settings.get("networkLimit"))
    pct = cpu_percent_for_level(settings.get("cpuLimit"))
    if pct < 100:
        out = {**out, "maxCpuPercent": pct}
    return out


def resume_throttle_flags(settings: dict) -> list[str]:
    """CLI flags that make the CURRENT throttle win over the values saved in
    run_params.json, in both directions (always concrete values, so a limit
    lifted since the run started is lifted on resume too). aio-dl.py keeps
    explicit resume-CLI dests over --restore-parameters (grep _user_set_dests)
    and none of these gate resume, so they never cause a re-download."""
    s = settings or {}
    nested = s.get("defaults") if isinstance(s.get("defaults"), dict) else {}

    def pick(v: Any, default: Any) -> Any:
        return default if js.nullish(v) else v

    with_defaults = {
        "imageConcurrency": pick(s.get("imageConcurrency"), NET_DEFAULTS["imageConcurrency"]),
        "imageWorkers": pick(nested.get("imageWorkers"), NET_DEFAULTS["imageWorkers"]),
        "imagePrefetchParallel": pick(s.get("imagePrefetchParallel"), NET_DEFAULTS["imagePrefetchParallel"]),
        "imagePrefetchDepth": pick(s.get("imagePrefetchDepth"), NET_DEFAULTS["imagePrefetchDepth"]),
    }
    eff = apply_network_limit(with_defaults, s.get("networkLimit"))
    return [
        "--image-concurrency", js.string(eff["imageConcurrency"]),
        "--image-workers", js.string(eff["imageWorkers"]),
        "--image-prefetch-parallel", js.string(eff["imagePrefetchParallel"]),
        "--image-prefetch-depth", js.string(eff["imagePrefetchDepth"]),
        "--max-cpu-percent", js.string(cpu_percent_for_level(s.get("cpuLimit"))),
    ]


# ── args dict -> flags ──
# Order matters only for the logged command line (argparse ignores it), but the
# JS order is kept so the spawn line users see and diff stays the same.

# UI key -> valued flag. Why each exists is documented where the UI sets it
# (lib/downloadForm.js DEFAULT_FORM, aio-dl.py's argparse help); notable ones:
#   seriesDir      pins an update download to the row's folder (library recipe)
#   maxCpuPercent  set by apply_resource_limits only below 100
#   mangafireImageConcurrency  pre-2026-05-13 alias aio-dl.py routes onto
#                  --image-concurrency; old saved defaults may still carry it
_VALUED_FLAGS: tuple[tuple[str, str], ...] = (
    ("format", "--format"),
    ("epubLayout", "--epub-layout"),
    ("quality", "--quality"),
    ("scaling", "--scaling"),
    ("width", "--width"),
    ("aspectRatio", "--aspect-ratio"),
    ("chapters", "--chapters"),
    ("seriesDir", "--series-dir"),
    ("language", "--language"),
    ("split", "--split"),
    ("site", "--site"),
    ("cookies", "--cookies"),
    ("group", "--group"),
    ("mtl", "--mtl"),
    ("excludeGroup", "--exclude-group"),
    ("jobs", "--jobs"),
    ("imageWorkers", "--image-workers"),
    ("httpTimeout", "--http-timeout"),
    ("httpMaxRetries", "--http-max-retries"),
    ("httpBackoffBase", "--http-backoff-base"),
    ("httpBackoffCap", "--http-backoff-cap"),
    ("netMinGap", "--net-min-gap"),
    ("multiSourceQualityMin", "--multi-source-quality-min"),
    ("multiSourcePrefetched", "--multi-source-prefetched"),
    ("prefetchImageWorkers", "--prefetch-image-workers"),
    ("imageConcurrency", "--image-concurrency"),
    ("imagePrefetchDepth", "--image-prefetch-depth"),
    ("imagePrefetchParallel", "--image-prefetch-parallel"),
    ("maxCpuPercent", "--max-cpu-percent"),
    ("mangafireImageConcurrency", "--mangafire-image-concurrency"),
    ("missedRetries", "--missed-retries"),
    ("missedLog", "--missed-log"),
    ("jobStallTimeout", "--job-stall-timeout"),
    ("jobHardTimeout", "--job-hard-timeout"),
    ("jobRetries", "--job-retries"),
    ("jobSpawnGap", "--job-spawn-gap"),
    ("coordDir", "--coord-dir"),
    ("metadataSource", "--metadata-source"),
    ("metadataTagMinRank", "--metadata-tag-min-rank"),
    ("novelJob", "--novel-job"),  # text or @file (downloads.py _novel_order)
)

# The two nargs="+" flags emitted in attached form (see the module header).
_ATTACHED_FLAGS = frozenset({"group", "excludeGroup"})

# UI key -> boolean flag, emitted only for an exact `true`. multiSourceLazy is
# absent on purpose: it is absent-means-on, handled after the loop.
_BOOL_FLAGS: tuple[tuple[str, str], ...] = (
    ("keepChapters", "--keep-chapters"),
    ("noFinalFile", "--no-final-file"),
    ("keepImages", "--keep-images"),
    ("multiSource", "--multi-source"),
    ("noProcessing", "--no-processing"),
    ("noCleanup", "--no-cleanup"),
    ("noPartials", "--no-partials"),
    ("mixByUpvote", "--mix-by-upvote"),
    ("verbose", "--verbose"),
    ("debug", "--debug"),
    ("noRetryMissedChapters", "--no-retry-missed-chapters"),
    ("restoreParameters", "--restore-parameters"),
    ("promptUrls", "--prompt-urls"),
    ("seededOnly", "--seeded-only"),
    ("webtoonRecompress", "--webtoon-recompress"),
    ("komikku", "--komikku"),
    ("modernize", "--modernize"),
    ("noFastDownload", "--no-fast-download"),
    ("metadataRefresh", "--metadata-refresh"),
    ("downloadVolumes", "--download-volumes"),
)


def _present(v: Any) -> bool:
    """`v != null`."""
    return not js.nullish(v)


def build_cli_args(args: dict) -> list[str]:
    """Flags for one download's args dict (no URL, no interpreter)."""
    a = args or {}

    def get(k: str) -> Any:
        return a.get(k, js.UNDEFINED)

    out: list[str] = []
    for key, flag in _VALUED_FLAGS:
        value = get(key)
        if js.nullish(value) or value == "":
            continue
        if key == "chapters" and value == "all":
            continue
        # "avoid" is aio-dl.py's --mtl default.
        if key == "mtl" and value == "avoid":
            continue
        if key in _ATTACHED_FLAGS:
            out.append(f"{flag}={js.string(value)}")
        else:
            out.extend([flag, js.string(value)])

    komikku = get("komikku") is True
    fmt = get("format")
    # --webtoon-recompress needs an archive output; aio-dl.py hard-errors on
    # pdf/none. --komikku coerces format->cbz before that check.
    recompress_incompatible = (fmt == "none" or fmt == "pdf") and not komikku
    # --modernize rides the CBZ byte-passthrough fast path and aio-dl.py
    # HARD-errors on any fast-path-disabling flag (grep '--modernize
    # compatibility checks'), so the whole family is stripped when the
    # effective args can't satisfy it. Search/library paths spread raw
    # settings.defaults, which can carry modernize beside a conflicting knob.
    modernize_blocked = (
        (fmt != "cbz" and not komikku)
        or (_present(get("quality")) and js.number(get("quality")) < 100)
        or (_present(get("scaling")) and js.number(get("scaling")) < 100)
        or get("cbzPreserveOriginals") is False
        or get("noProcessing") is True
        or (_present(get("width")) and get("width") != "")
        or (_present(get("aspectRatio")) and get("aspectRatio") != "")
    )

    for key, flag in _BOOL_FLAGS:
        if get(key) is not True:
            continue
        if key == "webtoonRecompress" and recompress_incompatible:
            continue
        if key == "modernize" and modernize_blocked:
            continue
        out.append(flag)

    # Default-ON in Python; only an explicit false emits the negative form.
    if get("cbzPreserveOriginals") is False:
        out.append("--no-cbz-preserve-originals")

    # Lazy multi-source discovery is absent-means-on inside the multi-source
    # opt-in: dicts saved before the field existed must stay lazy.
    if get("multiSource") is True and get("multiSourceLazy") is not False:
        out.append("--multi-source-lazy")

    if get("collapseSplits") is True:
        out.append("--collapse-splits")

    disabled = get("disabledSites")
    if isinstance(disabled, list) and disabled:
        out.extend(["--disable-sites", js.string(disabled)])

    # Valued knobs of the two master toggles: only when the toggle is on, the
    # mode is satisfiable, and the value differs from aio-dl.py's default.
    # Strict (===) comparisons, as in the JS: a string "85" is emitted.
    if get("webtoonRecompress") is True and not recompress_incompatible:
        q = get("webtoonRecompressQuality")
        if _present(q) and not js.strict_eq(q, 85):
            out.extend(["--webtoon-recompress-quality", js.string(q)])
        m = get("webtoonRecompressMethod")
        if _present(m) and not js.strict_eq(m, 4):
            out.extend(["--webtoon-recompress-method", js.string(m)])

    if get("modernize") is True and not modernize_blocked:
        if get("modernizeReversible") is True:
            # UI-level archival preset, no Python flag of its own: the PAIR
            # jxl + distance 0 (auto + 0 would still route colour pages to the
            # always-lossy AVIF branch).
            out.extend(["--modernize-format", "jxl", "--modernize-distance", "0"])
        else:
            mf = get("modernizeFormat")
            if _present(mf) and mf != "auto":
                out.extend(["--modernize-format", js.string(mf)])
            for key, flag, default in (
                ("modernizeDistance", "--modernize-distance", 1.0),
                ("modernizeQuality", "--modernize-quality", 90),
                # speed 0 is a valid non-default, hence !== rather than truthiness
                ("modernizeAvifSpeed", "--modernize-avif-speed", 6),
            ):
                v = get(key)
                if _present(v) and js.number(v) != default:
                    out.extend([flag, js.string(v)])
        # Both apply on either path (effort is pure CPU<->size; min-saving still
        # guards the PNG pixel-lossless tier).
        for key, flag, default in (
            ("modernizeMinSaving", "--modernize-min-saving", 0.92),
            ("modernizeEffort", "--modernize-effort", 7),
        ):
            v = get(key)
            if _present(v) and js.number(v) != default:
                out.extend([flag, js.string(v)])

    return out


def _urls(url: Any) -> list[str]:
    if isinstance(url, list):
        return [js.string(u) for u in url]
    return [js.string(url)]


def build_engine_argv(args: dict, url: Any, settings: dict) -> list[str]:
    """argv for a fresh download: resource limits applied from the CURRENT
    settings, then the flags, then the URL(s) last (several URLs = one batch
    process, aio-dl.py's --jobs supervisor)."""
    return [*build_cli_args(apply_resource_limits(args or {}, settings or {})), *_urls(url)]


# Format fallbacks for a resume with no format chosen, in the JS's order:
# run_meta.json (aio-dl.py writes `format` on every run, because run_params
# omits it on purpose so a resume can pick a new format), ui_meta.json (written
# by the app when the run's tmp folder first appeared), run_params.json (legacy
# folders), then the platform's default (settings_schema.platform_default:
# "pdf" on desktop).
_FORMAT_SOURCES = ("run_meta.json", "ui_meta.json", "run_params.json")


def resume_format(tmp_dir: str, settings: Any = None) -> str:
    for name in _FORMAT_SOURCES:
        try:
            with open(os.path.join(tmp_dir, name), "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        fmt = data.get("format") if isinstance(data, dict) else None
        if js.truthy(fmt):
            return js.string(fmt)
    return platform_default(settings, "format")


def build_resume_argv(
    *, url: Any, tmp_dir: str, kind: str, fmt: Any, epub_layout: Any, settings: dict
) -> list[str]:
    """argv that continues `tmp_dir` with --restore-parameters.

    `kind` comes from the tmp folder's NAME (tmp_ vs tmpvol_), because aio-dl.py
    picks the folder from the CLI before it reads any saved params (grep
    "must forward --download-volumes" there). --verbose stays: the
    desktop log panel has always shown a resume's chapter lines."""
    f = js.string(fmt) if js.truthy(fmt) else resume_format(tmp_dir, settings)
    argv = ["--restore-parameters", "--format", f]
    if kind == "volume":
        argv.append("--download-volumes")
    if f == "epub" and js.truthy(epub_layout):
        argv.extend(["--epub-layout", js.string(epub_layout)])
    argv.extend(resume_throttle_flags(settings))
    argv.extend(["--verbose", js.string(url)])
    return argv
