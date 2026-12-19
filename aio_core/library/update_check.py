"""One series' chapter update check, minus the engine run: what to list, and
the diff of the listing against what the library holds. A JavaScript-exact
port of main.js `_checkSeriesUpdates` / `_volumeLabelsOnDisk`, of
update-check-record.js `resultRow`, of library.js `groupEntriesBySeries`, and
of the row patches useUpdateCheck.js applied (cross-outs, queue/dismiss).

Owns:
- prepare(): reads the series' ledgers (the folder plus the peer folders of a
  site-rename fork, grep series_identity_key) and decides the `--list-chapters`
  runs: chapters only, volumes only, both in one run (`--with-volumes`, same
  language), or one run per kind;
- diff(): the listing against the ledgers / the files on disk →
  {ok, newChapters, ignoredChapters, [newVolumes…], total, downloaded,
  checkMode, status, title, updatedMeta} or {error, message?};
- result_row() and the row patches: the Updates panel rows the sweep record
  (aio_core/updates.py) stores and the renderer shows verbatim;
- diff_novel() and the `novel` block of a row: a novel's chapters have no numbers to
  compare, so the engine itself says what each one is (novels/plan.py), and this only
  counts. newChapters stays empty for a novel: everything that reads it takes numbers;
- group_entries_by_series(): one sweep job per SERIES, not per folder.

Exact on purpose (the S4 proof folds recorded listings through the old JS and
this, and compares): JS truthiness, String(), parseFloat, Set insertion order,
and V8's sort for `(a, b) => parseFloat(a) - parseFloat(b)`, which is not a
consistent order once a label is not a number (jsval.sort explains).

Two deliberate changes. A recorded skipped fragment numbered below 1 no longer
hides its chapter (see diff()). And diff() re-reads the ledgers AFTER the
listing (the old code used the copy read before spawning), so a chapter crossed
out or downloaded while the check ran counts (plan §15.6, D-P3-6's addition).

Read by: aio_core/updates.py. Depends on: item_kinds (repo root), jsval, ledger_view, chapters
(the on-disk chapter readers), scan (_readdir, identity, collation options).
Proof: tests/test_aio_core_update_check.py (the old JS, deleted in P3 and
loaded from git 1d8e8b5, vs this, on a fixture library and on recorded real listings).
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Optional

from item_kinds import is_below_first_chapter

from .. import jsval
from .chapters import get_chapters_on_device, get_image_chapters_on_device
from .ledger_view import (item_label, kind_view, novel_block, parse_raw_volume_dir, parse_volume_number_from_name,
                          tracked_kinds, volume_file_base)
from .scan import NATURAL, _readdir, series_identity_key

LEDGER = ".aio_series.json"
LIST_TIMEOUT_MS = 60_000  # main.js: "chapter listing should be fast"
# A novel's check also reads the folder, and opens a book that another program changed.
NOVEL_LIST_TIMEOUT_MS = 180_000
NOVEL_ITEMS = 50  # chapters named in a row; the dialog that shows them all asks the site
_OUTPUT_EXTS = frozenset({"pdf", "epub", "cbz"})


# ── small JS idioms ──

def _get(obj: Any, key: str) -> Any:
    """`obj.key` for a parsed ledger (UNDEFINED off a non-object)."""
    return jsval.get(obj, key)


def _iter(v: Any) -> list:
    """`for (const c of v || [])`: [] when falsy, a list as is, a string's
    characters; TypeError for any other truthy value ("is not iterable")."""
    if jsval.falsy(v):
        return []
    if isinstance(v, list):
        return v
    if isinstance(v, str):
        return list(v)
    raise TypeError(f"{type(v).__name__} is not iterable")


def _map_list(v: Any) -> list:
    """`(v || []).map(...)`'s input: TypeError on a truthy non-array."""
    if jsval.falsy(v):
        return []
    if isinstance(v, list):
        return v
    raise TypeError(f"{type(v).__name__}.map is not a function")


def _by_number(a: Any, b: Any) -> float:
    return jsval.parse_float(a) - jsval.parse_float(b)


def sort_by_number(labels: list) -> list:
    return jsval.sort(labels, _by_number)


def _read_json(path: str) -> Any:
    return jsval.json_parse_file(path)


# ── before the run ──

def _volume_labels_on_disk(folder_path: str, title: Any) -> list:
    """main.js _volumeLabelsOnDisk: "<base> Vol.NN.<ext>" files at the root,
    then images/Volume_N folders. Unreadable folders contribute nothing."""
    base = volume_file_base(title) or volume_file_base(os.path.basename(folder_path))
    out: list = []
    try:
        for name, kind in _readdir(folder_path):
            if kind != "file":
                continue
            n = parse_volume_number_from_name(name, base)
            if n is not None:
                out.append(n)
    except OSError:
        pass
    try:
        for name, kind in _readdir(jsval.path_join(folder_path, "images")):
            n = parse_raw_volume_dir(name) if kind == "dir" else None
            if n is not None:
                out.append(n)
    except OSError:
        pass
    return out


def read_members(folder_path: str, peer_folders: Any) -> Any:
    """[{folderPath, meta}] for the folder and its peers, or an error result.
    A peer whose ledger cannot be read contributes {} (the primary's own
    answer is still worth reporting)."""
    meta_path = jsval.path_join(folder_path, LEDGER)
    if not os.path.exists(meta_path):
        return {"error": "no_metadata"}
    try:
        meta = _read_json(meta_path)
    except (OSError, ValueError):
        return {"error": "invalid_metadata"}
    if meta is None:
        # JS reads `null.url` and throws; the caller reported that as a failure.
        return {"error": "check_failed", "message": "Cannot read properties of null (reading 'url')"}
    if jsval.falsy(_get(meta, "url")):
        return {"error": "no_url"}
    members = [{"folderPath": folder_path, "meta": meta}]
    for peer in peer_folders if isinstance(peer_folders, list) else []:
        peer_meta: Any = {}
        try:
            parsed = _read_json(jsval.path_join(peer, LEDGER))
            if jsval.truthy(parsed) and isinstance(parsed, (dict, list)):
                peer_meta = parsed
        except (OSError, ValueError):
            pass
        members.append({"folderPath": peer, "meta": peer_meta})
    return members


def prepare(folder_path: str, *, peer_folders: Any = None, include_volumes: bool = False,
            collapse_splits: bool = False) -> dict:
    """The runs one check needs, or {"error": …} when it cannot start.

    {"meta", "members", "kinds": [...], "runs": [(role, argv | TypeError)], "plan":
    chapters|volumes|with-volumes|split}. Roles: "chapters" (the listing whose
    series fields are reported), "volumes" (a volume listing), "both"."""
    members = read_members(folder_path, peer_folders)
    if isinstance(members, dict):
        return members
    meta = members[0]["meta"]
    kinds: dict = {}
    for m in members:
        title = jsval.or_(_get(m["meta"], "title"), _get(meta, "title"))
        on_disk = _volume_labels_on_disk(m["folderPath"], title)
        for k in tracked_kinds(m["meta"], volume_files_present=len(on_disk) > 0):
            kinds.setdefault(k, None)
    if novel_block(meta) is not None:
        try:
            args: Any = list_argv(meta, ["--series-dir", folder_path], None, False)
        except TypeError as e:
            args = e
        return {"meta": meta, "members": members[:1], "kinds": ["novel"], "runs": [("novel", args)], "plan": "novel",
                "wantChapters": False, "wantVolumes": False, "timeoutMs": NOVEL_LIST_TIMEOUT_MS}
    kinds.pop("novel", None)
    if include_volumes:
        kinds.setdefault("volume", None)
    want_chapters = "chapter" in kinds
    want_volumes = "volume" in kinds
    chapter_lang = jsval.or_(_get(meta, "language"), "en")
    volume_lang = jsval.or_(kind_view(meta, "volume")["language"], chapter_lang)

    def argv(extra: list, language: Any) -> Any:
        # A run whose argv cannot be built carries the TypeError instead: the
        # old code threw it only when it got to that spawn (a two-run check
        # then still reports its chapter half).
        try:
            return list_argv(meta, extra, language, collapse_splits)
        except TypeError as e:
            return e

    if not want_volumes:
        plan, runs = "chapters", [("chapters", argv([], chapter_lang))]
    elif not want_chapters:
        plan, runs = "volumes", [("both", argv(["--download-volumes"], volume_lang))]
    elif jsval.strict_eq(volume_lang, chapter_lang):
        plan, runs = "with-volumes", [("both", argv(["--with-volumes"], chapter_lang))]
    else:
        plan, runs = "split", [("chapters", argv([], chapter_lang)),
                               ("volumes", argv(["--download-volumes"], volume_lang))]
    return {"meta": meta, "members": members, "kinds": list(kinds), "runs": runs, "plan": plan,
            "wantChapters": want_chapters, "wantVolumes": want_volumes}


def list_argv(meta: Any, extra: list, language: Any, collapse_splits: bool) -> list:
    """main.js runList's args after `-u aio-dl.py` (the host adds those).

    A ledger value that is not text (a numeric site, a list url) raises the
    TypeError Node's spawn threw for it, so the check fails as it did, rather
    than listing with a guessed argument."""
    args = ["--list-chapters", "--verbose"]
    if jsval.truthy(language) and not jsval.strict_eq(language, "en"):
        args += ["--language", language]
    site = _get(meta, "site")
    if jsval.truthy(site):
        args += ["--site", site]
    args += extra
    # Collapse-splits only with a chapter list: volume numbers have no
    # fragments, and the engine forces collapse off in volume mode anyway.
    if collapse_splits and "--download-volumes" not in extra:
        args.append("--collapse-splits")
    args.append(_get(meta, "url"))
    for i, v in enumerate(args):
        if not isinstance(v, str):
            raise TypeError(f'The "args[{i + 2}]" argument must be of type string. {_received(v)}')
    return args


def _received(v: Any) -> str:
    """The tail of Node's ERR_INVALID_ARG_TYPE message."""
    if v is None:
        return "Received null"
    if isinstance(v, (list, dict)):
        return f"Received an instance of {'Array' if isinstance(v, list) else 'Object'}"
    kind = "boolean" if isinstance(v, bool) else "number"
    return f"Received type {kind} ({jsval.string(v)})"


# ── the run's output ──

def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def parse_listing(stdout: str) -> Any:
    """main.js: the LAST stdout line that starts with "{" and JSON.parses.
    Numbers come back as JS doubles (parse_int=float), NaN/Infinity are
    refused as JSON.parse refuses them. None when there is no such line."""
    for line in reversed((stdout or "").strip().split("\n")):
        line = line.strip()
        if line.startswith("{"):
            try:
                return json.loads(line, parse_int=lambda s: float(int(s)), parse_constant=_reject_constant)
            except ValueError:
                continue
    return None


def needs_check(host: Any) -> dict:
    """The check result for a site that showed a Cloudflare check instead of its chapters."""
    return {"error": "needs_check",
            "message": f"{jsval.string(host)} is showing a Cloudflare check that did not clear by "
                       "itself, so its chapters could not be read. A download can ask you to pass it."}


def listing_needs_check(reply: dict) -> Optional[dict]:
    """The check result when the run ended because the site could not be read: its
    last JSON line is {"error": "needs_check", "host"} or {"error": "unreadable",
    "host", "reason"}, and it exits 1 (aio-dl.py _exit_if_check_pending). A novel's
    list ends with {"error": "novel_…", "message"} (aio-dl.py _run_novel)."""
    if reply.get("cancelled"):
        return None
    parsed = parse_listing(reply.get("stdout") or "")
    if isinstance(parsed, dict) and parsed.get("error") == "needs_check":
        return needs_check(parsed.get("host"))
    if isinstance(parsed, dict) and parsed.get("error") == "unreadable":
        return {"error": "check_failed",
                "message": f"{jsval.string(parsed.get('host'))} could not be read: {jsval.string(parsed.get('reason'))}"}
    if isinstance(parsed, dict) and str(parsed.get("error") or "").startswith("novel_"):
        return {"error": parsed["error"], "message": jsval.string(parsed.get("message"))}
    return None


def run_error(reply: dict, timeout_ms: int = LIST_TIMEOUT_MS) -> Optional[str]:
    """The message main.js's runList rejected with, or None for a clean exit
    (the caller then parses stdout). "aborted" for a cancelled run."""
    if reply.get("cancelled"):
        return "aborted"
    if reply.get("spawnError"):
        return reply["spawnError"]
    if reply.get("timedOut"):
        return f"Timed out after {timeout_ms // 1000} seconds"
    code = reply.get("exitCode")
    if code != 0:
        tail = jsval.trim(reply.get("stderrTail") or "")
        return tail or f"Python exited with code {'null' if code is None else code}"
    return None


# ── the diff ──

def diff(prepared: dict, result: Any, volume_list: Optional[list], volumes_error: Optional[str], *,
         file_based: bool, reread: bool = True) -> dict:
    """main.js _checkSeriesUpdates after its runs: the listing (`result`, the
    chapter listing's JSON) and the volume labels against the library.

    reread: read the ledgers again now (see the header) instead of using the
    copies prepare() read; a ledger that no longer reads keeps the old copy."""
    meta = prepared["meta"]
    members = prepared["members"]
    if reread:
        fresh = read_members(members[0]["folderPath"], [m["folderPath"] for m in members[1:]])
        if isinstance(fresh, list):
            members = fresh
            meta = members[0]["meta"]
    if not prepared["wantChapters"]:
        result = {**(result if isinstance(result, dict) else {}), "chapters": []}

    site_chapter_list = [jsval.string(c) for c in _map_list(_get(result, "chapters"))]

    downloaded: dict = {}  # a JS Set
    if file_based:
        for m in members:
            disk_files = []
            try:
                for name, kind in _readdir(m["folderPath"]):
                    if kind == "file" and not name.startswith(".") and \
                            jsval.extname(name).lower()[1:] in _OUTPUT_EXTS:
                        disk_files.append({"name": name})
            except OSError:
                pass
            for c in get_chapters_on_device(disk_files, site_chapter_list):
                downloaded.setdefault(c, None)
            # --format none series have no archives: read images/Chapter_<n>/.
            if not disk_files:
                for c in get_image_chapters_on_device(m["folderPath"]):
                    downloaded.setdefault(c, None)
        check_mode = "files"
    else:
        for m in members:
            for c in _iter(_get(m["meta"], "chapters_downloaded")):
                downloaded.setdefault(jsval.string(c), None)
        check_mode = "json"

    # Fragments the download path merged away under multi-source consensus
    # (aio-dl.py _skipped_fragment_labels): never on disk, never "new". Labels
    # below 1 in the record are from before collapse stopped touching those
    # numbers: real chapters the folder lacks, so they are offered.
    skipped: dict = {}
    for m in members:
        for c in _iter(_get(m["meta"], "chapters_skipped_fragments")):
            if is_below_first_chapter(jsval.parse_float(c)):
                continue
            skipped.setdefault(jsval.string(c), None)
    # Crossed out: reported (struck through, with an undo) but never "new".
    ignored: dict = {}
    for m in members:
        for c in _iter(_get(m["meta"], "chapters_ignored")):
            ignored.setdefault(jsval.string(c), None)

    site_chapters = dict.fromkeys(site_chapter_list)
    relevant = [ch for ch in site_chapters if ch not in skipped]
    missing = [ch for ch in relevant if ch not in downloaded]
    new_chapters = sort_by_number([ch for ch in missing if ch not in ignored])
    ignored_chapters = sort_by_number([ch for ch in missing if ch in ignored])

    volume_fields: dict = {}
    if prepared["wantVolumes"]:
        have: dict = {}
        for m in members:
            title = jsval.or_(_get(m["meta"], "title"), _get(meta, "title"))
            for v in _volume_labels_on_disk(m["folderPath"], title):
                have.setdefault(v, None)
        ignored_vol: dict = {}
        for m in members:
            view = kind_view(m["meta"], "volume")
            for v in view["downloaded"]:
                have.setdefault(v, None)
            for v in view["ignored"]:
                ignored_vol.setdefault(v, None)
        site_volumes = [item_label(v) for v in _map_list(volume_list)]
        missing_vol = [v for v in site_volumes if v not in have]
        volume_fields = {
            "newVolumes": sort_by_number([v for v in missing_vol if v not in ignored_vol]),
            "ignoredVolumes": sort_by_number([v for v in missing_vol if v in ignored_vol]),
            "volumesTotal": len(site_volumes),
            "volumesDownloaded": len(have),
        }
        if volumes_error:
            volume_fields["volumesError"] = volumes_error

    updated = {k: _get(result, k) for k in ("status", "authors", "cover", "genres")}
    out = {
        "ok": True,
        "trackedKinds": list(prepared["kinds"]),
        "newChapters": new_chapters,
        "ignoredChapters": ignored_chapters,
        **volume_fields,
        "total": len(relevant),
        "downloaded": len(downloaded),
        "checkMode": check_mode,
        "status": jsval.or_(_get(result, "status"), _get(meta, "status")),
        "title": jsval.or_(_get(result, "title"), _get(meta, "title")),
        "updatedMeta": jsval.without_undefined(updated),
    }
    return jsval.without_undefined(out)


# ── novels ──

def _offered(u: dict) -> bool:
    """A download would fetch it (novels/plan.py todo)."""
    return u.get("is") in ("new", "recheck") and not u.get("ignored")


def _counted(u: dict) -> Optional[str]:
    """The number of a row's novel block that this chapter is part of."""
    if u.get("is") not in ("new", "recheck"):
        return u.get("is") if u.get("is") in ("locked", "waiting") else None
    return "ignored" if u.get("ignored") else u["is"]


# Parts of the counts above, by the engine's `why`: chapters that were locked on the site
# at the last download, and volumes the site has added text to.
_PART = {"unlocked": "opened", "grown": "grown"}


def _named(units: list) -> list:
    """The chapters a row names: what would be fetched, then what is crossed out."""
    offered = [u for u in units if _offered(u)][:NOVEL_ITEMS]
    return offered + [u for u in units if _counted(u) == "ignored"][:NOVEL_ITEMS]


def diff_novel(prepared: dict, listing: Any) -> tuple:
    """(check result, the chapters that are in no book: for patch_novel_ignored).

    An engine that did not take this folder for this novel's looked at nothing of
    it, so "everything is new" would be false: an error."""
    meta = prepared["meta"]
    folder = prepared["members"][0]["folderPath"]
    if _get(listing, "kind") != "novel" or not isinstance(_get(listing, "units"), list):
        return {"error": "check_failed", "message": "The link of this novel does not lead to a novel any more."}, []
    found = _get(listing, "folder")
    if not isinstance(found, str) or os.path.normcase(os.path.realpath(found)) != os.path.normcase(os.path.realpath(folder)):
        return {"error": "novel_other_folder",
                "message": "This folder is not the one its downloads go to. Is there a second folder of this novel?"}, []
    # Read again after the listing, as diff() does: a chapter crossed out meanwhile counts.
    from novels.store import Store  # noqa: PLC0415 - only novels need the package
    crossed = Store(folder, None).ignored()
    units = [u if crossed is None else {**u, "ignored": u.get("uid") in crossed} for u in listing["units"]]
    units = [u for u in units if _counted(u)]
    counts = {k: sum(1 for u in units if _counted(u) == k) for k in ("new", "recheck", "locked", "waiting", "ignored")}
    edition = next((e for e in listing.get("editions") or [] if e.get("id") == listing.get("edition")), {})
    novel = {
        **counts,
        **{part: sum(1 for u in units if _offered(u) and u.get("why") == why) for why, part in _PART.items()},
        "held": int(listing.get("held") or 0), "unproven": int(listing.get("unproven") or 0),
        "unfinished": bool(listing.get("unfinished")), "busy": bool(listing.get("busy")),
        "form": listing.get("form"), "edition": {k: edition.get(k) for k in ("id", "name", "ai")},
        "items": _named(units),
    }
    updated = {k: _get(listing, k) for k in ("status", "authors", "cover", "genres")}
    return jsval.without_undefined({
        "ok": True, "trackedKinds": ["novel"], "newChapters": [], "ignoredChapters": [], "novel": novel,
        "total": int(listing.get("units_total") or 0), "downloaded": novel["held"], "checkMode": "novel",
        "status": jsval.or_(_get(listing, "status"), _get(meta, "status")),
        "title": jsval.or_(_get(listing, "title"), _get(meta, "title")),
        "updatedMeta": jsval.without_undefined(updated),
    }), units


def _novel_state(n: dict) -> str:
    """Something to do here: fetch chapters, or put waiting ones into the book. Not
    while a download of this novel runs, which is doing it."""
    return "found" if not n["busy"] and (n["new"] or n["recheck"] or n["waiting"] or n["unfinished"]) else "uptodate"


def patch_novel_ignored(row: dict, units: Optional[list], uids: Any, on: bool) -> Optional[dict]:
    """patch_row_ignored for a novel. `units`: diff_novel's second value, changed here;
    None after a restart of the core, and then only the chapters the row names move."""
    novel = row.get("novel") if isinstance(row, dict) else None
    if not isinstance(novel, dict) or row.get("state") not in ("found", "uptodate"):
        return None
    if units is None:
        units = [dict(u) for u in novel["items"]]
    novel, wanted = dict(novel), set(uids)
    for u in units:
        if u["uid"] in wanted and bool(u.get("ignored")) != on and u.get("is") in ("new", "recheck"):
            novel[_counted(u)] -= 1
            u["ignored"] = on
            novel[_counted(u)] += 1
            part = _PART.get(u.get("why"))
            if part:
                novel[part] = (novel.get(part) or 0) + (-1 if on else 1)
    novel["items"] = _named(units)
    return {**row, "novel": novel, "state": _novel_state(novel)}


# ── panel rows (update-check-record.js resultRow) ──

def result_row(base: dict, r: Any) -> dict:
    """The panel row for one check result. Ignored chapters ride both non-error
    states: a series whose only missing chapters are crossed out IS up to date,
    but its row still carries them, struck through, with the undo."""
    result = r if isinstance(r, dict) else {}
    if result.get("error") == "aborted":
        return {**base, "state": "error", "error": "aborted", "errorMessage": "cancelled"}
    if jsval.truthy(result.get("error")):
        return {**base, "state": "error", "error": result["error"],
                "errorMessage": jsval.or_(result.get("message"), result["error"])}
    new_ch = result.get("newChapters") or []
    ign_ch = result.get("ignoredChapters") or []
    ignored = {"ignoredChapters": ign_ch} if ign_ch else {}
    new_vol = result.get("newVolumes") or []
    has_new_volumes = len(new_vol) > 0
    volumes: dict = {}
    kinds = result.get("trackedKinds")
    if isinstance(kinds, list) and "volume" in kinds:
        volumes = {"trackedKinds": kinds}
        if has_new_volumes:
            volumes["newVolumes"] = new_vol
        if result.get("ignoredVolumes"):
            volumes["ignoredVolumes"] = result["ignoredVolumes"]
        volumes["volumesTotal"] = jsval.nullish_or(result.get("volumesTotal"), 0)
        if jsval.truthy(result.get("volumesError")):
            volumes["volumesError"] = result["volumesError"]
    total = {"total": result["total"]} if "total" in result else {}
    if isinstance(result.get("novel"), dict):
        return {**base, "state": _novel_state(result["novel"]), "trackedKinds": kinds, "novel": result["novel"], **total}
    if new_ch or has_new_volumes:
        return {**base, "state": "found", **({"newChapters": new_ch} if new_ch else {}),
                **ignored, **volumes, **total}
    return {**base, "state": "uptodate", **ignored, **volumes, **total}


def patch_row_ignored(row: dict, labels: list, ignored: bool, kind: str) -> Optional[dict]:
    """A cross-out (or restore) applied to a found/uptodate row: the labels
    move between the kind's new and ignored lists, then the state is derived
    again. None for any other row (a queued/running/error row has no lists,
    and deriving a state from nothing would launder an error into "uptodate").
    Idempotent: moving a label already on the target side changes nothing.
    Was useUpdateCheck.js setRowIgnored before S4."""
    if not isinstance(row, dict) or row.get("state") not in ("found", "uptodate"):
        return None
    new_key, ign_key = ("newVolumes", "ignoredVolumes") if kind == "volume" else ("newChapters", "ignoredChapters")
    moved = set(labels)
    was_new = row.get(new_key) or []
    was_ign = row.get(ign_key) or []
    if ignored:
        nxt_new = [c for c in was_new if c not in moved]
        nxt_ign = sort_by_number([*was_ign, *[c for c in was_new if c in moved]])
    else:
        nxt_new = sort_by_number([*was_new, *[c for c in was_ign if c in moved]])
        nxt_ign = [c for c in was_ign if c not in moved]
    patched = {k: v for k, v in row.items() if k not in (new_key, ign_key)}
    if nxt_new:
        patched[new_key] = nxt_new
    if nxt_ign:
        patched[ign_key] = nxt_ign
    any_new = len(patched.get("newChapters") or []) + len(patched.get("newVolumes") or []) > 0
    patched["state"] = "found" if any_new else "uptodate"
    return patched


def resolve_row(row: dict) -> Optional[dict]:
    """Queue / dismiss: a found row drops to uptodate without its new lists
    (the panel's "Updates found" shrinks, the row stays). None otherwise.
    Was useUpdateCheck.js resolveRows (renderer-only before S4)."""
    if not isinstance(row, dict) or row.get("state") != "found":
        return None
    novel = row.get("novel")
    if isinstance(novel, dict):
        # What is doubtful, locked or crossed out stays true of it.
        return {**row, "state": "uptodate", "novel": {
            **novel, "new": 0, "opened": 0, "recheck": 0, "grown": 0, "waiting": 0, "unfinished": False,
            "partial": True,  # a chapter restored here later is not "everything new" (lib/novel.js rowPlan)
            "items": [u for u in novel["items"] if not _offered(u)]}}
    return {**{k: v for k, v in row.items() if k not in ("newChapters", "newVolumes")}, "state": "uptodate"}


# ── one job per series (library.js groupEntriesBySeries) ──

def _primary_rank(entry: dict) -> list:
    """Richest first; twin of aio-dl.py _series_folder_sort_key (the UI and the
    engine must agree on the folder a queued delta lands in). A ledger whose
    chapters_downloaded has no length (a number) ranks UNDEFINED there, as in
    JS, where it then compares "equal" to anything (undefined - n is NaN).
    A novel counts its chapters in its own block; its number of files says nothing."""
    units = _get(_get(entry.get("seriesMeta"), "novel"), "units")
    n_downloaded = units if isinstance(units, int) else \
        jsval.length(jsval.or_(_get(entry.get("seriesMeta"), "chapters_downloaded"), []))
    n_files = jsval.length(entry.get("files"))
    n_files = ((0 if jsval.falsy(n_files) or n_files is jsval.UNDEFINED else n_files)
               + jsval.or_(entry.get("chapterCount"), 0))
    has = jsval.truthy(n_files) or (n_downloaded is not jsval.UNDEFINED and jsval.truthy(n_downloaded))
    return [1 if has else 0, n_downloaded, n_files]


def _rank_step(x: Any, y: Any) -> Any:
    """One tier of _comparePrimary: None when equal (next tier), else `y - x`
    (NaN when either side is UNDEFINED, which V8 then reads as "equal")."""
    if x is jsval.UNDEFINED or y is jsval.UNDEFINED:
        return None if x is y else float("nan")
    return None if x == y else y - x


def group_entries_by_series(entries: list, collate: Callable[[list], list]) -> list:
    """[{key, primary, members}] in first-appearance order. A folder without an
    identity is its own group. The primary of a multi-folder group is the
    richest (titles break ties in natural order: the host's collator)."""
    order: list = []
    buckets: dict = {}
    for index, entry in enumerate(entries or []):
        key = jsval.or_(entry.get("seriesKey"), None) or series_identity_key(entry.get("seriesMeta"))
        bucket = key if key else f"solo:{index}"
        if bucket not in buckets:
            buckets[bucket] = []
            order.append(bucket)
        buckets[bucket].append(entry)

    multi = [buckets[b] for b in order if len(buckets[b]) > 1]
    title_rank: dict = {}
    if multi:
        titles = list(dict.fromkeys(jsval.string(jsval.or_(e.get("title"), "")) for g in multi for e in g))
        ranks = collate([{"options": NATURAL, "strings": titles}])[0]
        title_rank = dict(zip(titles, ranks))

    def compare_primary(a: dict, b: dict) -> float:
        for x, y in zip(_primary_rank(a), _primary_rank(b)):
            step = _rank_step(x, y)
            if step is not None:
                return step
        ta = title_rank[jsval.string(jsval.or_(a.get("title"), ""))]
        tb = title_rank[jsval.string(jsval.or_(b.get("title"), ""))]
        return -1 if ta < tb else 1 if ta > tb else 0

    out = []
    for bucket in order:
        members = buckets[bucket]
        primary = members[0] if len(members) == 1 else jsval.sort(members, compare_primary)[0]
        out.append({"key": bucket, "primary": primary, "members": members})
    return out
