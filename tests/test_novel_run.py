"""novels/run.py through the real main(), offline: a fake site whose one link is a
novel. What the storage does with the text is in test_novel_store.py and
test_novel_epub.py; here: which folder, which chapters, what is kept for later,
and what the app is told.
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
import zipfile

import pytest
from PIL import Image, ImageCms

import library_state
import metadata_editor
import series_ledger
from aio_core import resumable
from aio_core.library import ledger_view, merge, update_check
from aio_core.progress import Reducer
from item_kinds import parse_tmp_dir_name
from novels import locks
from novels import text as T
from novels.sources import BadBody, Edition, LIGHT, Series, Source, SourceError
from sites.base import NovelNotSupportedError
from tests.test_volume_pipeline import TITLE, URL, _VolSite, aio  # noqa: F401 - fixture

HID = "novel~volfake~abc"


def picture(fmt="JPEG"):
    buf = io.BytesIO()
    Image.new("RGB", (60, 90), "teal").save(buf, fmt)
    return buf.getvalue()


class Novel(Source):
    site = "volfake"

    def __init__(self):
        self.form, self.asked, self.fail, self.hook = "unknown", [], {}, None
        self.lists = {"g1": [f"Chapter {n}" for n in range(1, 6)], "g2": ["Chapter 1", "Chapter 2"]}

    def series(self, url, net):
        return Series(id="abc", title=TITLE, url=URL, form=self.form, authors=["A One"], description="About.",
                      tags=["Drama"], cover="https://volfake.test/cover",
                      editions=[Edition(k, f"Group {k}", len(v)) for k, v in self.lists.items()])

    def units(self, series, edition, net):
        return [{"sid": f"{edition}-{t}", "label": t, "volume": t if self.form == LIGHT else "", "state": "open"}
                for t in self.lists[edition]]

    def text(self, series, row, net):
        self.asked.append(row["label"])
        if self.hook:
            self.hook(row)
        if row["label"] in self.fail:
            raise self.fail[row["label"]]
        return [["p", "", f"This is the text of {row['label']} in {row['sid']}, long enough to be a chapter.", []],
                ["img", "https://volfake.test/pic", "", ""]]


class NovelSite(_VolSite):
    """Comic and novel under one link, switched by `novel`."""
    novel = True

    def __init__(self):
        super().__init__()
        self.source = Novel()

    def fetch_comic_context(self, url, scraper, make_request):
        if self.novel:
            raise NovelNotSupportedError(TITLE)
        return super().fetch_comic_context(url, scraper, make_request)

    def novel_source(self):
        return self.source


class Env:
    def __init__(self, aio, monkeypatch, tmp_path):
        self.aio, self.mp, self.site, self.events = aio, monkeypatch, NovelSite(), []
        self.src = self.site.source
        self.root, self.tmp = tmp_path / "manga", tmp_path / "tmp"
        self.tmp.mkdir()
        monkeypatch.setattr(aio, "resolve_site_handler", lambda url, site: self.site)
        monkeypatch.setattr(aio, "_emit", lambda kind, **f: self.events.append({"kind": kind, **f}))
        monkeypatch.setattr(aio, "make_request", self.request)
        monkeypatch.setattr("novels.run.time.sleep", lambda s: None)
        monkeypatch.setattr(locks, "_folder", lambda: str(tmp_path / "locks"))  # another test run has the same series
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("AIO_COORD_ENABLED", "0")
        self.pics = {"https://volfake.test/pic": picture(), "https://volfake.test/cover": picture("PNG")}

    def request(self, url, scraper, headers=None):
        class R:
            status_code, content, text = 200, self.pics.get(url, b""), ""
        return R

    def run(self, *argv):
        self.events.clear()
        self.src.asked.clear()
        self.mp.setattr(sys, "argv", ["aio-dl.py", URL, "--output-dir", str(self.root), "--temp-dir", str(self.tmp), *argv])
        self.aio.main()
        return self

    def stop(self, *argv):
        with pytest.raises(SystemExit) as e:
            self.run(*argv)
        return str(e.value.code)

    @property
    def folder(self):
        return self.root / TITLE

    def books(self):
        return sorted(str(p.relative_to(self.folder)).replace("\\", "/") for p in self.folder.rglob("*.epub"))

    def meta(self):
        return json.loads((self.folder / ".aio_series.json").read_text("utf-8"))

    def labels(self, name=f"{TITLE}.epub"):
        with zipfile.ZipFile(self.folder / name) as z:
            man = json.loads(z.read("META-INF/aio-novel.json"))
            assert z.testzip() is None
        return [u["info"]["label"] if "info" in u else u["rec"]["info"]["label"] for u in _units(man)]

    def tmps(self):
        return [p.name for p in self.tmp.iterdir()]


def _units(man):
    return list(man["units"].values()) if isinstance(man["units"], dict) else man["units"]


@pytest.fixture
def env(aio, monkeypatch, tmp_path):  # noqa: F811
    return Env(aio, monkeypatch, tmp_path)


def chapters(*ns):
    return [f"Chapter {n}" for n in ns]


# -- one series over time -------------------------------------------------

def test_a_book_grows_and_a_finished_one_is_left_alone(env, capsys):
    env.run("--chapters", "1-3")
    assert env.src.asked == chapters(1, 2, 3) and env.books() == [f"{TITLE}.epub"] and env.labels() == chapters(1, 2, 3)
    assert env.tmps() == []  # nothing left to keep
    env.run()
    assert env.src.asked == chapters(4, 5) and env.labels() == chapters(1, 2, 3, 4, 5)
    before = (env.folder / f"{TITLE}.epub").stat()
    capsys.readouterr()
    env.run()
    after = (env.folder / f"{TITLE}.epub").stat()
    assert env.src.asked == [] and (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert "No chapters selected" in capsys.readouterr().out
    assert env.events[-1]["kind"] == "done" and env.events[-1]["ok"]
    assert env.meta()["novel"]["units"] == 5 and env.meta()["novel"]["missing"] == 0
    assert env.meta()["novel"]["files"] == {"group": "book", "split": None, "keep": False}  # NovelUpdates.jsx shows it
    assert env.meta()["hid"] == HID and "chapters_downloaded" not in env.meta()


def test_a_failed_chapter_is_asked_for_again_and_takes_its_place(env):
    env.src.fail = {"Chapter 2": SourceError("HTTP 500")}
    env.run()
    assert env.labels() == chapters(1, 3, 4, 5) and env.meta()["novel"]["missing"] == 1
    assert {"kind": "still_missed", "count": 1, "log_path": None} in env.events
    env.src.fail = {}
    env.run()
    assert env.src.asked == chapters(2) and env.labels() == chapters(1, 2, 3, 4, 5)
    assert env.meta()["novel"]["missing"] == 0


def test_an_empty_page_is_fetched_twice_then_left_missing(env):
    env.src.fail = {"Chapter 2": BadBody("empty")}
    env.run()
    assert env.src.asked.count("Chapter 2") == 2 and env.labels() == chapters(1, 3, 4, 5)


def test_a_dead_site_is_not_asked_for_every_chapter(env):
    env.src.lists["g1"] = chapters(*range(1, 40))
    env.src.fail = {t: SourceError("no answer") for t in chapters(*range(3, 40))}
    env.run()
    assert len(env.src.asked) == 7 and env.labels() == chapters(1, 2)
    env.src.fail = {t: SourceError("no answer") for t in chapters(*range(1, 40))}
    assert "None of the 37 chapters" in env.stop()
    assert env.labels() == chapters(1, 2)
    event = next(e for e in env.events if e["kind"] == "error")
    assert "no answer" in Reducer().apply(event)["failureReason"]


def test_a_list_that_shrank_changes_nothing(env):
    env.src.lists["g1"] = chapters(*range(1, 21))
    env.run()
    env.src.lists["g1"] = chapters(1, 2)
    assert "Nothing was changed" in env.stop()
    assert len(env.labels()) == 20


def test_a_chapter_the_site_dropped_stays_in_the_book(env):
    env.run()
    env.src.lists["g1"] = chapters(1, 2, 4, 5, 6)
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5, 6)


# -- an interrupted run ------------------------------------------------------

def test_a_killed_run_resumes_with_what_it_had_and_what_it_was_asked(env):
    class Kill(BaseException):
        pass

    def hook(row):
        if row["label"] == "Chapter 3":
            raise Kill
    env.src.hook = hook
    with pytest.raises(Kill):
        env.run("--chapters", "1-4", "--split", "2ch")
    (name,) = env.tmps()
    assert parse_tmp_dir_name(name) == (HID, "novel") and env.books() == []
    (row,) = resumable.scan(str(env.tmp))
    assert row["cachedChapters"] == 2 and row["kind"] == "novel" and row["url"] == URL and row["format"] == "epub"
    env.src.hook = None
    env.run("--restore-parameters", "--format", "cbz")
    assert env.src.asked == chapters(3, 4) and env.books() == [f"{TITLE} - Part 001.epub", f"{TITLE} - Part 002.epub"]
    assert env.tmps() == []


def test_waiting_chapters_survive_a_run_with_other_settings(env):
    def hook(row):
        if row["label"] == "Chapter 3":
            raise KeyboardInterrupt
    env.src.hook = hook
    with pytest.raises(KeyboardInterrupt):
        env.run("--chapters", "1-4")
    env.src.hook = None
    env.run("--chapters", "5", "--split", "3ch")
    assert env.src.asked == chapters(5)  # 1 and 2 came from the earlier run
    assert sum((env.labels(b) for b in env.books()), []) == chapters(1, 2, 5)


@pytest.mark.parametrize("ids", ["kept", "new"])
def test_a_resume_takes_the_chapters_that_were_chosen_though_the_list_has_changed(env, ids):
    """The numbers have moved and "-3" would mean others by now."""
    kill_at(env, "Chapter 4", "--chapters", "-3")
    env.src.lists["g1"] = ["Prologue", *chapters(*range(1, 8))]
    if ids == "new":
        real = env.src.units
        env.src.units = lambda *a: [{**r, "sid": "new-" + r["sid"]} for r in real(*a)]
    env.run("--restore-parameters")
    assert env.labels() == chapters(3, 4, 5) and "Chapter 5" in env.src.asked


def test_a_new_run_forgets_what_an_interrupted_one_had_chosen(env):
    kill_at(env, "Chapter 2", "--chapters", "2")
    env.src.hook = lambda row: (_ for _ in ()).throw(KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        env.run("--chapters", "4-5")
    env.src.hook = None
    env.run("--restore-parameters")
    assert env.labels() == chapters(4, 5)


def test_typed_chapters_count_also_in_a_resume(env):
    kill_at(env, "Chapter 2", "--chapters", "2")
    env.run("--restore-parameters", "--chapters", "4")
    assert env.labels() == chapters(4)


def test_a_resume_with_nothing_to_resume_says_so(env):
    assert "nothing to resume" in env.stop("--restore-parameters")


def test_a_book_held_open_waits_for_the_next_run(env, monkeypatch):
    env.run("--chapters", "1-2")
    real = os.replace

    def held(src, dst, **kw):
        if str(src).endswith(f"{TITLE}.epub") or str(dst).endswith(f"{TITLE}.epub"):
            raise PermissionError(13, "in use", str(dst))
        return real(src, dst, **kw)
    monkeypatch.setattr(os, "replace", held)
    monkeypatch.setattr(os, "rename", held)
    env.run("--chapters", "1-3")
    assert env.labels() == chapters(1, 2) and any(e["kind"] == "pending_finish" for e in env.events)
    assert len(env.tmps()) == 1
    monkeypatch.setattr(os, "replace", real)
    monkeypatch.undo()
    env2 = env
    env2.mp.setattr(env.aio, "resolve_site_handler", lambda url, site: env.site)
    env2.mp.setattr(env.aio, "make_request", env.request)
    env2.mp.setattr(env.aio, "_emit", lambda kind, **f: env.events.append({"kind": kind, **f}))
    env.run("--chapters", "1-3")
    assert env.src.asked == [] and env.labels() == chapters(1, 2, 3) and env.tmps() == []


# -- the layout ----------------------------------------------------------------

def test_the_app_sending_todays_defaults_does_not_regroup(env):
    env.run("--chapters", "1-4", "--split", "2ch")
    parts = env.books()
    env.run("--chapters", "1-4", "--keep-chapters")
    env.run("--chapters", "1-4", "--komikku")
    assert env.books() == parts
    env.run("--chapters", "1-4", "--regroup", "--keep-chapters")
    assert len(env.books()) == 5 and f"{TITLE}.epub" in env.books()
    env.run("--regroup")
    assert env.books() == [f"{TITLE}.epub"] and not (env.folder / "Chapters").exists()


def test_komikku_gets_chapter_books_and_what_its_readers_want(env):
    env.run("--komikku", "--chapters", "1-2")
    assert len(env.books()) == 2 and not any("/" in b for b in env.books())
    assert (env.folder / "cover.jpg").read_bytes()[:2] == b"\xff\xd8"
    assert "<Series>Test Saga</Series>" in (env.folder / "ComicInfo.xml").read_text("utf-8")


def test_a_light_novel_gets_a_book_per_volume(env):
    env.src.form, env.src.lists["g1"] = LIGHT, ["Volume 1", "Volume 2", "Volume 2"]
    env.run()
    assert len(env.books()) == 3  # two different rows of one name stay two books


@pytest.mark.parametrize("bad", ["0ch", "xch", "abc", "0"])
def test_a_split_that_means_nothing_stops_before_anything_is_fetched(env, bad):
    assert env.stop("--split", bad)
    assert env.src.asked == []


# -- which translation ------------------------------------------------------------

def test_translations_are_never_mixed(env):
    env.run("--chapters", "1")
    assert env.labels() == chapters(1) and env.meta()["novel"]["edition"] == "g1"  # the longer one
    assert "another translation" in env.stop("--group", "Group g2")
    del env.src.lists["g1"]
    assert "no longer on the site" in env.stop()
    assert env.labels() == chapters(1)


def test_a_named_group_is_used_and_an_unknown_one_is_refused(env):
    assert "There are: Group g1 (5, id g1); Group g2 (2, id g2)" in env.stop("--group", "Nobody")
    assert not env.root.exists()
    env.run("--group", "group G2")
    assert env.meta()["novel"]["edition"] == "g2" and env.labels() == chapters(1, 2)


# -- folders: a novel and a comic of one title -----------------------------------

def _comic(env, *argv):
    env.site.novel = False
    env.run("--keep-chapters", "--no-final-file", "--image-prefetch-depth", "0", "--format", "cbz", *argv)
    env.site.novel = True


@pytest.mark.parametrize("first", ["comic", "novel"])
def test_a_comic_and_a_novel_under_one_link_never_share_a_folder(env, first):
    runs = {"comic": lambda: _comic(env), "novel": env.run}
    for kind in (first, {"comic": "novel", "novel": "comic"}[first]) * 2:
        runs[kind]()
    dirs = sorted(p for p in env.root.iterdir() if p.is_dir())
    assert len(dirs) == 2
    kinds = {tuple(sorted({f.suffix for f in d.iterdir() if f.suffix in (".epub", ".cbz")})) for d in dirs}
    assert kinds == {(".epub",), (".cbz",)}


def test_a_novel_does_not_take_the_folder_a_comic_has_just_claimed(env):
    env.folder.mkdir(parents=True)
    (env.folder / ".series_hid").write_text("abc", "utf-8")
    env.run("--chapters", "1")
    assert os.listdir(env.folder) == [".series_hid"]


def test_a_comic_does_not_take_the_folder_of_a_novel_without_books_yet(env):
    env.src.fail = {t: SourceError("down") for t in chapters(1, 2, 3, 4, 5)}
    env.stop()
    assert (env.folder / ".aio_novel.json").exists() and env.books() == []
    _comic(env)
    assert not list(env.folder.glob("*.cbz"))


def test_a_renamed_folder_is_still_the_novels(env):
    env.run("--chapters", "1-2")
    env.folder.rename(env.root / "My own name")
    env.run()
    assert [p.name for p in env.root.iterdir() if p.is_dir()] == ["My own name"]


# -- the others ----------------------------------------------------------------

def test_the_list_for_the_app(env, capsys):
    env.run("--list-chapters")
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "novel" and data["chapters"] == [] and data["units_total"] == 5
    first = data["units"][0]
    assert (first["sid"], first["label"], first["is"]) == ("g1-Chapter 1", "Chapter 1", "new")
    assert [e["count"] for e in data["editions"]] == [5, 2] and not env.root.exists()


def test_two_runs_of_one_novel(env):
    env.run("--chapters", "1")
    with locks.run_lock("volfake", HID):
        told = []
        t = threading.Thread(target=lambda: told.append(env.stop()))
        t.start()
        t.join()
    assert "another download of this novel" in told[0] and env.src.asked == []


def test_a_metadata_edit_during_an_update_waits_and_both_survive(env):
    env.run("--chapters", "1-2")
    book = str(env.folder / f"{TITLE}.epub")
    threads = []

    def hook(row):  # the editor saves while the chapters are still being fetched
        t = threading.Thread(target=metadata_editor.update_metadata, args=(book, {"title": "Mine", "writers": ["Me", "You"]}))
        t.start()
        threads.append(t)
        t.join()
    env.src.hook = hook
    env.run("--chapters", "1-3")
    assert len(threads) == 1 and env.labels() == chapters(1, 2, 3)
    got = metadata_editor.read_metadata(book)
    assert got["title"] == "Mine" and got["writers"] == "Me, You"


def test_pictures_are_saved_in_a_format_readers_can_show(env):
    env.pics["https://volfake.test/pic"] = picture("WEBP")
    env.run("--chapters", "1")
    with zipfile.ZipFile(env.folder / f"{TITLE}.epub") as z:
        (pic,) = [n for n in z.namelist() if n.startswith("EPUB/images/") and n != "EPUB/images/cover.jpg"]
        assert pic.endswith(".jpg") and z.read(pic)[:2] == b"\xff\xd8"


def test_the_library_sees_a_novel_and_not_its_numbers(env):
    env.run("--split", "2ch")
    (row,) = library_state.scan_library(str(env.root))
    assert row["tracked_kinds"] == ["novel"] and row["chapters"] == 5 and row["chapter_numbers"] == set()
    (child,) = env.aio._build_update_children(row, str(env.root))
    assert "--series-dir" in child[1] and "--split" not in child[1] and child[1][2] == URL
    meta = env.meta()
    assert ledger_view.tracked_kinds(meta) == ["novel"] == sorted(series_ledger.tracked_kinds(meta))
    assert update_check.prepare(str(env.folder))["plan"] == "novel"
    with pytest.raises(ValueError):
        ledger_view.apply_ignored(meta, "novel", ["1"], True)
    other = env.root / "Copy"
    shutil.copytree(env.folder, other)
    res = merge.merge_series_folders(str(env.folder), [str(other)], library_root=str(env.root),
                                     busy=lambda *a: None, collate=sorted)
    assert res["error"] == "novel_unsupported"


def test_deleting_the_leftovers_of_a_novel(env):
    d = env.tmp / f"tmpnovel_{HID}"
    (d / "units").mkdir(parents=True)
    with locks.run_lock("volfake", HID):
        out = []
        t = threading.Thread(target=lambda: out.append(resumable.delete_tmp(str(env.tmp), str(d), set())))
        t.start()
        t.join()
    assert out[0]["ok"] is False and d.exists()
    assert resumable.delete_tmp(str(env.tmp), str(d), set()) == {"ok": True} and not d.exists()


def test_text_is_what_the_site_sent(env):
    env.run("--chapters", "2")
    with zipfile.ZipFile(env.folder / f"{TITLE}.epub") as z:
        (page,) = [n for n in z.namelist() if n.startswith("EPUB/text/")]
        parts, _ = T.read(z.read(page).decode("utf-8"))
    assert any("This is the text of Chapter 2 in g1-Chapter 2" in b[2] for _m, bs in parts for b in bs if b[0] == "p")


# -- found by review -------------------------------------------------------------

def book(env):
    with zipfile.ZipFile(env.folder / f"{TITLE}.epub") as z:
        return {n: z.read(n) for n in z.namelist()}


def kill_at(env, label, *argv):
    def hook(row):
        if row["label"] == label:
            raise KeyboardInterrupt
    env.src.hook = hook
    with pytest.raises(KeyboardInterrupt):
        env.run(*argv)
    env.src.hook = None


def test_dead_chapters_do_not_block_new_ones(env):
    env.src.lists["g1"] = chapters(*range(1, 21))
    env.src.fail = {t: SourceError("no") for t in chapters(2, 5, 8, 11, 14, 17)}
    env.run()
    env.src.lists["g1"] += chapters(21, 22)
    env.run()
    assert {"Chapter 21", "Chapter 22"} <= set(env.labels()) and env.src.asked[:2] == chapters(21, 22)


def test_empty_pages_in_a_row_do_not_end_the_run(env):
    env.src.lists["g1"] = chapters(*range(1, 12))
    env.src.fail = {t: BadBody("empty") for t in chapters(*range(2, 10))}
    env.run()
    assert env.labels() == chapters(1, 10, 11)


def test_a_translation_without_an_id_is_one_too(env):
    env.src.lists = {"": chapters(1, 2, 3)}
    env.run("--split", "2ch")
    parts = env.books()
    env.src.lists["zz"] = chapters(*range(1, 9))
    env.run()
    assert env.books() == parts and env.meta()["novel"]["edition"] == "" and env.src.asked == []


@pytest.mark.parametrize("again", [False, True])
def test_the_list_changes_between_a_kill_and_its_resume(env, again):
    kill_at(env, "Chapter 4")
    env.src.lists["g1"] = ["Prologue", "Foreword", *env.src.lists["g1"]]
    if again:  # all rows have new ids
        env.src.lists = {"g1": env.src.lists["g1"]}
        units = env.src.units
        env.src.units = lambda *a: [{**r, "sid": "new" + r["sid"]} for r in units(*a)]
    env.run()
    assert env.labels() == ["Prologue", "Foreword", *chapters(1, 2, 3, 4, 5)]
    # New ids: what is waiting is compared with the site before its titles are believed.
    assert env.src.asked == [*(chapters(1, 2, 3) if again else ()), "Prologue", "Foreword", *chapters(4, 5)]
    env.run()
    assert env.src.asked == []


def test_a_list_may_stay_shorter_than_all_that_was_ever_saved(env):
    env.src.lists["g1"] = chapters(*range(1, 11))
    env.run()
    env.src.lists["g1"] = [f"Part {n}" for n in range(1, 11)]
    env.run()
    del env.src.lists["g1"][3]
    env.run()
    assert len(env.labels()) == 20


def test_volumes_of_one_name_stay_two_books_when_the_first_goes(env):
    env.src.form = LIGHT
    rows = [("a", "Volume 1"), ("b", "Volume 2"), ("c", "Volume 2"), ("d", "Volume 3")]
    env.src.units = lambda *a: [{"sid": s, "label": t, "volume": t, "state": "open"} for s, t in rows]
    env.run()
    books = env.books()
    assert len(books) == 4
    del rows[1]
    env.run()
    assert env.books() == books


def test_the_folder_with_the_most_chapters_is_updated(env):
    env.run("--chapters", "1-3", "--split", "1ch")
    shutil.copytree(env.folder, env.root / "zz backup")
    env.run("--regroup")
    env.src.lists["g1"] += chapters(6)
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5, 6)


@pytest.mark.parametrize("spec", ["90-99", "5-3", "90-"])
def test_a_selection_outside_the_list_is_an_error(env, spec):
    assert "has chapters 1 to 5" in env.stop("--chapters", spec)
    assert not env.root.exists()


def test_an_open_range_past_the_end_of_a_saved_novel_is_nothing_new(env, capsys):
    env.run()
    env.run("--chapters", "6-")
    assert "No chapters selected" in capsys.readouterr().out and env.events[-1]["ok"]


def test_a_first_run_that_saved_nothing_decides_nothing(env):
    env.src.fail = {t: SourceError("down") for t in env.src.lists["g1"]}
    env.stop("--split", "2ch")
    env.src.fail = {}
    env.run("--split", "1ch", "--group", "Group g2")
    assert len(env.books()) == 2 and env.meta()["novel"]["edition"] == "g2" and env.meta()["novel"]["listed"] == 2


def test_a_group_with_a_comma_in_its_name(env):
    env.src.series_, env.src.lists = env.src.series, {"g1": chapters(1, 2, 3), "g2": chapters(1), "g3": chapters(1, 2)}

    def series(url, net):
        s = env.src.series_(url, net)
        for e, name in zip(s.editions, ("Other", "Foo, Bar", "Foo")):
            e.name = name
        return s
    env.src.series = series
    env.run("--group", "Foo , bar")
    assert env.meta()["novel"]["edition"] == "g2"


def test_an_odd_answer_costs_one_chapter(env):
    env.src.fail = {"Chapter 2": TypeError("'<' not supported")}
    env.run()
    assert env.labels() == chapters(1, 3, 4, 5)


def test_a_run_stopped_while_the_list_is_read_is_not_resumed_as_the_older_one(env):
    kill_at(env, "Chapter 2", "--chapters", "1-2")
    units, seen = env.src.units, []

    def stop(*a):
        (d,) = env.tmp.iterdir()
        seen.append(json.loads((d / "run_params.json").read_text("utf-8"))["params"]["chapters"])
        raise KeyboardInterrupt
    env.src.units = stop
    with pytest.raises(KeyboardInterrupt):
        env.run()
    assert seen == ["all"]
    env.src.units = units
    env.run("--restore-parameters")
    assert env.labels() == chapters(1, 2, 3, 4, 5)


def cut(data):
    return data[:len(data) // 2]


@pytest.mark.parametrize("fmt", ["JPEG", "PNG", "WEBP", "AVIF", "404"])
def test_a_picture_that_is_gone_or_broken_costs_only_itself(env, fmt):
    good = picture("PNG")
    if fmt == "404":
        real = env.request

        def request(url, scraper, headers=None):
            r = real(url, scraper)
            r.status_code = 404 if url.endswith("/pic") else 200
            return r
        env.mp.setattr(env.aio, "make_request", request)
    else:
        buf = io.BytesIO()
        Image.effect_noise((200, 200), 60).convert("RGB").save(buf, fmt)
        env.pics["https://volfake.test/pic"] = cut(buf.getvalue())
    env.run("--chapters", "1-2")
    assert env.labels() == chapters(1, 2)
    assert sum(b"[Picture not available]" in v for v in book(env).values()) == 2
    env.mp.setattr(env.aio, "make_request", env.request)
    env.pics["https://volfake.test/pic"] = good
    env.run("--chapters", "all")
    assert "Chapter 1" not in env.src.asked  # not on every update
    env.run("--chapters", "1")
    assert env.src.asked == chapters(1) and sum(b"[Picture not available]" in v for v in book(env).values()) == 1
    env.run("--chapters", "1")
    assert env.src.asked == []


def test_a_site_that_is_down_puts_no_placeholders_into_a_book(env):
    class Down:
        status_code, content, text = 503, b"", ""
    real = env.request
    env.mp.setattr(env.aio, "make_request", lambda url, scraper, headers=None: Down if url.endswith("/pic") else real(url, scraper))
    assert "HTTP 503" in env.stop()
    assert env.books() == []


def test_control_characters_in_titles(env):
    env.src.lists["g1"] = ["Chapter 1\x08 \ufffe odd", "\x08"]
    env.run()
    assert env.labels() == ["Chapter 1 odd", "Chapter 2"]
    for name, data in book(env).items():
        if name.endswith((".xhtml", ".ncx", ".opf")):
            ET.fromstring(data)


def test_colours_and_transparency():
    buf = io.BytesIO()
    Image.new("RGBA", (9, 9), (0, 0, 0, 0)).save(buf, "PNG")
    from novels import run
    assert run._rgb(Image.open(io.BytesIO(buf.getvalue()))).getpixel((1, 1)) == (255, 255, 255)
    icc = ImageCms.ImageCmsProfile(ImageCms.createProfile("LAB")).tobytes()  # unfitting: the numbers stay
    im = Image.new("RGB", (9, 9), (10, 20, 30))
    im.info["icc_profile"] = icc
    assert run._rgb(im).getpixel((1, 1)) == (10, 20, 30)


def test_an_update_of_all_reads_what_its_children_write(env, monkeypatch):
    """A curly quote in a title is no letter of some Windows code pages."""
    env.src.lists["g1"] = ["Chapter 1: \u201cThe End\u201d"]
    env.run()
    seen = []

    def child(cmd, **kw):
        seen.append(kw)
        return subprocess.CompletedProcess(cmd, 0, "[1/1] \u201cThe End\u201d\n", "")
    monkeypatch.setattr(env.aio.subprocess, "run", child)
    env.mp.setattr(sys, "argv", ["aio-dl.py", "--update-all", "--output-dir", str(env.root)])
    env.aio.main()
    assert seen and all(kw.get("encoding") == "utf-8" and kw.get("errors") == "replace" for kw in seen)
