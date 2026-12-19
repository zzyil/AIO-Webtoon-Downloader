"""Queue recipes: how a download's args are built, resolved when it STARTS.

A queued download stores a recipe `{kind, input}`, not args, so a Settings save
reaches items that are still waiting (user rule 2026-10-17: every setting is
resolved at start; only a field the user explicitly changed in a per-download
form keeps the user's value). `final_args(recipe, settings)` re-runs the same
builder the UI path used against the settings passed in.

  kind          input                                   who queues it
  defaultsPlus  {jobArgs}                               Sync (App.jsx onQueueDownload)
  library       {meta:{format,language,site},           LibraryTab update downloads;
                 chapters, folderPath, kind?}           kind "volume" = volume run
  search        {searchArgs, dialogEdits, extraArgs}    Search tab dialog, App.startFoundDownload;
                                                        dialogEdits.downloadVolumes = volume run
  newTab        {formEdits, urlCount}                   New tab
  novel         {job, site?, folderPath?, title?,       every novel download, finish and
                 editionName?}                          regroup; job = novels/job.py's fields
                                                        without v and default_layout

A novel never reads settings.defaults' comic choices (format, Komikku mode, groups…):
its files follow settings.novelFiles, and that only until the series has a layout of
its own (novels/job.py default_layout).

Ported from UI-source/src/lib/queueRecipe.js, downloadArgs.js and the args half
of downloadForm.js (P2). The renderer still builds the recipe objects
(libraryRecipe, the forms' sparse edits) and renders the forms from its own
DEFAULT_FORM (UI-source/src/lib/downloadForm.js), a twin of the one here: change
both (tests/test_aio_core_argv.py test_default_form_twin_matches_the_renderer).

JS semantics are kept exactly (aio_core/jsval.py): `undefined` values travel
through the spreads as jsval.UNDEFINED, because `{...rest, ...built}` with
`built.site === undefined` REMOVES a site the defaults carried, and only
final_args strips them. Golden fixtures from the old JS:
tests/fixtures/aio_core_argv_golden.json (recipes and argv together).

A recipe persists in download_queue.json, so changing an input shape must keep
reading the old one. Consumer: aio_core/downloads.py (an item's start and the
Queue tab's badges, handed to queue.py as callbacks).
"""

from __future__ import annotations

import json
from typing import Any

from novels import job as novel_job

from . import jsval as js
from .store.settings_schema import platform_default

U = js.UNDEFINED

KOMIKKU_VOLUMES_MESSAGE = (
    "Volume downloads are off while Komikku mode is on (Komikku output is per chapter)."
)


class RecipeError(ValueError):
    """A recipe that cannot be resolved (malformed input, or a combination the
    engine would silently turn into something else). The queue drops the item
    rather than retrying it forever."""


# ── New-tab form defaults ──
# Match aio-dl.py's defaults, except quality=100 (not argparse's 85): any
# explicit --quality < 100 disables the CBZ byte-passthrough fast path (Phase
# G4), and the New tab always sends --quality. Each field's meaning is
# documented where the UI renders it (components/DownloadTab.jsx) and in
# aio-dl.py's argparse help. downloadVolumes is JOB data (only valid for a URL
# on a site with native volumes): never inherited from settings.defaults.
DEFAULT_FORM: dict[str, Any] = {
    "urls": "",
    "format": "pdf",
    "epubLayout": "vertical",
    "quality": 100,
    "scaling": 100,
    "width": "",
    "aspectRatio": "",
    "chapters": "all",
    "language": "en",
    "noPartials": False,
    "keepChapters": False,
    "noFinalFile": False,
    "keepImages": False,
    "noProcessing": False,
    "noCleanup": False,
    "splitMode": "none",
    "splitValue": "",
    "group": "",
    "excludeGroup": "",
    "mtl": "avoid",
    "mixByUpvote": False,
    "cookies": "",
    "jobs": 1,
    "imageWorkers": 3,
    "httpTimeout": 30,
    "httpMaxRetries": 6,
    "httpBackoffBase": 1.0,
    "httpBackoffCap": 45,
    "netMinGap": 0.25,
    "missedRetries": 2,
    "noRetryMissedChapters": False,
    "multiSource": False,
    "multiSourceQualityMin": 0.65,
    "multiSourceLazy": True,
    "cbzPreserveOriginals": True,
    "webtoonRecompress": False,
    "webtoonRecompressQuality": 85,
    "webtoonRecompressMethod": 4,
    "modernize": False,
    "modernizeReversible": False,
    "modernizeFormat": "auto",
    "modernizeQuality": 90,
    "modernizeDistance": 1.0,
    "modernizeMinSaving": 0.92,
    "modernizeEffort": 7,
    "modernizeAvifSpeed": 6,
    "komikku": False,
    "downloadVolumes": False,
}


def _defaults(s: Any) -> dict:
    """`s?.defaults || {}`."""
    return js.spread(js.or_(js.get(s, "defaults"), {}))


def form_defaults(s: Any) -> dict:
    """What an untouched New tab shows: form defaults under settings.defaults.
    DEFAULT_FORM's "pdf" is desktop's; on Android the resolved settings carry
    the platform's format in `defaults` (settings_schema.PLATFORM_DEFAULTS)."""
    return {**DEFAULT_FORM, "format": platform_default(s, "format"), **_defaults(s), "downloadVolumes": False}


def recompress_allowed(form: dict) -> bool:
    return (
        js.truthy(form.get("komikku"))
        or form.get("format") == "cbz"
        or form.get("format") == "epub"
    )


def modernize_allowed(form: dict) -> bool:
    return js.truthy(form.get("komikku")) or form.get("format") == "cbz"


def _trim(v: Any, what: str) -> str:
    """`v.trim()` — a non-string throws in JS, which made the recipe unreadable."""
    if not isinstance(v, str):
        raise RecipeError(f"queue recipe: {what} must be a string")
    return v.strip(" \t\n\r\v\f ﻿  ")


def _ne(a: Any, b: Any) -> bool:
    return not js.strict_eq(a, b)


def build_new_tab_args(form: dict, s: Any, edits: dict | None = None, url_count: Any = 1) -> dict:
    """Ported from the old lib/downloadForm.js buildNewTabArgs (P2); the only
    implementation now. `form` is the displayed form
    ({...form_defaults, ...edits}); mtl / excludeGroup present in `edits` are
    emitted even at their defaults so global_args' Settings value can't
    override an explicit choice (build_cli_args drops both values anyway)."""
    edits = edits if isinstance(edits, dict) else {}
    f = lambda k: form.get(k, U)  # noqa: E731 — JS property read
    args: dict[str, Any] = {
        "format": f("format"),
        "quality": f("quality"),
        "language": f("language"),
        "verbose": js.get(s, "verboseAlways") is not False,
    }
    if _ne(f("scaling"), 100):
        args["scaling"] = f("scaling")
    if f("format") == "epub":
        args["epubLayout"] = f("epubLayout")
    if js.truthy(f("width")):
        args["width"] = js.parse_int(f("width"))
    if js.truthy(f("aspectRatio")):
        args["aspectRatio"] = f("aspectRatio")
    if _ne(f("chapters"), "all"):
        args["chapters"] = f("chapters")
    for key in ("noPartials", "keepChapters", "noFinalFile", "keepImages", "noProcessing", "noCleanup",
                "noRetryMissedChapters"):
        if js.truthy(f(key)):
            args[key] = True
    if _ne(f("missedRetries"), 2):
        args["missedRetries"] = f("missedRetries")
    if js.truthy(f("multiSource")):
        args["multiSource"] = True
        if _ne(f("multiSourceQualityMin"), 0.65):
            args["multiSourceQualityMin"] = f("multiSourceQualityMin")
        # absent-means-on; only the opt-out is forwarded
        if f("multiSourceLazy") is False:
            args["multiSourceLazy"] = False
    if f("cbzPreserveOriginals") is False:
        args["cbzPreserveOriginals"] = False
    if js.truthy(f("webtoonRecompress")) and recompress_allowed(form):
        args["webtoonRecompress"] = True
        args["webtoonRecompressQuality"] = f("webtoonRecompressQuality")
        args["webtoonRecompressMethod"] = f("webtoonRecompressMethod")
    if js.truthy(f("komikku")):
        args["komikku"] = True
    # Refused under Komikku rather than sent: --komikku turns --download-volumes
    # off, so "volumes 1-3" would quietly become chapters 1-3.
    if js.truthy(f("downloadVolumes")):
        if js.truthy(f("komikku")):
            raise RecipeError(KOMIKKU_VOLUMES_MESSAGE)
        args["downloadVolumes"] = True
    if js.truthy(f("modernize")) and modernize_allowed(form):
        args["modernize"] = True
        args["modernizeReversible"] = f("modernizeReversible") is True
        for key in ("modernizeFormat", "modernizeDistance", "modernizeQuality", "modernizeMinSaving",
                    "modernizeEffort", "modernizeAvifSpeed"):
            args[key] = f(key)
    if f("splitMode") == "size" and js.truthy(f("splitValue")):
        args["split"] = f("splitValue")
    if f("splitMode") == "chapters" and js.truthy(f("splitValue")):
        args["split"] = f"{js.string(f('splitValue'))}ch"
    group = _trim(f("group"), "group")
    if group:
        args["group"] = group
    exclude = _trim(f("excludeGroup"), "excludeGroup")
    if exclude or "excludeGroup" in edits:
        args["excludeGroup"] = exclude
    if (js.truthy(f("mtl")) and f("mtl") != "avoid") or "mtl" in edits:
        args["mtl"] = f("mtl")
    if js.truthy(f("mixByUpvote")):
        args["mixByUpvote"] = True
    cookies = _trim(f("cookies"), "cookies")
    if cookies:
        args["cookies"] = cookies
    if js.gt(f("jobs"), 1):
        args["jobs"] = f("jobs")
    for key, default in (("imageWorkers", 3), ("httpTimeout", 30), ("httpMaxRetries", 6),
                         ("httpBackoffBase", 1.0), ("httpBackoffCap", 45), ("netMinGap", 0.25)):
        if _ne(f(key), default):
            args[key] = f(key)
    # Several URLs run as ONE aio-dl.py batch process; --jobs defaults to the
    # URL count unless the user set it.
    if js.gt(url_count, 1):
        args["jobs"] = f("jobs") if js.gt(f("jobs"), 1) else url_count
    return args


# ── Library update downloads ──
# Ported from lib/downloadArgs.js buildLibraryDownloadArgs before P2 deleted it;
# this is now the only implementation (the renderer queues a libraryRecipe and
# the core resolves it here at start).
# Every download built here comes from a "check for updates" flow (a 1-2
# chapter delta), so lazy multi-source is FORCED when multi-source is on: it
# overrides a global lazy opt-out because this result spreads over
# settings.defaults. quality defaults to 100 (XF-2): anything lower disables the
# CBZ byte-passthrough fast path. keep-chapters is NOT special-cased: aio-dl.py
# coerces it itself for a delta that cannot rebuild the combined file (grep
# _final_file_would_shrink).
# seriesDir (--series-dir) pins the run to the folder the update-check row
# showed: a series can be forked across two folders (e.g. after a site rename),
# and without the pin the engine's own allocation could pick the other one.
# aio-dl.py validates the path (inside the library, same series or empty) and
# falls back to its own allocation when it fails (grep
# _resolve_requested_series_dir), so a stale folderPath costs nothing.
def build_library_download_args(meta: Any, d: Any, chapters: Any, verbose_always: Any,
                                folder_path: Any, kind: str = "chapter", s: Any = None) -> dict:
    """s: the resolved settings, only for the platform's format fallback
    (settings_schema.platform_default; None = desktop's "pdf")."""
    m = meta if isinstance(meta, dict) else {}
    dflt = d if isinstance(d, dict) else {}
    g = lambda o, k: o.get(k, U)  # noqa: E731
    is_volume = kind == "volume"
    if is_volume and g(dflt, "komikku") is True:
        raise RecipeError(KOMIKKU_VOLUMES_MESSAGE)
    args: dict[str, Any] = {
        "format": js.or_(g(m, "format"), js.or_(g(dflt, "format"), platform_default(s, "format"))),
        "quality": js.nullish_or(g(dflt, "quality"), 100),
        "chapters": chapters,
        "language": js.or_(g(m, "language"), "en"),
        "site": js.or_(g(m, "site"), U),
        "seriesDir": js.or_(folder_path, U),
        "verbose": js.nullish_or(verbose_always, True),
    }
    if is_volume:
        args["downloadVolumes"] = True
    if js.truthy(g(dflt, "scaling")) and _ne(g(dflt, "scaling"), 100):
        args["scaling"] = g(dflt, "scaling")
    for key in ("keepChapters", "noFinalFile", "keepImages", "noProcessing", "noCleanup"):
        if js.truthy(g(dflt, key)):
            args[key] = True
    for key, default in (("imageWorkers", 3), ("httpTimeout", 30), ("httpMaxRetries", 6)):
        if js.truthy(g(dflt, key)) and _ne(g(dflt, key), default):
            args[key] = g(dflt, key)
    # Volumes have no multi-source (aio-dl.py forces it off).
    if g(dflt, "multiSource") is True and not is_volume:
        args["multiSourceLazy"] = True
    return args


# ── Search tab "Download settings" dialog ──
def search_dialog_initial(s: Any, multi_source: Any) -> dict:
    """What the dialog shows before any edit. multiSource is the SEARCH's own
    flag (its prefetched alternatives only exist for that search), so it is job
    data and never follows Settings; so is downloadVolumes."""
    d = _defaults(s)
    g = lambda k: d.get(k, U)  # noqa: E731
    search_opts = js.get(s, "searchOpts")
    return {
        "format": js.or_(g("format"), platform_default(s, "format")),
        "epubLayout": js.or_(g("epubLayout"), "vertical"),
        "chapters": "all",
        "group": js.or_(g("group"), ""),
        "language": js.or_(g("language"), js.or_(js.get(search_opts, "searchLanguage"), "en")),
        "quality": js.nullish_or(g("quality"), 100),
        "keepChapters": js.truthy(g("keepChapters")),
        "keepImages": js.truthy(g("keepImages")),
        "noFinalFile": js.truthy(g("noFinalFile")),
        "komikku": js.truthy(g("komikku")),
        "multiSource": js.truthy(multi_source),
        "downloadVolumes": False,
    }


def search_dialog_args(form: dict) -> dict:
    f = lambda k: form.get(k, U)  # noqa: E731
    chapters = _trim(js.or_(f("chapters"), ""), "chapters")
    group = _trim(js.or_(f("group"), ""), "group")
    args: dict[str, Any] = {
        "format": f("format"),
        "quality": f("quality"),
        "language": f("language"),
        "keepChapters": f("keepChapters"),
        "keepImages": f("keepImages"),
        "noFinalFile": f("noFinalFile"),
        # Always emitted (false included): settings.defaults spreads UNDER
        # these, so omitting "off" would let a Settings komikku:true win.
        "komikku": js.truthy(f("komikku")),
        "multiSource": f("multiSource"),
    }
    if f("format") == "epub":
        args["epubLayout"] = f("epubLayout")
    if chapters and chapters.lower() != "all":
        args["chapters"] = chapters
    if js.truthy(f("downloadVolumes")):
        if js.truthy(f("komikku")):
            raise RecipeError(KOMIKKU_VOLUMES_MESSAGE)
        args["downloadVolumes"] = True
        # confirm_search_args then drops the prefetched alternatives; aio-dl.py
        # ignores multi-source and groups for volumes anyway.
        args["multiSource"] = False
    elif group:
        args["group"] = group
    return args


def confirm_search_args(search_args: Any, dialog_args: Any) -> dict:
    """The search result's own args under the dialog's; prefetched alternatives
    only feed --multi-source, so they go when multi-source ends up off."""
    out = {**js.spread(search_args), **js.spread(dialog_args)}
    if js.falsy(out.get("multiSource", U)):
        out.pop("prefetchedAlts", None)
        out.pop("multiSourcePrefetched", None)
    return out


# ── App-wide settings every download honours ──
def global_args(s: Any) -> dict:
    """Each knob is skipped while it sits at Python's own default, so older
    saved settings keep producing identical spawn lines. Recipe args spread
    AFTER this and win on conflict."""
    g = lambda k: js.get(s, k)  # noqa: E731
    d = js.get(s, "defaults")
    out: dict[str, Any] = {
        "verbose": g("verboseAlways") is not False,
        # opt-in, absent -> off (XF-4)
        "collapseSplits": g("collapseSplits") is True,
    }
    # Curated sites; stored under searchOpts because Settings and Search share it.
    if js.truthy(js.get(g("searchOpts"), "seededOnly")):
        out["seededOnly"] = True
    mtl = js.get(d, "mtl")
    if js.truthy(mtl) and mtl != "avoid":
        out["mtl"] = mtl
    if js.truthy(js.get(d, "excludeGroup")):
        out["excludeGroup"] = js.get(d, "excludeGroup")
    # -1 = "match --image-workers", resolved Python-side
    for key, default in (("prefetchImageWorkers", -1), ("imageConcurrency", 8),
                         ("imagePrefetchDepth", 2), ("imagePrefetchParallel", 2)):
        if not js.nullish(g(key)) and _ne(g(key), default):
            out[key] = g(key)
    if g("noFastDownload") is True:
        out["noFastDownload"] = True
    source = g("metadataSource")
    if js.truthy(source) and source != "none":
        out["metadataSource"] = source
        if not js.nullish(g("metadataTagMinRank")) and _ne(g("metadataTagMinRank"), 50):
            out["metadataTagMinRank"] = g("metadataTagMinRank")
        if g("metadataRefresh") is True:
            out["metadataRefresh"] = True
    # Disabled sites drop out as multi-source alternatives too (--disable-sites).
    if isinstance(g("disabledSites"), list) and g("disabledSites"):
        out["disabledSites"] = g("disabledSites")
    return out


# ── Novels ──
NOVEL_FILES = {"group": "book", "split": None, "keep": False}


def novel_files(s: Any) -> dict:
    """settings.novelFiles, checked: a broken saved value must not stop every download."""
    saved = js.get(s, "novelFiles")
    try:
        return novel_job.layout({**NOVEL_FILES, **saved}) if isinstance(saved, dict) else dict(NOVEL_FILES)
    except (ValueError, TypeError, KeyError):
        return dict(NOVEL_FILES)


def novel_args(inp: dict, s: Any) -> dict:
    """The whole args of a novel run; global_args and the comic defaults stay out."""
    d = _defaults(s)
    job = {"v": novel_job.VERSION, **_obj(inp.get("job", U), "job"), "default_layout": novel_files(s)}
    try:
        novel_job.parse(json.dumps(job))
    except ValueError as e:
        raise RecipeError(f"queue recipe: {e}") from e
    args: dict[str, Any] = {"format": "epub", "verbose": js.get(s, "verboseAlways") is not False,
                            "site": js.or_(inp.get("site", U), U), "seriesDir": js.or_(inp.get("folderPath", U), U),
                            "cookies": js.or_(d.get("cookies", U), U), "novelJob": job}
    for key in ("httpTimeout", "httpMaxRetries", "httpBackoffBase", "httpBackoffCap", "netMinGap"):
        if not js.nullish(d.get(key, U)):
            args[key] = d[key]
    return js.without_undefined(args)


def novel_display_args(inp: dict, s: Any) -> dict:
    """What cards and badges show. Not the job: its chapter list can be 3,000 long, and
    this goes out with every change of the queue."""
    job = novel_args(inp, s)["novelJob"]
    units = job.get("units")
    return js.without_undefined({"format": "epub", "seriesDir": js.or_(inp.get("folderPath", U), U), "novel": {
        "local": bool(job.get("local")), "units": None if units is None else len(units),
        "layout": job.get("layout"), "answers": len(job.get("answers") or {}) or None, "edition": inp.get("editionName") or None}})


def is_novel(recipe: Any) -> bool:
    return isinstance(recipe, dict) and recipe.get("kind") == "novel"


def _obj(v: Any, what: str) -> dict:
    if js.nullish(v):
        return {}
    if not isinstance(v, dict):
        raise RecipeError(f"queue recipe: {what} must be an object")
    return v


def _without_volumes(d: dict) -> dict:
    """The run kind is the recipe's, never a setting: a stray saved
    downloadVolumes must not turn a chapter update into a volume run."""
    return {k: v for k, v in d.items() if k != "downloadVolumes"}


def resolve(recipe: Any, s: Any) -> dict:
    """The recipe's own args (no global_args). Raises RecipeError on a
    malformed recipe: a restored download_queue.json can hold anything."""
    if not isinstance(recipe, (dict, list)) or js.falsy(recipe):
        raise RecipeError("queue recipe: missing")
    r = recipe if isinstance(recipe, dict) else {}
    inp = _obj(r.get("input", U), "input")
    defaults = _defaults(s)
    kind = r.get("kind", U)
    if kind == "defaultsPlus":
        return {**defaults, **_obj(inp.get("jobArgs", U), "jobArgs")}
    if kind == "library":
        built = build_library_download_args(
            _obj(inp.get("meta", U), "meta"),
            defaults,
            inp.get("chapters", U),
            js.get(s, "verboseAlways"),
            inp.get("folderPath", U),
            "volume" if inp.get("kind", U) == "volume" else "chapter",
            s,
        )
        return {**_without_volumes(defaults), **built}
    if kind == "search":
        search_args = _obj(inp.get("searchArgs", U), "searchArgs")
        form = {
            **search_dialog_initial(s, search_args.get("multiSource", U)),
            **_obj(inp.get("dialogEdits", U), "dialogEdits"),
        }
        return {
            **_without_volumes(defaults),
            **confirm_search_args(search_args, search_dialog_args(form)),
            **_obj(inp.get("extraArgs", U), "extraArgs"),
        }
    if kind == "newTab":
        edits = _obj(inp.get("formEdits", U), "formEdits")
        url_count = js.or_(js.number(inp.get("urlCount", U)), 1)
        return build_new_tab_args({**form_defaults(s), **edits}, s, edits, url_count)
    raise RecipeError(f"queue recipe: unknown kind {js.string(kind) if isinstance(kind, str) else kind!r}")


def final_args(recipe: Any, s: Any) -> dict:
    """The args a recipe spawns with under settings `s` (JSON-clean)."""
    if is_novel(recipe):
        return novel_args(_obj(recipe.get("input", U), "input"), s)
    return js.without_undefined({**global_args(s), **resolve(recipe, s)})
