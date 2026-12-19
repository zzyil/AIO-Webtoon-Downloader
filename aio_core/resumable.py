"""Resumable tmp folders and the files a run leaves beside them.

Ports of the desktop code that P2 moved into the core (plan §14):
- `scan` = the old downloader.js scanResumable, + `backfill` = main.js's old
  scan-resumable handler filling url/title from download history;
- `restore_items` = the old useDownloader.js _restoreQueueItems (the queue snapshot's
  `running` entries come back as resume jobs at the head);
- `delete_tmp` = main.js's delete-temp, now contained to the working folder's
  own tmp_/tmpvol_ folders and refused while a live run uses the folder;
- `write_ui_meta` / `write_prefetched` / `remove_quietly`: the run-side files
  the old downloader.js wrote (ui_meta.json on the first hid; the search tab's
  prefetched alternatives under ~/.aio-dl/cache).
Readers: aio_core/downloads.py, aio_core/queue.py. The folder naming rules live in item_kinds.py
(repo root, shared with the engine; no JS copy since P3).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from typing import Any, Callable, Iterable, Optional

from item_kinds import NOVEL, parse_tmp_dir_name
from novels.sources.registry import is_novel_link

QUEUE_PERSIST_LIMIT = 200  # was useDownloader.js QUEUE_PERSIST_LIMIT before P2


def _read_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def cached_chapters(tmp_path: str) -> int:
    """How many chapters a resume of this folder reuses (the engine's done markers,
    or a novel's chapter files: novels/pending.py UNITS, EXT)."""
    units = os.path.join(tmp_path, "units")
    if os.path.isdir(units):
        return sum(1 for e in os.scandir(units) if e.name.endswith(".unit"))
    return sum(1 for sub in os.scandir(tmp_path)
               if sub.is_dir() and sub.name.startswith("ch_")
               and any(os.path.exists(os.path.join(sub.path, m)) for m in (".processed_complete", ".download_complete")))


def scan(working_dir: str) -> list[dict]:
    """Every tmp_<hid>/tmpvol_<hid>/tmpnovel_<hid> folder with a run_params.json, in
    directory order, with the fields the resume bar shows."""
    results: list[dict] = []
    try:
        entries = list(os.scandir(working_dir))
    except OSError:
        return results
    for entry in entries:
        parsed = parse_tmp_dir_name(entry.name) if entry.is_dir() else None
        if not parsed:
            continue
        hid, kind = parsed
        tmp_path = os.path.join(working_dir, entry.name)
        params_path = os.path.join(tmp_path, "run_params.json")
        if not os.path.exists(params_path):
            continue
        try:
            params = _read_json(params_path)
            # run_meta.json (engine) wins over ui_meta.json (app); either may be absent.
            meta: Any = {}
            try:
                for name in ("run_meta.json", "ui_meta.json"):
                    p = os.path.join(tmp_path, name)
                    if os.path.exists(p):
                        meta = _read_json(p)
                        break
            except (OSError, ValueError):
                meta = {}
            if not isinstance(meta, dict):
                meta = {}
            cached = cached_chapters(tmp_path)
            p_format = params.get("format") if isinstance(params, dict) else None
            saved = params.get("params") if isinstance(params, dict) else None
            results.append({
                "hid": hid,
                "tmpDir": tmp_path,
                "params": params,
                "cachedChapters": cached,
                "folderName": entry.name,
                "kind": kind,
                "url": meta.get("url") or None,
                "title": meta.get("title") or None,
                "format": meta.get("format") or p_format or None,
                # The resume bar starts from it; None in folders of older versions.
                "epubLayout": (saved.get("epub_layout") if isinstance(saved, dict) else None) or None,
            })
        except (OSError, ValueError, AttributeError):
            continue  # unreadable params: not offered, as before
    return results


def is_novel_item(item: Any) -> bool:
    recipe = item.get("recipe") if isinstance(item, dict) else None
    return isinstance(recipe, dict) and recipe.get("kind") == "novel"


def is_local_novel(item: Any) -> bool:
    """Finish or regroup: it works on the books and fetches nothing (novels/job.py local)."""
    inp = item["recipe"].get("input") if is_novel_item(item) else None
    job = inp.get("job") if isinstance(inp, dict) else None
    return isinstance(job, dict) and job.get("local") is True


def _maybe_novel(item: dict) -> bool:
    """A novel's order, or a link pasted in the New tab that may lead to one."""
    return is_novel_item(item) or (item.get("type") != "resume" and is_novel_link(item.get("url")))


def backfill(items: list[dict], history: list[dict]) -> list[dict]:
    """Fill a folder's missing url/title from the newest history entry with the
    same hid (a run that died before ui_meta.json was written)."""
    out = []
    for item in items:
        h = next((e for e in history if e.get("hid") == item["hid"]), None) or {}
        out.append({**item, "url": item.get("url") or h.get("url") or None,
                    "title": item.get("title") or h.get("title") or None})
    return out


def restore_items(snap: Any, live: list[dict], mint: Callable[[], str],
                  now_ms: Callable[[], int] = lambda: int(time.time() * 1000)) -> list[dict]:
    """_restoreQueueItems: snapshot `running` entries whose tmp folder is still
    live become resume jobs at the head (matched by kind and by hid, else url;
    one per folder), a batch (list url) is put back whole; queued items follow verbatim (first QUEUE_PERSIST_LIMIT),
    all marked `restored`."""
    snap = snap if isinstance(snap, dict) else {}
    saved_queue = snap.get("queue") if isinstance(snap.get("queue"), list) else []
    saved_running = snap.get("running") if isinstance(snap.get("running"), list) else []
    revived: list[dict] = []
    for r in saved_running:
        if not isinstance(r, dict):
            continue
        item = r.get("item") if isinstance(r.get("item"), dict) else {}
        if isinstance(item.get("url"), list):
            # A batch re-runs whole, as after a pause (queue.py _requeue_paused):
            # titles it had not reached yet have no folder to find them by.
            revived.append({**item, "id": mint(), "queuedAt": now_ms(), "restored": True})
            continue
        if is_novel_item(item) and (not r.get("hid") or is_local_novel(item)):
            # The folder its link leads to holds an older run's selection, or a download
            # that this finish or regroup is not.
            revived.append({**item, "id": mint(), "queuedAt": now_ms(), "restored": True})
            continue
        kind = r.get("kind") or "chapter"
        match = next((x for x in live if (x.get("kind") or "chapter") in (kind, NOVEL) and (
            (r.get("hid") and x.get("hid") == r.get("hid")) or (r.get("url") and x.get("url") == r.get("url")))), None)
        if item.get("url") and _maybe_novel(item) and str(r.get("hid") or "novel~").startswith("novel~") and (
                not match or (match.get("kind") == NOVEL and match.get("hid") != r.get("hid"))):
            # Stopped before it had a folder; one that only the link leads to is an older run's.
            revived.append({**item, "id": mint(), "queuedAt": now_ms(), "restored": True})
            continue
        if not match or any(v.get("tmpDir") == match["tmpDir"] for v in revived):
            continue
        args = r.get("args") if isinstance(r.get("args"), dict) else {}
        item = {
            "id": mint(),
            "type": "resume",
            "url": r.get("url") or match.get("url"),
            "tmpDir": match["tmpDir"],
            "format": args.get("format") or match.get("format") or None,
            "epubLayout": args.get("epubLayout") or match.get("epubLayout"),
            "title": r.get("title") or match.get("title") or "",
            "cachedChapters": match.get("cachedChapters"),
            "displayUrl": r.get("displayUrl") or r.get("title") or match.get("title") or r.get("url") or match.get("url"),
            "queuedAt": now_ms(),
            "restored": True,
        }
        # JS `undefined` fields vanished on the next JSON write; drop them here.
        revived.append({k: v for k, v in item.items() if v is not None or k in ("url",)})
    queued = [
        {**item, "restored": True}
        for item in saved_queue
        if isinstance(item, dict) and item.get("id")
        and (item.get("tmpDir") if item.get("type") == "resume" else item.get("url"))
    ][:QUEUE_PERSIST_LIMIT]
    return revived + queued


def max_q_id(items: Iterable[Any]) -> int:
    """Highest N among `q<N>` ids, so fresh ids never collide with restored ones."""
    best = 0
    for item in items:
        sid = str(item.get("id") if isinstance(item, dict) else "")
        if sid.startswith("q") and sid[1:].isdigit():
            best = max(best, int(sid[1:]))
    return best


def delete_tmp(working_dir: str, tmp_dir: Any, busy: set[str]) -> dict:
    """Remove one resumable folder. Refused (ok False) unless it is a tmp_/
    tmpvol_/tmpnovel_ folder directly inside the working folder and no live run uses it:
    the old handler deleted any path the renderer sent (ledger "unscoped
    rm -rf")."""
    if not isinstance(tmp_dir, str) or not tmp_dir:
        return {"ok": False, "error": "no folder given"}
    try:
        target = os.path.realpath(tmp_dir)
        root = os.path.realpath(working_dir)
        if os.path.dirname(target) != root or not parse_tmp_dir_name(os.path.basename(target)):
            return {"ok": False, "error": "not a download temp folder in the working folder"}
        if any(os.path.realpath(b) == target for b in busy):
            return {"ok": False, "error": "a running download is using this folder"}
        hid, kind = parse_tmp_dir_name(os.path.basename(target))
        if kind == NOVEL:
            # A run started from a command line is in nobody's `busy`, and this
            # folder can hold chapters no book has yet.
            from novels.locks import Locked, run_lock

            try:
                with run_lock(hid.split("~")[1] if hid.count("~") > 1 else "", hid):
                    if os.path.exists(target):
                        shutil.rmtree(target)
            except Locked:
                return {"ok": False, "error": "a running download is using this folder"}
        elif os.path.exists(target):
            shutil.rmtree(target)
        return {"ok": True}
    except OSError as e:
        return {"ok": False, "error": str(e)}


def write_ui_meta(tmp_dir: str, url: Any, title: str, fmt: str, started_at: int) -> None:
    """ui_meta.json, so a resume knows the URL even after history is cleared.
    Only when the engine already created the folder; failures are ignored."""
    try:
        if os.path.isdir(tmp_dir):
            with open(os.path.join(tmp_dir, "ui_meta.json"), "w", encoding="utf-8") as f:
                json.dump({"url": url, "title": title, "format": fmt, "startedAt": started_at}, f, indent=2)
    except OSError:
        pass


def cache_dir() -> str:
    """~/.aio-dl/cache: the engine's own cache root (img_quality.json etc.)."""
    return os.path.join(os.path.expanduser("~"), ".aio-dl", "cache")


def write_novel_job(download_id: str, text: str) -> str:
    """A novel's order too long for a command line (novels/job.py): the @file's path."""
    d = cache_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"novel_job_{download_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
    return path


def drop_old_run_files(now: Optional[float] = None) -> None:
    """Order and prefetch files whose run ended without the core (it crashed, the PC was
    switched off). By age, not by name: a run reads its file when it starts, and another
    copy of the app may use the same folder."""
    try:
        for e in os.scandir(cache_dir()):
            if e.name.startswith(("ms_prefetched_", "novel_job_")) \
                    and (now or time.time()) - e.stat().st_mtime > 7 * 86400:
                remove_quietly(e.path)
    except OSError:
        pass


def write_prefetched(download_id: str, payload: Any) -> str:
    """The search tab's alternatives for --multi-source-prefetched. Raises
    OSError/TypeError; the caller falls back to the engine's own search."""
    d = cache_dir()
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"ms_prefetched_{download_id}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    return path


def remove_quietly(path: Optional[str]) -> None:
    if path:
        try:
            os.unlink(path)
        except OSError:
            pass
