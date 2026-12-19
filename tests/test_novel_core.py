"""Novels in the app's core: the update check, cross-outs, the queue and the recipe.

The check runs the core's own command line through the real main() with the fake site
of test_novel_run.py, so what the engine prints and what the core reads cannot part.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import threading
from contextlib import redirect_stdout

import pytest

from aio_core import recipe as R
from aio_core import resumable
from aio_core import search as core_search
from aio_core.library import scan as library_scan
from aio_core.library import update_check as U
from aio_core.library.writes import LibraryWrites
from aio_core.ops import EngineOps
from aio_core.progress import Reducer
from novels import job, locks
from novels.search import search
from novels.sources import Net, SourceError
from novels.sources.atsu import AtsuNovels
from novels.store import INDEX
from tests.test_aio_core_downloads import S1, call as core_call, make, until
from tests.test_aio_core_library_writes import Model
from tests.test_aio_core_queue import Harness, rec
from tests.test_aio_core_update_check import Events, HeldEngine, call, kinds, make_updates
from tests.test_novel_run import HID, URL, chapters, env  # noqa: F401 - fixture
from tests.test_volume_pipeline import aio  # noqa: F401 - fixture

NOVEL = "https://atsu.moe/manga/xyz"


def listing(env, prepared):
    """What the engine answers to the core's argv, without the link and folders."""
    ((_role, argv),) = prepared["runs"]
    assert argv[-1] == URL
    out = io.StringIO()
    with redirect_stdout(out):
        env.run(*argv[:-1])
    return U.parse_listing(out.getvalue())


def check(env):
    prepared = U.prepare(str(env.folder))
    return U.diff_novel(prepared, listing(env, prepared))


def row(result):
    return U.result_row({"folderPath": "F", "title": "T"}, result)


# -- the update check ---------------------------------------------------------------

def test_a_check_names_what_is_new_and_a_download_settles_it(env):
    env.run("--chapters", "1-3")
    r, units = check(env)
    r = row(r)
    assert r["state"] == "found" and r["novel"]["new"] == 2 and r["novel"]["held"] == 3 and r["total"] == 5
    assert [u["label"] for u in r["novel"]["items"]] == chapters(4, 5) == [u["label"] for u in units]
    assert r["novel"]["edition"] == {"id": "g1", "name": "Group g1", "ai": False} and "newChapters" not in r
    env.run()
    r, units = check(env)
    assert row(r)["state"] == "uptodate" and units == []


def test_a_check_gives_the_site_three_minutes_and_says_so(env):
    env.run()
    ms = U.prepare(str(env.folder))["timeoutMs"]
    assert ms == 180_000 and "180 seconds" in U.run_error({"timedOut": True}, ms)
    assert "60 seconds" in U.run_error({"timedOut": True})


def test_another_folder_is_an_error_and_not_a_novel_full_of_new_chapters(env):
    env.run()
    other = env.root / "Second"
    env.folder.rename(other)
    prepared = U.prepare(str(other))
    data = listing(env, prepared)
    assert U.diff_novel(prepared, {**data, "folder": None})[0]["error"] == "novel_other_folder"
    assert U.diff_novel(prepared, {**data, "kind": "comic"})[0]["error"] == "check_failed"
    assert row(U.diff_novel(prepared, data)[0])["state"] == "uptodate"  # it is this one, whatever its name


def test_the_engines_reason_is_the_rows_reason(env):
    env.run()
    prepared, out = U.prepare(str(env.folder)), io.StringIO()
    env.src.lists = {"g9": ["Chapter 1"]}
    with redirect_stdout(out), pytest.raises(SystemExit):
        env.run(*prepared["runs"][0][1][:-1])
    r = row(U.listing_needs_check({"stdout": out.getvalue(), "exitCode": 1}))
    assert r["error"] == "novel_edition_gone" and "no longer on the site" in r["errorMessage"]


def test_a_failed_chapter_stays_on_offer(env):
    env.src.fail = {"Chapter 2": SourceError("HTTP 500")}
    env.run()
    n = row(check(env)[0])["novel"]
    assert n["new"] == 1 and n["items"][0]["why"] == "failed"


# -- crossing out -------------------------------------------------------------------

@pytest.fixture
def writes(env):
    return LibraryWrites(lambda: str(env.root), Model(), lambda m, p: None)


def cross(writes, env, uids, on=True):
    return writes.set_ignored({"folderPath": str(env.folder), "kind": "novel", "chapters": uids, "ignored": on})


def test_a_crossed_out_chapter_leaves_the_row_the_check_and_the_download(env, writes):
    env.run("--chapters", "1-3")
    r, units = check(env)
    four, five = [u["uid"] for u in units]
    assert cross(writes, env, [four]) == {"ok": True, "kind": "novel", "ignoredItems": [four]}
    now = U.patch_novel_ignored(row(r), units, [four], True)
    assert row(check(env)[0]) == now and now["novel"]["new"] == 1 and now["novel"]["ignored"] == 1
    assert U.patch_novel_ignored(now, units, [four], True) == now  # twice is once
    both = U.patch_novel_ignored(now, None, [five], True)  # the core was restarted in between
    assert both["state"] == "uptodate" and both["novel"]["new"] == 0
    env.run()
    assert env.labels() == chapters(1, 2, 3, 5)
    cross(writes, env, [four], False)
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5)


def test_crossing_out_says_why_it_cannot(env, writes):
    env.run()
    out = []
    with locks.book_lock(str(env.folder)):
        t = threading.Thread(target=lambda: out.append(cross(writes, env, ["x"])))
        t.start()
        t.join()
    assert "being written right now" in out[0]["error"]
    (env.folder / INDEX).unlink()
    assert "Download the novel once more" in cross(writes, env, ["x"])["error"]


def test_a_long_row_names_fifty_and_counts_all():
    units = [{"uid": f"u{n}", "sid": str(n), "label": str(n), "is": "new"} for n in range(120)]
    data = {"kind": "novel", "folder": os.getcwd(), "units": units, "units_total": 120, "editions": []}
    prepared = {"meta": {}, "members": [{"folderPath": os.getcwd()}]}
    r, rest = U.diff_novel(prepared, data)
    r = row(r)
    assert r["novel"]["new"] == 120 and len(r["novel"]["items"]) == 50
    r = U.patch_novel_ignored(r, rest, ["u0", "u119"], True)  # the last one is not in the row
    assert r["novel"]["new"] == 118 and [u["uid"] for u in r["novel"]["items"]][-2:] == ["u0", "u119"]
    done = U.resolve_row(r)
    assert done["state"] == "uptodate" and done["novel"]["new"] == 0 and done["novel"]["ignored"] == 2


def test_the_sweep_shows_a_novel_and_follows_a_cross_out(env, writes, tmp_path):
    env.run("--chapters", "1-3")
    entry = {"folderPath": str(env.folder), "title": "T", "seriesMeta": env.meta(), "seriesKey": "k", "files": [], "chapterCount": 0}
    out = json.dumps(listing(env, U.prepare(str(env.folder))))
    upd, eng, ev = make_updates(str(tmp_path / "d"), [entry], engine=HeldEngine())
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: len(eng.running) == 1)
    op = eng.running.popitem()[1]
    assert op.timeout_ms == 180_000 and op.novel
    cross(writes, env, [json.loads(out)["units"][3]["uid"]])  # while the check runs
    op.on_done({"exitCode": 0, "signal": None, "timedOut": False, "cancelled": False, "spawnError": None,
                "stdout": out, "stderrTail": ""})
    ev.wait(lambda e: "done" in kinds(e))
    r = next(p["row"] for p in ev.progress() if p["kind"] == "completed")
    assert r["novel"]["new"] == 1 and r["novel"]["ignored"] == 1
    uid = r["novel"]["items"][0]["uid"]
    upd.ignored_changed({"folderPath": str(env.folder), "kind": "novel", "ignored": True}, {"ok": True, "ignoredItems": [uid]})
    ev.wait(lambda e: e.progress()[-1]["kind"] == "updated")
    assert ev.progress()[-1]["row"]["state"] == "uptodate"
    upd.stop()


def test_a_finished_novel_with_something_open_is_still_checked(tmp_path):
    def entry(name, **novel):
        meta = {"url": f"https://x/{name}", "status": "Completed", "novel": {"units": 1, **novel}}
        return {"folderPath": str(tmp_path / name), "title": name, "seriesMeta": meta, "seriesKey": name, "files": [], "chapterCount": 0}
    upd, _eng, ev = make_updates(str(tmp_path), [entry("A", locked=2), entry("B", locked=0), entry("C", unproven=1)],
                                 settings={"checkAllIncludeCompleted": False})
    call(upd, "core.updates.startSweep", {"opts": {}})
    ev.wait(lambda e: "done" in kinds(e))  # no folder: error rows at once
    assert {r["title"] for r in call(upd, "core.updates.state")["rows"]} == {"A", "C"}
    upd.stop()


# -- deleting -----------------------------------------------------------------------

def test_a_novel_that_is_being_downloaded_is_not_deleted(env, writes):
    env.run()
    out = []
    with locks.run_lock("volfake", HID):
        t = threading.Thread(target=lambda: out.append(writes.delete({"folderPath": str(env.folder)})))
        t.start()
        t.join()
    assert "stop it first" in out[0]["error"] and env.labels() == chapters(1, 2, 3, 4, 5)
    assert writes.delete({"folderPath": str(env.folder)}) == {"ok": True} and not env.folder.exists()


# -- recipe, command line, queue ----------------------------------------------------

def test_a_novel_without_a_book_is_not_deleted_under_its_first_download(env, writes):
    seen = []

    def hook(row):
        if not seen:
            t = threading.Thread(target=lambda: seen.append(writes.delete({"folderPath": str(env.folder)})))
            t.start()
            t.join()
    env.src.hook = hook
    env.run()
    assert seen[0]["ok"] is False and "being downloaded" in seen[0]["error"] and env.labels() == chapters(1, 2, 3, 4, 5)


def recipe(**job_fields):
    return {"kind": "novel", "input": {"job": job_fields, "site": "atsumaru"}}


COMIC = {**S1["defaults"], "komikku": True, "keepChapters": True, "noFinalFile": True, "group": "X", "format": "cbz", "httpTimeout": 40}


def test_a_novels_command_line_knows_no_comic_setting():
    s = {"defaults": COMIC, "novelFiles": {"group": "split", "split": ["ch", 50]}, "collapseSplits": True}
    args = R.final_args(recipe(edition="g1"), s)
    assert set(args) == {"format", "verbose", "site", "httpTimeout", "novelJob"} and args["format"] == "epub"
    assert args["novelJob"]["default_layout"] == {"group": "split", "split": ["ch", 50], "keep": False}
    for broken in ("x", {"group": "?"}, {"group": "split"}, {"group": "split", "split": 5}):
        assert R.novel_files({"novelFiles": broken})["group"] == "book"
    with pytest.raises(R.RecipeError):
        R.final_args(recipe(nonsense=1), s)


def start(svc, host, url, rec_):
    n = len(host.starts)
    core_call(svc, "core.queue.enqueue", {"url": url, "recipe": rec_})
    return until(lambda: host.starts[n:])[0]


def order_of(argv):
    text = argv[argv.index("--novel-job") + 1]
    return job.parse(job.read(text)), text


def test_a_long_order_travels_in_a_file_that_goes_with_the_run(tmp_path, monkeypatch):
    monkeypatch.setattr(resumable, "cache_dir", lambda: str(tmp_path / "cache"))
    svc, host, *_ = make(tmp_path, settings={"defaults": COMIC})
    core_call(svc, "core.runs.adopt", {"hostSession": "h", "paths": {"workingDirDefault": str(tmp_path)}})
    units = [{"uid": f"u{n}", "sid": f"s{n}", "label": f"Chapter {n}"} for n in range(500)]
    s = start(svc, host, NOVEL, recipe(units=units))
    o, text = order_of(s["argv"])
    assert text.startswith("@") and o.units == units and s["kind"] == "novel" and s["argv"][-1] == NOVEL
    assert len(json.dumps(core_call(svc, "core.downloads.view"))) < 2000  # no list of 500 in every change
    core_call(svc, "core.runs.exited", {"runId": s["runId"], "exitCode": 0})
    until(lambda: not os.path.exists(text[1:]))
    core_call(svc, "core.shutdown")


def test_an_order_that_cannot_be_written_fails_its_card_and_not_the_queue(tmp_path, monkeypatch):
    def full(*a):
        raise OSError("disk full")
    monkeypatch.setattr(resumable, "write_novel_job", full)
    svc, host, *_ = make(tmp_path, settings={})
    core_call(svc, "core.runs.adopt", {"hostSession": "h", "paths": {"workingDirDefault": str(tmp_path)}})
    core_call(svc, "core.queue.enqueue", {"url": NOVEL, "recipe": recipe(units=[{"uid": "u" * 30, "sid": str(n)} for n in range(200)])})
    core_call(svc, "core.queue.enqueue", {"url": "https://a/1", "recipe": {"kind": "newTab", "input": {"formEdits": {}, "urlCount": 1}}})
    s = until(lambda: host.starts)[0]
    assert s["argv"][-1] == "https://a/1" and "--novel-job" not in s["argv"]
    (bad,) = [r for r in core_call(svc, "core.downloads.view")["runs"].values() if r["status"] != "running"]
    assert bad["status"] == "failed" and "disk full" in bad["result"]["failureReason"]
    # Retry: the same order again, once; its card goes.
    monkeypatch.undo()
    rid = next(k for k, r in core_call(svc, "core.downloads.view")["runs"].items() if r["status"] == "failed")
    assert core_call(svc, "core.queue.retry", {"id": rid}) == {"ok": True}
    assert core_call(svc, "core.queue.retry", {"id": rid}) == {"ok": False} == core_call(svc, "core.queue.retry", {"id": s["runId"]})
    assert rid not in core_call(svc, "core.downloads.view")["runs"]
    core_call(svc, "core.runs.exited", {"runId": s["runId"], "exitCode": 0})
    again = until(lambda: host.starts[1:])[0]
    assert len(order_of(again["argv"])[0].units) == 200
    core_call(svc, "core.shutdown")


def test_novel_links_leave_the_batch(tmp_path):
    svc, host, *_ = make(tmp_path, settings={})
    core_call(svc, "core.runs.adopt", {"hostSession": "h", "paths": {"workingDirDefault": str(tmp_path)}})
    res = core_call(svc, "core.queue.enqueue", {"url": ["https://a/1", NOVEL, "https://a/2"], "recipe": {
        "kind": "newTab", "input": {"formEdits": {"chapters": "10.5"}, "urlCount": 3}}})
    assert res["count"] == 3
    (first,) = until(lambda: host.starts)
    assert first["argv"][-2:] == ["https://a/1", "https://a/2"] and "--novel-job" not in first["argv"]
    core_call(svc, "core.runs.exited", {"runId": first["runId"], "exitCode": 0})
    second = until(lambda: host.starts[1:])[0]
    assert second["argv"][-1] == NOVEL and order_of(second["argv"])[0].units is None and "--jobs" not in second["argv"]
    assert not order_of(second["argv"])[0].places, "the typed numbers were meant for the comics"
    core_call(svc, "core.shutdown")


def test_pasted_comics_of_a_site_with_novels_stay_one_batch(tmp_path):
    svc, host, *_ = make(tmp_path, settings={})
    core_call(svc, "core.runs.adopt", {"hostSession": "h", "paths": {"workingDirDefault": str(tmp_path)}})
    comics = [f"https://asurascans.com/comics/{n}" for n in "ab"]
    res = core_call(svc, "core.queue.enqueue", {"url": [*comics, "https://asurascans.com/novels/c"], "recipe": {
        "kind": "newTab", "input": {"formEdits": {}, "urlCount": 3}}})
    assert res["count"] == 3
    (first,) = until(lambda: host.starts)
    assert first["argv"][-2:] == comics and "--novel-job" not in first["argv"]
    core_call(svc, "core.runs.exited", {"runId": first["runId"], "exitCode": 0})
    second = until(lambda: host.starts[1:])[0]
    assert second["argv"][-1] == "https://asurascans.com/novels/c" and "--novel-job" in second["argv"]
    core_call(svc, "core.shutdown")


def test_a_link_started_at_once_keeps_its_typed_places(env):
    env.run("--chapters", "2-3", "--novel-job", json.dumps({"v": 1, "default_layout": {"group": "chapter", "split": None}}))
    assert env.src.asked == chapters(2, 3) and len(env.books()) == 2
    env.run("--novel-job", json.dumps({"v": 1, "default_layout": {"group": "book", "split": None}}))
    assert len(env.books()) == 5  # the setting is for new series


@pytest.mark.parametrize("local,told,again", [(False, False, "download"), (False, True, "resume"), (True, True, "download")])
def test_pause_and_restart_bring_back_what_was_asked(local, told, again):
    """`told`: the engine had named the series. Before that, the folder the link leads to
    can be an older run's; a finish is never the download whose folder it works from."""
    rcp = recipe(local=True, hid="novel~atsumaru~x") if local else recipe(units=[{"uid": "a", "sid": "b"}])
    ev = [rec(1, {"kind": "series"}, hid="novel~atsumaru~x", title="N", itemKind="novel")] if told else []
    h = Harness()
    one = h.do(h.m.enqueue, NOVEL, rcp)["downloadId"]
    h.do(h.m.records, one, ev)
    snap = h.m.snapshot()
    h.do(h.m.set_paused, True)
    h.do(h.m.exited, one, 1)
    (item,) = h.m.items
    assert item["type"] == again and (again == "resume" or item["recipe"] == rcp)
    live = [{"hid": "novel~atsumaru~x", "kind": "novel", "tmpDir": "T", "url": NOVEL}]
    (item,) = resumable.restore_items(snap, live, lambda: "q1")
    assert item["type"] == again and (again == "resume" or item["recipe"] == rcp)


def test_a_restart_never_swaps_a_novel_for_an_older_selection_or_loses_it():
    pasted = {"kind": "newTab", "input": {"formEdits": {}, "urlCount": 1}}
    old = [{"hid": "novel~atsumaru~x", "kind": "novel", "tmpDir": "T", "url": NOVEL}]

    def back(rcp, hid, live, url=NOVEL):
        h = Harness()
        one = h.do(h.m.enqueue, url, rcp)["downloadId"]
        if hid:
            h.do(h.m.records, one, [rec(1, {"kind": "series"}, hid=hid, title="N")])
        return [i["type"] for i in resumable.restore_items(h.m.snapshot(), live, lambda: "q1")]
    assert back(pasted, None, old) == back(pasted, None, []) == ["download"]
    assert back(recipe(), "novel~atsumaru~x", []) == ["download"] and back(recipe(), "novel~atsumaru~x", old) == ["resume"]
    assert back(pasted, "comic", []) == back(pasted, None, [], "https://a/1") == []  # comics as before


def test_old_run_files_go_and_todays_stay(tmp_path, monkeypatch):
    monkeypatch.setattr(resumable, "cache_dir", lambda: str(tmp_path))
    for n in ("novel_job_a.json", "ms_prefetched_b.json", "img_quality.json"):
        (tmp_path / n).write_text("x")
    resumable.drop_old_run_files()
    assert len(os.listdir(tmp_path)) == 3
    resumable.drop_old_run_files(now=os.stat(tmp_path / "img_quality.json").st_mtime + 8 * 86400)
    assert os.listdir(tmp_path) == ["img_quality.json"]


# -- search -------------------------------------------------------------------------

def answer(*docs, status=200):
    class R:
        status_code = status

        @staticmethod
        def json():
            return {"hits": [{"document": {"medium": "Novel", "chapterCount": 9, "id": d["title"], **d}} for d in docs]}
    return R


def test_novel_hits_are_labelled_and_empty_ones_left_out():
    asked = []

    def request(url):
        asked.append(url)
        return answer({"title": "MTL - A", "authors": ["NovelFire", "Real One"]}, {"title": "B (Volume)", "chapterCount": 3},
                      {"title": "C", "chapterCount": 0}, {"title": "D", "medium": "Comic"},
                      {"title": "E", "otherNames": ["e e", "Echo", "\u6b4c"]}, "junk" and {"title": ""})
    hits, failed = search("x", [(AtsuNovels(), Net(request))], 5)
    assert failed == [] and "medium%3A%3DNovel" in asked[0]
    assert [(h["title"], h["ai"], h["form"]) for h in hits] == [
        ("B (Volume)", False, "light_novel"), ("A", True, "unknown"), ("E", False, "unknown")]
    assert hits[1]["authors"] == ["Real One"] and hits[2]["alt_titles"] == ["Echo", "\u6b4c"]
    assert hits[1]["url"] == "https://atsu.moe/manga/MTL - A"


def test_a_site_that_fails_or_hangs_costs_only_itself():
    class Slow(AtsuNovels):
        site = "slow"
    hang = threading.Event()
    hits, failed = search("x", [(AtsuNovels(), Net(lambda u: answer(status=500))), (Slow(), Net(lambda u: hang.wait(20)))], 0.2)
    hang.set()
    assert hits == [] and {f["site"] for f in failed} == {"atsumaru", "slow"}


def test_only_the_search_tab_can_ask_for_novels():
    args = core_search.build_search_args
    assert args("q", {"searchKind": "both"})[-2:] == ["--search-kind", "both"]
    for kind in ("comics", None, "x"):
        assert "--search-kind" not in args("q", {"searchKind": kind})
    assert "searchKind" not in core_search.sync_options({"searchOpts": {"searchKind": "novels"}})


def test_searching_for_novels_asks_no_comic_site(aio, monkeypatch, capsys):  # noqa: F811
    import aio_search_cli

    def no(*a, **k):
        raise AssertionError("comics were searched")
    monkeypatch.setattr(aio_search_cli, "search_all", no)
    monkeypatch.setattr(aio_search_cli, "_search_make_request_factory",
                        lambda **kw: lambda url, scraper: answer({"title": "A"}))
    monkeypatch.setattr(sys, "argv", ["aio-dl.py", "--search", "x", "--search-kind", "novels"])
    with contextlib.suppress(SystemExit):
        aio.main()
    data = json.loads(capsys.readouterr().out)
    assert data["candidates"] == [] and [n["title"] for n in data["novels"]] == ["A"]


# -- preview, library, progress -----------------------------------------------------

def test_a_preview_shows_what_is_here_and_a_newer_one_ends_it(env):
    env.run("--chapters", "1-3")
    ev, eng = Events(), HeldEngine()
    eng.cancel = lambda oid: oid in eng.running and eng.finish(oid, cancelled=True)
    ops = EngineOps(eng, ev, lambda: ".", None).methods()
    ask = {"url": NOVEL, "folderPath": str(env.folder), "edition": "g2"}
    ops["core.novel.preview"]({"opId": "a", **ask})
    ops["core.novel.preview"]({"opId": "b", **ask})
    done = {p["opId"]: p["result"] for m, p in ev.items if m == "ops.done"}
    assert done == {"a": {"ok": False, "error": "cancelled", "message": "cancelled"}}
    op = eng.running.popitem()[1]
    out = io.StringIO()
    with redirect_stdout(out):
        env.run(*op.argv[:-1])
    op.on_done({"exitCode": 0, "signal": None, "timedOut": False, "cancelled": False, "spawnError": None,
                "stdout": out.getvalue(), "stderrTail": ""})
    r = ev.items[-1][1]["result"]
    assert r["novel"] and r["listing"]["edition"] == "g2" and r["listing"]["fixed"] == "text"
    assert r["listing"]["saved_edition"] == "g1" and len(r["listing"]["units"]) == 2
    with pytest.raises(ValueError):
        ops["core.novel.preview"]({"opId": "c", "url": "https://a/1"})


def test_a_preview_reads_a_shrunken_list_only_when_told(env):
    """The screens offer "The site really has this few now" on this error code
    (novels/ListError.jsx) and then ask again with acceptShorter."""
    ev, eng = Events(), HeldEngine()
    eng.cancel = lambda oid: False  # each earlier one has ended
    ops = EngineOps(eng, ev, lambda: ".", None).methods()
    for flag, want in ((None, None), (False, None), (True, True)):
        ops["core.novel.preview"]({"opId": str(flag), "url": NOVEL, "acceptShorter": flag})
        op = eng.running.popitem()[1]
        assert json.loads(op.argv[op.argv.index("--novel-job") + 1]).get("accept_list") is want
    op.on_done({"exitCode": 1, "signal": None, "timedOut": False, "cancelled": False, "spawnError": None, "stderrTail": "",
                "stdout": json.dumps({"error": "novel_list_shrank", "message": "m"})})
    assert ev.items[-1][1]["result"] == {"ok": False, "error": "novel_list_shrank", "message": "m"}


def test_a_novel_without_a_book_yet_is_in_the_library(tmp_path):
    root = tmp_path / "manga"
    for name, files in (("New", [INDEX]), ("Empty", []), ("Done", [INDEX, "Done.epub"])):
        (root / name).mkdir(parents=True)
        for f in files:
            (root / name / f).write_text("{}")
    entries = {e["title"]: e for e in library_scan.scan_library(str(root), None, lambda gs: [
        [sorted(g["strings"]).index(x) for x in g["strings"]] for g in gs])}
    assert set(entries) == {"New", "Done"} and entries["New"]["noBook"] and entries["New"]["trackedKinds"] == ["novel"]
    assert "noBook" not in entries["Done"] and not entries["New"]["isImageOnly"]


def test_the_card_knows_what_a_run_left_undone(env):
    red = Reducer()
    env.src.fail = {"Chapter 2": SourceError("HTTP 500")}
    env.run()
    for e in env.events:
        red.apply(e)
    st = red.state
    assert st["novel"] == {"saved": 4, "missed": 1, "vanished": 0, "waiting": 0, "locked": 0, "empty": 0, "unasked": 0, "asks": 0} and st["phase"] == "done"
    assert st["itemKind"] == "novel" and st["chapterLabel"] == "Chapter 5" and st["totalChapters"] == 5
