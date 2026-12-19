"""What the app asks of the novel engine: --novel-job (novels/job.py), the update
check's list, and finishing or rearranging books without the site. Through the real
main() with the fake site of test_novel_run.py.
"""
from __future__ import annotations

import json
import os
import shutil
import zipfile

import pytest

import metadata_editor
from novels import job, plan, run
from novels.identity import Synced
from novels.sources import LIGHT, Edition, Page, Series, SourceError
from novels.store import INDEX, Copy, IndexUnusable, State, Store
from tests.test_novel_run import HID, Env, chapters, picture  # noqa: F401
from tests.test_novel_run import env, kill_at  # noqa: F401 - fixture
from tests.test_volume_pipeline import TITLE, aio  # noqa: F401 - fixture

BOOK = {"group": "book", "split": None, "keep": False}


def order(**kw):
    return "--novel-job=" + json.dumps({"v": 1, **kw})


LOCAL = dict(local=True, hid=HID)


def look(env, capsys, *argv):
    capsys.readouterr()
    env.run("--list-chapters", *argv)
    return json.loads(capsys.readouterr().out)


def classes(data):
    return {u["label"]: u["is"] for u in data["units"]}


def no_site(env):
    """From here on, asking the site for anything is an error."""
    def fail(*a, **k):
        raise AssertionError("the site was asked")
    env.mp.setattr(env.aio, "resolve_site_handler", fail)
    env.mp.setattr(env.aio, "make_request", fail)


def opf(env, name=f"{TITLE}.epub"):
    with zipfile.ZipFile(env.folder / name) as z:
        return next(z.read(n).decode("utf-8") for n in z.namelist() if n.endswith(".opf"))


def cover(env, name=f"{TITLE}.epub"):
    with zipfile.ZipFile(env.folder / name) as z:
        return next((z.read(n) for n in z.namelist() if n.endswith("images/cover.jpg")), None)


def hold(env, name):
    """`name` is open in another program. Returns what lets go of it."""
    real = {k: getattr(os, k) for k in ("replace", "rename", "remove")}

    def guard(act):
        def f(*a, **kw):
            if any(str(p).endswith(name) and ".aio_novel_stage" not in str(p) for p in a):
                raise PermissionError(13, "in use", str(a[-1]))
            return act(*a, **kw)
        return f
    for k, act in real.items():
        env.mp.setattr(os, k, guard(act))
    return lambda: [env.mp.setattr(os, k, act) for k, act in real.items()]


# -- the order itself ------------------------------------------------------

@pytest.mark.parametrize("text", ["", "[]", "{}", '{"v": 2}', '{"v": 1, "unknown": 1}', '{"v": 1, "local": true}',
                                  '{"v": 1, "layout": {"group": "x"}}', '{"v": 1, "layout": {"group": "split", "split": ["ch", 0]}}'])
def test_an_order_that_cannot_be_read_is_refused(text):
    with pytest.raises(ValueError):
        job.parse(text)


def test_the_comic_flags_do_not_count_beside_an_order(env):
    env.run("--komikku", "--group", "Nobody", "--split", "1ch", "--keep-chapters", "--format", "cbz", order())
    assert env.books() == [f"{TITLE}.epub"] and env.labels() == chapters(1, 2, 3, 4, 5)


def test_an_order_in_a_file_is_replayed_after_the_file_is_gone(env):
    path = env.tmp / "order.json"
    ids = [{"uid": "", "sid": f"g2-Chapter {n}"} for n in (1, 2)]
    path.write_text(json.dumps({"v": 1, "edition": "g2", "units": ids, "layout": {"group": "chapter"}}), "utf-8")
    kill_at(env, "Chapter 2", f"--novel-job=@{path}")
    path.unlink()
    env.run("--restore-parameters")
    assert env.src.asked == ["Chapter 2"] and len(env.books()) == 2 and env.meta()["novel"]["edition"] == "g2"


def test_a_choice_names_chapters_not_places(env, capsys):
    env.run(order(units=[]))
    data = look(env, capsys)
    chosen = [{"uid": u["uid"], "sid": u["sid"]} for u in data["units"] if u["label"] in chapters(2, 4)]
    env.src.lists["g1"] = ["Prologue", *chapters(1, 2, 4, 5)]
    env.run(order(units=[*chosen, {"uid": "x", "sid": "nowhere"}]))
    assert env.labels() == chapters(2, 4)
    assert next(e for e in env.events if e["kind"] == "novel_result")["vanished"] == 1
    assert "None of the chosen chapters" in env.stop(order(units=[{"uid": "x", "sid": "nowhere"}]))


def test_a_layout_is_kept_until_another_is_asked_for(env):
    env.src.fail = {t: SourceError("down") for t in env.src.lists["g1"]}
    env.stop(order(layout={"group": "split", "split": ["ch", 2]}))
    env.src.fail = {}
    env.run(order())  # the first run saved nothing, and its choice still stands
    assert len(env.books()) == 3
    env.run(order(layout=BOOK))
    assert env.books() == [f"{TITLE}.epub"]


def test_a_light_novel_is_one_book_per_volume_whatever_is_chosen(env):
    env.src.form, env.src.lists["g1"] = LIGHT, ["Volume 1", "Volume 2"]
    env.run(order(layout=BOOK))
    assert len(env.books()) == 2


def test_a_machine_translation_is_the_last_choice():
    s = Series("a", "T", "u", editions=[Edition("m", "M", 900, ai=True), Edition("h", "H", 20)])
    assert run.choose_edition(s, None, []) == "h" and run.choose_edition(s, None, [], "m") == "m"


# -- the check -----------------------------------------------------------------

def test_the_check_offers_what_a_run_takes(env, capsys):
    assert set(classes(look(env, capsys)).values()) == {"new"} and not env.root.exists()
    env.src.fail = {"Chapter 2": SourceError("HTTP 500")}
    env.run("--chapters", "1-3")
    uid = Store(str(env.folder), None)._load_index()
    uid = next(u for u, r in uid["units"].items() if r["info"]["label"] == "Chapter 4")
    Store(str(env.folder), None).set_ignored([uid], True)
    data = look(env, capsys, "--series-dir", str(env.folder))
    assert classes(data) == {"Chapter 1": "held", "Chapter 2": "new", "Chapter 3": "held", "Chapter 4": "new", "Chapter 5": "new"}
    two, four = data["units"][1], data["units"][3]
    assert two["why"] == "failed" and two["failed"] and four["ignored"]
    assert (data["fixed"], data["saved_edition"], data["held"], data["busy"]) == ("text", "g1", 2, False)
    env.src.fail = {}
    env.run(order())
    assert env.src.asked == chapters(5, 2)  # the one that failed before comes last
    Store(str(env.folder), None).set_ignored([uid], False)
    env.run(order())
    assert env.labels() == chapters(1, 2, 3, 4, 5)
    assert set(classes(look(env, capsys)).values()) == {"held"}


def test_a_copied_library_is_checked_without_opening_its_books(env, capsys, monkeypatch):
    env.run("--split", "2ch")
    for p in env.folder.glob("*.epub"):
        os.utime(p, (1, 1))
    opened = []
    real = run.epub.Epub.read
    monkeypatch.setattr(run.epub.Epub, "read", lambda self, path: opened.append(path) or real(self, path))
    assert set(classes(look(env, capsys)).values()) == {"held"} and opened == []


def test_an_older_book_put_back_is_noticed(env, capsys):
    env.run("--chapters", "1-2")
    old = (env.folder / f"{TITLE}.epub").read_bytes()
    env.run()
    (env.folder / f"{TITLE}.epub").write_bytes(old)
    assert [u["label"] for u in look(env, capsys)["units"] if u["is"] == "new" and u["why"] == "lost"] == chapters(3, 4, 5)


def test_waiting_chapters_are_known_again_after_a_new_import(env, capsys):
    kill_at(env, "Chapter 3", order(units=[{"uid": "", "sid": f"g1-Chapter {n}"} for n in (1, 2, 3)]))
    old = env.src.units
    env.src.units = lambda *a: [{**r, "sid": "new-" + r["sid"]} for r in old(*a)]
    data = look(env, capsys)
    assert classes(data)["Chapter 1"] == "waiting" == classes(data)["Chapter 2"] and data["fixed"] == "waiting"
    env.run(order(units=[{"uid": u["uid"], "sid": u["sid"]} for u in data["units"][:3]]))
    # The first two only to compare them with what is waiting (novels/identity.py settle).
    assert env.src.asked == chapters(1, 2, 3) and env.labels() == chapters(1, 2, 3)


def test_a_chosen_chapter_with_a_new_id_is_found_by_its_name(env):
    chosen = [{"uid": "x", "sid": f"old-{n}", "label": f"Chapter {n}"} for n in (2, 4)]
    env.run(order(units=[*chosen, {"uid": "y", "sid": "old-9", "label": "Chapter 9"}, {"uid": "z", "sid": "old", "label": ""}]))
    assert env.labels() == chapters(2, 4) and env.events[-1]["ok"]
    assert next(e for e in env.events if e["kind"] == "novel_result")["vanished"] == 2


def test_a_name_that_two_chapters_have_finds_none(env):
    env.src.units = lambda *a: [{"sid": s, "label": "Interlude", "volume": "", "state": "open"} for s in "ab"]
    assert "None of the chosen chapters" in env.stop(order(units=[{"uid": "x", "sid": "c", "label": "Interlude"}]))


def test_errors_of_a_check_are_for_the_app_too(env, capsys):
    env.src.lists["g1"] = chapters(*range(1, 21))
    env.run()
    env.src.lists["g1"] = chapters(1, 2)
    capsys.readouterr()
    env.stop("--list-chapters")
    assert json.loads(capsys.readouterr().out)["error"] == "novel_list_shrank"
    env.run(order(accept_list=True))
    assert len(env.labels()) == 20 and set(classes(look(env, capsys)).values()) == {"held"}


def test_another_translation_can_be_looked_at_but_not_mixed_in(env, capsys):
    env.run("--chapters", "1")
    data = look(env, capsys, order(edition="g2"))
    assert data["edition"] == "g2" and data["saved_edition"] == "g1" and set(classes(data).values()) == {"new"}
    assert "Delete it from the library" in env.stop(order(edition="g2"))


def test_chapters_waiting_in_another_translation_can_be_dropped(env):
    kill_at(env, "Chapter 3", order())
    assert "another translation" in env.stop(order(edition="g2"))
    env.run(order(edition="g2", discard=True))
    assert env.meta()["novel"]["edition"] == "g2" and env.labels() == chapters(1, 2) and env.tmps() == []


# -- doubtful chapters -----------------------------------------------------------

def _doubt(env, label, **kw):
    """Marks a chapter's record in the book, as a filled one will be."""
    store = Store(str(env.folder), run.epub.Epub(TITLE, language="en", series="volfake:abc", source="", sanitize=str), hid=HID)
    real = Store._apply

    def apply(self, s, pending, gen, res):
        for uid, c in s.live.items():
            if c.rec["info"]["label"] == label:
                s.recs[uid] = c.rec = {**c.rec, **kw, "rev": gen}
        return real(self, s, pending, gen, res)
    env.mp.setattr(Store, "_apply", apply)
    store.converge()
    env.mp.setattr(Store, "_apply", real)


def test_a_doubtful_chapter_is_fetched_once_and_then_settled(env, capsys):
    env.run("--chapters", "1-3")
    _doubt(env, "Chapter 2", placed=False, trans="other")
    assert classes(look(env, capsys))["Chapter 2"] == "recheck"
    env.run(order())
    assert env.src.asked == chapters(4, 5, 2)  # new ones first
    assert classes(look(env, capsys))["Chapter 2"] == "held" and env.meta()["novel"]["unproven"] == 0


def test_an_edited_doubtful_chapter_is_settled_too(env, capsys):
    env.run()
    _doubt(env, "Chapter 2", placed=False, trans="ai", edited=True)
    env.run(order())
    assert env.src.asked == chapters(2)
    assert classes(look(env, capsys))["Chapter 2"] == "held"
    env.run(order())
    assert env.src.asked == []


def test_a_recheck_that_fails_is_no_failed_run_and_goes_last(env, capsys):
    env.run("--chapters", "1-3")
    _doubt(env, "Chapter 2", placed=False)
    env.src.fail = {"Chapter 2": SourceError("HTTP 500")}
    env.run(order(units=[{"uid": "", "sid": "g1-Chapter 2"}]))
    assert env.events[-1]["ok"] and env.labels() == chapters(1, 2, 3)
    two = look(env, capsys)["units"][1]
    assert two["is"] == "recheck" and two["failed"]
    env.src.fail = {}
    env.run(order())
    assert "failed" not in look(env, capsys)["units"][1]


def test_classes_of_locked_and_retired_chapters():
    units = {"a": "locked", "b": "open", "c": "open", "d": "open"}
    synced = Synced({}, list(units), locked={"a"})
    state = State({}, 1, {}, {"d": Copy({"placed": True, "trans": "own"}, "h", lambda: None)}, {},
                  {"b": {"state": "locked"}}, {}, {}, [], {}, [], [], [], [], {})
    got = plan.classify(synced, {"c": {"retired": True}}, state, {"d": {}})
    assert [got[k].cls for k in "abcd"] == ["locked", "new", "retired", "held"] and got["b"].why == "unlocked"


# -- finishing and rearranging without the site ------------------------------------

def test_finish_makes_a_whole_book_and_leaves_the_rest_to_a_resume(env):
    kill_at(env, "Chapter 3", order())
    sites = env.aio.resolve_site_handler, env.aio.make_request
    no_site(env)
    env.run(order(**LOCAL))
    assert env.labels() == chapters(1, 2) and "A One" in opf(env) and "About." in opf(env) and cover(env)
    assert env.meta()["authors"] == ["A One"] and env.meta()["novel"]["edition"] == "g1"
    assert next(e for e in env.events if e["kind"] == "novel_result")["saved"] == 2
    env.mp.setattr(env.aio, "resolve_site_handler", sites[0])
    env.mp.setattr(env.aio, "make_request", sites[1])
    env.run("--restore-parameters")
    assert env.src.asked == chapters(3, 4, 5) and env.labels() == chapters(1, 2, 3, 4, 5) and env.tmps() == []


def test_finish_when_the_folder_is_gone(env):
    import shutil

    kill_at(env, "Chapter 3", order(layout={"group": "chapter"}))
    shutil.rmtree(env.root)
    no_site(env)
    env.run(order(**LOCAL))
    assert len(env.books()) == 2


def test_finish_after_a_book_was_open(env, capsys):
    env.run("--chapters", "1-2")
    let_go = hold(env, f"{TITLE}.epub")
    env.run(order())
    assert any(e["kind"] == "pending_finish" for e in env.events) and env.labels() == chapters(1, 2)
    let_go()
    data = look(env, capsys)
    assert data["unfinished"] and classes(data)["Chapter 5"] in ("waiting", "held")
    no_site(env)
    env.run(order(**LOCAL))
    assert env.labels() == chapters(1, 2, 3, 4, 5) and env.tmps() == []  # that download had got to its end
    env.run(order(**LOCAL))
    assert env.events[-1]["ok"]


def test_rearranging_keeps_what_the_books_say(env, capsys):
    env.run()
    metadata_editor.update_metadata(str(env.folder / f"{TITLE}.epub"), {"publisher": "Mine"})
    ledger = {k: v for k, v in env.meta().items() if k != "novel"}
    no_site(env)
    env.run(order(**LOCAL, layout={"group": "split", "split": ["ch", 3]}))
    assert env.books() == [f"{TITLE} - Part 001.epub", f"{TITLE} - Part 002.epub"]
    for b in env.books():
        assert "A One" in opf(env, b) and "About." in opf(env, b) and "Drama" in opf(env, b) and cover(env, b)
    assert {k: v for k, v in env.meta().items() if k != "novel"} == ledger
    assert env.meta()["novel"]["edition_name"] == "Group g1" and env.meta()["novel"]["files"]["group"] == "split"


def test_rearranging_past_an_open_book_can_be_finished(env, capsys):
    env.run("--split", "3ch")
    let_go = hold(env, "Part 002.epub")
    env.run(order(**LOCAL, layout=BOOK))
    let_go()
    assert len(env.books()) > 1 and look(env, capsys)["unfinished"]
    env.run(order(**LOCAL))
    assert env.books() == [f"{TITLE}.epub"] and env.labels() == chapters(1, 2, 3, 4, 5)
    assert not look(env, capsys)["unfinished"]


# -- crossing out --------------------------------------------------------------------

def test_crossing_out_never_starts_a_new_index(env):
    env.run()
    path = env.folder / INDEX
    store = Store(str(env.folder), None)
    for content in (None, b"{", b'{"schema": 99}'):
        path.unlink() if content is None else path.write_bytes(content)
        with pytest.raises(IndexUnusable):
            store.set_ignored(["a"], True)
        assert (path.read_bytes() if path.exists() else None) == content


def test_a_chapter_crossed_out_during_a_run_stays_out(env):
    def hook(row):
        if row["label"] == "Chapter 5":
            idx = json.loads((env.folder / INDEX).read_text("utf-8"))
            assert idx["files"]
            Store(str(env.folder), None).set_ignored([run.identity.new_uid("volfake", "g1-Chapter 5", ())], True)
    env.run("--chapters", "1-3")
    env.src.hook = hook
    env.run(order())
    assert env.labels() == chapters(1, 2, 3, 4)


def lose(env, how):
    path = env.folder / INDEX
    path.unlink() if how == "gone" else path.write_text("{")


@pytest.mark.parametrize("how", ["gone", "broken"])
@pytest.mark.parametrize("layout", [{"group": "split", "split": ["ch", 1]}, {"group": "chapter"}])
def test_rearranging_without_an_index_keeps_the_translation_and_the_choice(env, capsys, how, layout):
    env.run(order(edition="g2"))
    lose(env, how)
    env.run(order(**LOCAL, layout=layout))
    assert len(env.books()) == 2 and env.meta()["novel"]["edition"] == "g2"
    data = look(env, capsys)
    assert data["saved_edition"] == "g2" and data["files"]["group"] == layout["group"] and set(classes(data).values()) == {"held"}


def test_another_split_without_an_index_moves_the_chapters(env):
    """An index made up from the new order would say the books are already cut that way."""
    env.run(order(layout={"group": "split", "split": ["ch", 3]}))
    lose(env, "gone")
    env.run(order(**LOCAL, layout={"group": "split", "split": ["ch", 1]}))
    assert len(env.books()) == 5


@pytest.mark.parametrize("how", ["gone", "broken"])
@pytest.mark.parametrize("finish", [True, False])
def test_a_lost_index_before_the_first_book_mixes_nothing(env, capsys, how, finish):
    """The chapters wait in tmp, and its run_meta.json is all that names the translation."""
    kill_at(env, "Chapter 2", order(edition="g2", layout={"group": "chapter"}))
    lose(env, how)
    assert look(env, capsys)["edition"] == "g2"
    if finish:
        env.run(order(**LOCAL))
    env.run(order())
    assert env.src.asked == ["Chapter 2"] and len(env.books()) == 2 and env.meta()["novel"]["edition"] == "g2"


def test_starting_over_after_the_folder_was_deleted(env, capsys):
    kill_at(env, "Chapter 3", order())
    shutil.rmtree(env.folder)
    data = look(env, capsys, order(edition="g2"))
    assert data["fixed"] == "waiting" and data["saved_edition"] == "g1"
    assert "in no book yet" in env.stop(order(edition="g2"))
    env.run(order(edition="g2", discard=True))
    assert env.labels() == chapters(1, 2) and env.tmps() == [] and env.meta()["novel"]["edition"] == "g2"


def test_a_choice_stands_after_a_first_run_that_got_nothing(env, capsys):
    env.src.fail = {t: SourceError("down") for t in chapters(1, 2)}
    env.stop(order(edition="g2"))
    env.src.fail = {}
    data = look(env, capsys)
    assert data["edition"] == "g2" and data["fixed"] == "" and data["saved_edition"] is None
    env.run(order())
    assert env.meta()["novel"]["edition"] == "g2"


def test_lost_pictures_are_named_and_had_again_when_chosen(env, capsys):
    good = env.pics.pop("https://volfake.test/pic")
    env.run(order(edition="g2"))
    u = look(env, capsys)["units"][0]
    assert u["is"] == "held" and u["nopic"]
    env.pics["https://volfake.test/pic"] = good
    env.run(order())
    assert env.src.asked == []
    env.run(order(units=[{"uid": u["uid"], "sid": u["sid"]}]))
    assert env.src.asked == ["Chapter 1"]
    assert ["nopic" in x for x in look(env, capsys)["units"]] == [False, True]


@pytest.mark.parametrize("worse", ["a picture less", "cut short"])
def test_a_chapter_asked_for_again_is_not_replaced_by_a_worse_one(env, capsys, worse):
    two = [["p", "", "word " * 100, []], ["img", "https://volfake.test/pic", "", ""], ["img", "https://volfake.test/gone", "", ""]]
    env.pics.pop("https://volfake.test/gone", None)
    env.src.text = lambda *a: [list(b) for b in two]
    env.run("--chapters", "1")
    before = (env.folder / env.books()[0]).read_bytes()
    if worse == "a picture less":
        del env.pics["https://volfake.test/pic"]
    else:
        env.pics["https://volfake.test/gone"] = picture()
        env.src.text = lambda *a: Page([["p", "", "word " * 94, []], *map(list, two[1:])], stated=100)
    env.run("--chapters", "1")
    assert "Yours stays" in capsys.readouterr().out and (env.folder / env.books()[0]).read_bytes() == before


def test_chapters_typed_for_a_batch_are_no_places(env):
    env.run("--chapters", "10.5", order(places=False))
    assert env.labels() == chapters(1, 2, 3, 4, 5)


def test_the_id_comes_back_out_of_the_hid():
    for sid in ("abc", "_HrV", "-aOD", "a~b", "A~b", "x~0fe1", "8kL3"):
        assert run.sid_of(run.hid_for("atsumaru", sid)) == sid


def test_books_of_a_newer_version_are_left_alone(env):
    env.run()
    idx = json.loads((env.folder / INDEX).read_text("utf-8"))
    idx["settings"].update(needs=2, rev=99)
    (env.folder / INDEX).write_text(json.dumps(idx), "utf-8")
    env.src.lists["g1"].append("Chapter 6")
    before = env.labels()
    with pytest.raises(SystemExit, match="newer version"):
        env.run()
    assert env.labels() == before
