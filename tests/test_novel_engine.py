"""What the prose engine does when a site's list and its pages disagree with what is held:
which chapter is which after a list changed (novels/identity.py settle), locks and empty
rows, texts that are not whole, volumes put together from parts. The lists are made up;
the scenarios are those seen or feared on real sites. Runs go through the real main()
with the fake site of test_novel_run.py.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

from aio_core import recipe as R
from aio_core.library import update_check as U
from aio_core.library.questions import open_questions
from aio_core.progress import Reducer
from novels import identity, plan, run
from novels.pending import CHOICE
from novels.sources import BadBody, Edition, Empty, Gone, LIGHT, Locked, Page, Series, SourceError
from novels.store import INDEX
from tests.test_novel_job import _doubt, classes, look, lose, order
from tests.test_novel_run import chapters, env  # noqa: F401 - fixture
from tests.test_volume_pipeline import TITLE, aio  # noqa: F401 - fixture

DAY = 86400


def index(env):
    return json.loads((env.folder / INDEX).read_text("utf-8"))


def notes(env):
    """label -> what is noted about the chapter."""
    idx = index(env)
    return {idx["units"][u]["info"]["label"] if u != "*" else u: n for u, n in idx["notes"].items()}


@pytest.fixture
def clock(monkeypatch):
    now = [1_800_000_000.0]
    monkeypatch.setattr("novels.run.time.time", lambda: now[0])
    return now


def told(env):
    return next(e for e in env.events if e["kind"] == "novel_result")


def prose(words, about):
    return " ".join(f"{about}{n}" for n in range(words))


# -- which chapter is which: every row carries the number of its text ---------------------------

N = 40
AT = 4
NEW = -1
KINDS = {  # how a list names its rows: its label for text n at place p (from 1)
    "numbers": lambda n, p: f"Chapter {p}",
    "number and name": lambda n, p: f"Chapter {p}: Name {n}",
    "names": lambda n, p: f"Name {n}",
    "repeated names": lambda n, p: "Interlude" if n % 7 == 3 else f"Name {n}",
}


def scenarios(name):
    """scenario -> (ids, texts, labels, positional) after the change; before it: ids s0..,
    texts 0.., labels name(n, place)."""
    ids, old = [f"s{n}" for n in range(N)], list(range(N))
    put_in = old[:AT] + [NEW] + old[AT:]
    left_out = old[:AT] + old[AT + 1:]

    def labels(texts):
        return [name(n, p) for p, n in enumerate(texts, 1)]
    new = [f"n{n}" for n in range(N + 1)]
    late = [labels(old)[0], *labels(old)[:-1]]
    return {
        "growth": (ids + ["n"], old + [NEW], labels(old + [NEW]), False),
        "growth, places": (ids + ["n"], old + [NEW], labels(old + [NEW]), True),
        "one put in": (ids[:AT] + ["n"] + ids[AT:], put_in, labels(put_in), False),
        "one put in, places": (ids + ["n"], put_in, labels(put_in), True),
        "one left out": (ids[:AT] + ids[AT + 1:], left_out, labels(left_out), False),
        "one left out, places": (ids[:-1], left_out, labels(left_out), True),
        "new import": (new[:N], old, labels(old), False),
        "new import, one put in": (new, put_in, labels(put_in), False),
        "titles corrected": (ids, old, [name(n, p + (p > AT)) for p, n in enumerate(old, 1)], False),
        "titles one row late": (ids, old, late, False),
        "one left out, one added, places": (ids, left_out + [NEW], labels(left_out + [NEW]), True),
    }


def rows(ids, labels):
    return [{"sid": s, "label": t, "volume": "", "state": "open"} for s, t in zip(ids, labels)]


def first(listed):
    s = identity.sync({}, listed, "x")
    return {u: {"uid": u, **r} for u, r in s.records.items()}, s.order


# No pairing that ids or titles propose is right: nothing may change.
STOPS = {("numbers", "one put in, places"), ("numbers", "one left out, places"), ("numbers", "new import, one put in")}
BLIND = ("numbers", "one left out, one added, places")  # the list is the same as before


@pytest.mark.parametrize("scenario", scenarios(KINDS["names"]))
@pytest.mark.parametrize("kind", KINDS)
def test_no_chapter_is_tied_to_the_row_of_another(kind, scenario):
    known, order_ = first(rows([f"s{n}" for n in range(N)], [KINDS[kind](n, n + 1) for n in range(N)]))
    held = {u: n for n, u in enumerate(order_)}
    ids, texts, labels, positional = scenarios(KINDS[kind])[scenario]
    listed, asked = rows(ids, labels), []
    text_of = dict(zip(ids, texts))

    def same(uid, row):
        asked.append(row["sid"])
        return text_of[row["sid"]] == held[uid]
    if (kind, scenario) in STOPS:
        with pytest.raises(identity.ListMoved) as e:
            identity.settle(known, listed, "x", N, fit=held, same=same, positional=positional)
        assert e.value.pairs and all(text_of[sid] != held[u] for u, sid in e.value.pairs)
        return
    s = identity.settle(known, listed, "x", N, fit=held, same=same, positional=positional)
    wrong = [u for u, n in zip(s.order, texts) if u in held and held[u] != n]
    if (kind, scenario) == BLIND:
        assert wrong and not asked
        return
    assert not wrong and len(asked) <= 6
    assert not [u for u, n in zip(s.order, texts) if u not in held and n != NEW], "a held chapter is not offered again"
    if scenario.startswith("growth"):
        assert len(asked) == positional
    after = {**known, **s.records}
    assert len({r["info"]["sid"] for r in after.values()}) == len(after), "one id, one chapter"


def test_a_dropped_chapter_gives_its_id_to_the_next_one():
    """Places as ids: the third chapter has the second's id now."""
    known, order_ = first(rows("12345", "ABCDE"))

    def settle(ids, names, last, same=lambda u, r: known[u]["info"]["label"] == r["label"]):
        return identity.settle(known, rows(ids, names), "x", last, fit=order_, same=same, positional=True)
    s = settle("1234", "ACDE", 5)
    assert s.order == [order_[0], *order_[2:]] and s.gone == [order_[1]]
    known.update({u: {**known[u], **r} for u, r in s.records.items()})
    again = settle("1234", "ACDE", 4, None)
    assert again.order == s.order and again.gone == s.gone
    assert settle("12345", "ABCDE", 4).order == order_, "and when it comes back, it is the same one"


def test_a_new_chapter_with_the_title_of_a_dropped_one_is_new():
    known, order_ = first(rows("abc", ["One", "Two", "Interlude"]))
    s = identity.settle(known, rows("abde", ["One", "Two", "Three", "Interlude"]), "x", 3, fit=order_, same=lambda u, r: False)
    assert s.gone == [order_[2]] and s.order[:2] == order_[:2] and not set(s.order[2:]) & set(order_)


@pytest.mark.parametrize("moved", [False, True])
def test_without_an_answer_only_a_permanent_id_is_believed(moved):
    known, order_ = first(rows("abc", ["One", "Two", "Three"]))
    listed = rows("abx" if moved else "abc", ["One", "Two", "Three" if moved else "Other"])
    if moved:
        with pytest.raises(identity.ListMoved) as e:
            identity.settle(known, listed, "x", 3, fit=order_, same=lambda u, r: None)
        assert e.value.pairs == []
    else:
        assert identity.settle(known, listed, "x", 3, fit=order_, same=lambda u, r: None).order == order_
    # Nothing here that could say so: an edited book, stand-ins.
    assert identity.settle(known, listed, "x", 3, same=None).order == order_


def test_a_row_that_is_locked_now_is_not_asked_for():
    known, order_ = first(rows("abc", ["One", "Two", "Three"]))
    listed = [{**r, "state": "locked"} for r in rows("abc", ["One (VIP)", "Two (VIP)", "Three (VIP)"])]
    assert identity.settle(known, listed, "x", 3, fit=order_, same=None).order == order_


def test_one_chapter_before_and_after_corrections():
    def b(*texts):
        return [["p", "", x, []] for x in texts]
    one, other = prose(200, "a"), prose(200, "b")
    assert identity.alike(b(one), b("A title", one.replace("a50 ", "x ").replace("a120 ", "y "), "a note"))
    assert identity.alike(b(one), b(prose(40, "a"))) and not identity.alike(b(one), b(other))
    assert not identity.alike(b(one), b(prose(20, "a") + " " + other)), "a common opening is not enough"
    assert identity.alike(b("Short"), b("short.")) and identity.alike(b("Short"), b("Other")) is False
    assert identity.alike(b(), b("x")) is identity.alike([["img", "a", "", ""]], [["img", "a", "", ""]]) is None, "pictures say nothing"
    signs = "\u4e00\u4e8c\u4e09\u56db\u4e94\u516d\u4e03\u516b\u4e5d\u5341"
    assert identity.alike(b(signs), b(signs + signs[::-1])) and not identity.alike(b(signs), b(signs[::-1]))


# -- the same through a whole run ----------------------------------------------------------------

def site_of(env, *texts, positional=False, kind="numbers", ids=None):
    """The site lists these texts (numbers), by place or under ids of their own."""
    ids = ids or [str(p) for p in range(1, len(texts) + 1)]
    labels = [KINDS[kind](n, p) for p, n in enumerate(texts, 1)]
    by_id = dict(zip(ids, texts))
    env.src.units = lambda s, e, net: rows(ids, labels)
    env.src.facts = lambda s, e: {"positional": positional}

    def text(s, row, net):
        env.src.asked.append(row["sid"])
        return [["p", "", prose(50, f"t{by_id[row['sid']]}x"), []]]
    env.src.text = text


def test_chapters_that_moved_are_followed(env, capsys):
    site_of(env, 1, 2, 3, 4, 5, kind="number and name", positional=True)
    env.run()
    site_of(env, 1, 9, 2, 3, 4, 5, kind="number and name", positional=True)
    assert [u["is"] for u in look(env, capsys)["units"]] == ["held", "new", "held", "held", "held", "held"]
    env.run()
    assert env.labels() == [f"Chapter {p}: Name {n}" for p, n in enumerate((1, 9, 2, 3, 4, 5), 1)]
    assert "2" in env.src.asked and len(env.src.asked) <= 1 + 4
    env.run()
    assert env.src.asked == []


def test_a_choice_follows_its_chapter_and_not_its_place(env, capsys):
    site_of(env, 1, 2, 3, 4, kind="names", positional=True)
    env.run("--chapters", "name 1 - name 3")
    two = look(env, capsys)["units"][1]
    site_of(env, 1, 9, 2, 3, 4, kind="names", positional=True)
    env.run(order(units=[{"uid": two["uid"], "sid": two["sid"]}]))
    assert env.labels() == ["Name 1", "Name 2", "Name 3"], "its old place now holds a chapter nobody chose"


@pytest.mark.parametrize("index_lost", [False, True])
def test_a_list_that_fits_nothing_changes_nothing_and_is_not_offered(env, capsys, index_lost):
    site_of(env, 1, 2, 3, 4, 5, positional=True)
    env.run()
    before = (env.folder / f"{TITLE}.epub").read_bytes()
    site_of(env, 1, 9, 2, 3, 4, 5, positional=True)
    assert "renumbered" in env.stop()
    assert (env.folder / f"{TITLE}.epub").read_bytes() == before and env.src.asked == ["5"]
    assert next(e for e in env.events if e["kind"] == "error")["code"] == "novel_list_moved"
    if index_lost:
        lose(env, "gone")
    capsys.readouterr()
    env.stop("--list-chapters")
    said = json.loads(capsys.readouterr().out)
    assert said["error"] == "novel_list_moved" and env.src.asked == (["5"] if index_lost else [])
    row = U.result_row({}, U.listing_needs_check({"stdout": json.dumps(said), "exitCode": 1}))
    assert row["state"] == "error" and "renumbered" in row["errorMessage"]
    # It grows on, and the answer still holds.
    site_of(env, 1, 9, 2, 3, 4, 5, 6, positional=True)
    env.stop("--list-chapters")
    assert env.src.asked == (["5"] if index_lost else [])
    # The site puts it right.
    site_of(env, 1, 2, 3, 4, 5, 6, positional=True)
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5, 6) and "moved" not in index(env)["notes"]["*"]


def test_a_check_asks_for_no_text_when_it_has_nothing_to_offer(env, capsys):
    site_of(env, 1, 2, 3, 4, 5)
    env.run()
    real = env.src.units
    env.src.units = lambda *a: [{**r, "label": f"{r['label']}: named"} for r in real(*a)]
    assert set(classes(look(env, capsys)).values()) == {"held"} and env.src.asked == []
    env.run()  # writes the new titles, so it must know
    assert env.src.asked == ["1", "3", "5"] and env.labels()[0] == "Chapter 1: named"


def test_a_book_the_user_edited_is_no_witness(env):
    site_of(env, 1, 2, 3)
    env.run()
    for label in chapters(1, 2, 3):
        _doubt(env, label, edited=True)
    site_of(env, 7, 8, 9, kind="names")
    env.run()
    assert env.src.asked == [] and env.labels() == ["Name 7", "Name 8", "Name 9"]


def test_a_comparison_that_cannot_be_made_is_no_verdict(env):
    site_of(env, 1, 2, 3, kind="names")
    env.run()
    site_of(env, 1, 2, 3, 4, kind="names", ids=["a", "b", "c", "d"])

    def down(*a):
        raise SourceError("HTTP 500")
    env.src.text = down
    assert "HTTP 500" in env.stop() and "moved" not in index(env)["notes"]["*"]

    def gone(*a):
        raise Gone("404")
    env.src.text = gone
    assert "try again later" in env.stop() and "moved" not in index(env)["notes"]["*"]


@pytest.mark.parametrize("now", ["pictures only", "a mark only", "held without its picture"])
def test_a_chapter_that_cannot_say_which_it_is_disproves_nothing(env, now):
    img = ["img", "https://volfake.test/pic", "", ""]
    pic = env.pics["https://volfake.test/pic"]
    env.src.lists = {"g1": ["One"]}
    env.src.text = lambda *a: [img] if now == "pictures only" else [["p", "", "Hm.", []], img]
    if now == "held without its picture":
        del env.pics["https://volfake.test/pic"]
    env.run()
    env.pics["https://volfake.test/pic"] = pic
    if now == "a mark only":
        env.src.text = lambda *a: [["p", "", "Panda Novel", []]]
    env.src.units = lambda *a: rows(["g1-One", "n"], ["One, renamed", "Two"])
    env.run("--chapters", "One, renamed")
    assert env.labels() == ["One, renamed"]


def test_waiting_chapters_of_a_stopped_run_are_compared_too(env, capsys):
    site_of(env, 1, 2, 3, 4, positional=True)
    good = env.src.text

    def text(s, row, net):
        if row["sid"] == "3":
            raise KeyboardInterrupt
        return good(s, row, net)
    env.src.text = text
    with pytest.raises(KeyboardInterrupt):
        env.run()
    site_of(env, 9, 1, 2, 3, 4, positional=True)
    assert "renumbered" in env.stop() and env.books() == []
    site_of(env, 2, positional=True)
    capsys.readouterr()
    env.stop("--list-chapters")
    assert json.loads(capsys.readouterr().out)["error"] == "novel_list_moved", "nor does a check offer to finish with them"
    site_of(env, 1, 2, 3, 4, positional=True)
    env.run()
    assert env.src.asked == ["2", "3", "4"] and env.labels() == chapters(1, 2, 3, 4), "the last one waiting, then the rest"


# -- locked chapters -------------------------------------------------------------------------------

def shut_in_list(env, *labels):
    real = type(env.src).units
    env.src.units = lambda *a: [{**r, "state": "locked" if r["label"] in labels else "open"} for r in real(env.src, *a)]


def card(env):
    red = Reducer()
    for e in env.events:
        red.apply(e)
    return red.state


def js(expr, *args):
    """lib/novel.js in bare node; `a` is the list of arguments."""
    if shutil.which("node") is None:
        pytest.skip("node not on PATH")
    module = (Path(__file__).resolve().parents[1] / "UI-source" / "src" / "lib" / "novel.js").as_uri()
    code = f"const N = await import({json.dumps(module)}); const a = {json.dumps(args)}; process.stdout.write(JSON.stringify({expr}) ?? 'null');"
    r = subprocess.run(["node", "--input-type=module", "-e", code], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_locked_rows_from_the_list_to_the_card(env, capsys):
    shut_in_list(env, *chapters(4, 5))
    env.run()
    assert env.labels() == chapters(1, 2, 3) and told(env)["locked"] == 2 and env.events[-1]["ok"]
    assert "2 chapters are locked" in capsys.readouterr().out
    assert js("N.runNotes(a[0])", card(env)) == ["3 saved. 2 more are locked on the site."]
    assert env.meta()["novel"]["locked"] == 2 and env.meta()["novel"]["missing"] == 0
    env.run()
    out = capsys.readouterr().out
    assert "No chapters selected: 2 are locked" in out and out.count("locked") == 1
    assert js("N.runNotes(a[0])", card(env)) == ["Nothing was downloaded: 2 are locked on the site."]
    shut_in_list(env, "Chapter 5")
    assert [u.get("why") for u in look(env, capsys)["units"]][3:] == ["unlocked", None]
    env.run()
    assert env.src.asked == chapters(4)


def test_a_novel_that_is_all_locked_says_so(env, capsys):
    shut_in_list(env, *chapters(1, 2, 3, 4, 5))
    env.run()
    assert "No chapters selected: all 5 that are left are locked on the site." in capsys.readouterr().out
    assert not env.root.exists() and told(env)["locked"] == 5 and env.events[-1]["ok"]


def test_the_translation_with_the_most_open_chapters_is_taken():
    s = Series("a", "T", "u", editions=[Edition("long", "L", 90, locked=80), Edition("open", "O", 20), Edition("ai", "A", 500, ai=True)])
    assert run.choose_edition(s, None, []) == "open"
    s.editions[1].locked = 20
    assert run.choose_edition(s, None, []) == "long"
    s.editions[0].locked = 90
    assert run.choose_edition(s, None, []) == "ai", "nothing else has a text"


def test_a_lock_met_on_the_page_waits_longer_each_time(env, capsys, clock):
    env.src.fail = {"Chapter 2": Locked("no")}
    env.run()
    assert env.labels() == chapters(1, 3, 4, 5) and env.src.asked.count("Chapter 2") == 1
    assert (told(env)["locked"], told(env)["missed"], env.meta()["novel"]["missing"]) == (1, 0, 0)
    assert notes(env)["Chapter 2"] == {"state": "locked", "met": int(clock[0]), "times": 1}
    for days in (1, 2, 4, 8, 14, 14):
        clock[0] += days * DAY - 60
        two = look(env, capsys)["units"][1]
        assert two["is"] == "locked" and two["met"]
        env.run()
        assert env.src.asked == [], "a check offers what a run takes"
        clock[0] += 120
        two = look(env, capsys)["units"][1]
        assert (two["is"], two["why"]) == ("new", "again") and "failed" not in two
        env.run()
        assert env.src.asked == chapters(2) and env.events[-1]["ok"], "locked again is no failed run"
    env.src.fail = {}
    clock[0] += 15 * DAY
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5) and notes(env)["Chapter 2"] == {"state": "have"}


def test_a_waiting_lock_is_asked_for_when_it_is_named(env, capsys, clock):
    env.src.fail = {"Chapter 2": Locked("no")}
    env.run()
    units = look(env, capsys)["units"]
    two = units[1]
    assert js("a[0].map(N.askable)", units) == [False, True, False, False, False]
    picked = js("N.jobUnits(a[0], new Set(), new Set([a[1]]))", units, two["uid"])
    assert picked == [{"uid": two["uid"], "sid": two["sid"], "label": two["label"]}]
    assert js("N.unitTag(a[0])", {**two, "met": 1797768000}) == {"text": "looked locked on 20 Dec", "tone": "muted"}
    assert js("N.unitTag(a[0])", {"is": "new", "why": "again"})["text"] == "looked locked before"
    env.src.fail = {}
    env.run(order(units=picked))
    assert env.src.asked == chapters(2) and env.labels() == chapters(1, 2, 3, 4, 5)


def test_the_lists_lock_takes_the_place_of_one_met(env, capsys, clock):
    env.src.fail = {"Chapter 2": Locked("no")}
    env.run()
    shut_in_list(env, "Chapter 2")
    env.run()
    assert notes(env)["Chapter 2"] == {"state": "locked"}
    shut_in_list(env)
    assert look(env, capsys)["units"][1]["why"] == "unlocked", "at once, whatever was met before"


def test_a_locked_stretch_does_not_stop_the_open_chapters_behind_it(env, clock):
    env.src.lists["g1"] = chapters(*range(1, 41))
    env.src.fail = {t: Locked("no") for t in chapters(*range(2, 22))}
    env.run()
    assert env.labels() == chapters(1, *range(22, 41)) and told(env)["locked"] == 20


def test_a_long_locked_stretch_is_not_asked_through_in_one_go(env, clock):
    env.src.lists["g1"] = chapters(*range(1, 61))
    env.src.fail = {t: Locked("no") for t in chapters(*range(2, 50))}
    env.run()
    assert len(env.src.asked) == 26 and (told(env)["unasked"], told(env)["missed"]) == (34, 0)
    assert env.meta()["novel"]["missing"] == 0
    env.run()  # goes on behind the ones that rest
    assert env.src.asked[0] == "Chapter 27" and env.labels() == chapters(1, *range(50, 61))


def test_only_locks_in_a_row_end_the_asking(env, clock):
    env.src.lists["g1"] = chapters(*range(1, 61))
    env.src.fail = {t: Locked("no") for t in chapters(*range(2, 25), *range(26, 50))}
    env.run()
    assert env.labels() == chapters(1, 25, *range(50, 61)) and told(env)["unasked"] == 0


def test_a_saved_chapter_that_the_site_locks_is_still_a_saved_one(env, capsys):
    env.run()
    shut_in_list(env, "Chapter 4")
    env.run()
    assert env.src.asked == [] and notes(env)["Chapter 4"] == {"state": "have"}
    assert classes(look(env, capsys))["Chapter 4"] == "held" and env.meta()["novel"]["locked"] == 0


def test_a_run_of_locks_is_no_failure_and_an_error_among_them_is_told(env, clock):
    env.src.fail = {**{t: Locked("no") for t in chapters(1, 2, 3, 4)}, "Chapter 5": SourceError("HTTP 500")}
    env.run()
    assert env.events[-1]["ok"] and (told(env)["locked"], told(env)["missed"]) == (4, 1)
    assert js("N.runNotes(a[0])", card(env)) == ["0 saved, 1 could not be downloaded. Start it again to retry.",
                                                 "4 more are locked on the site."]


# -- rows without a text ----------------------------------------------------------------------------

def test_an_empty_row_is_final_until_it_is_named_or_renamed(env, capsys):
    env.src.fail = {"Chapter 2": Empty("404"), "Chapter 5": Empty("404")}
    env.run()
    assert (told(env)["empty"], told(env)["missed"]) == (2, 0) and env.labels() == chapters(1, 3, 4)
    assert env.meta()["novel"]["empty"] == 2 and env.meta()["novel"]["missing"] == 0
    data = look(env, capsys)
    assert classes(data)["Chapter 2"] == "empty"
    r, _ = U.diff_novel({"meta": {}, "members": [{"folderPath": str(env.folder)}]}, data)
    assert U.result_row({}, r)["state"] == "uptodate" and r["novel"]["new"] == r["novel"]["locked"] == 0
    env.run()
    assert env.src.asked == [] and env.events[-1]["ok"]
    env.run("--chapters", "2")
    assert env.src.asked == chapters(2) and env.events[-1]["ok"]
    real = env.src.units
    env.src.units = lambda *a: [{**x, "label": "Chapter 2: Now with text" if x["label"] == "Chapter 2" else x["label"]} for x in real(*a)]
    env.run()
    assert env.src.asked == ["Chapter 2: Now with text"] and len(env.labels()) == 4


# -- whole or not -------------------------------------------------------------------------------------

def pages(env, **by_label):
    """These chapters (Chapter1=...) have this answer; a list of blocks or a Page."""
    real = type(env.src).text

    def text(s, row, net):
        mine = by_label.get(row["label"].replace(" ", ""))
        if mine is None:
            return real(env.src, s, row, net)
        env.src.asked.append(row["label"])
        return mine
    env.src.text = text


def body(words):
    return [["p", "", prose(words, "w"), []]]


def test_a_cut_text_is_refused_and_a_nearly_whole_one_is_told_at_the_end(env, capsys):
    pages(env, Chapter1=Page(body(890), stated=1000), Chapter2=Page(body(950), stated=1000), Chapter3=Page(body(500), stated=1000, counted=981),
          Chapter4=Page(body(36), stated=40), Chapter5=Page(body(900), stated=1000))
    env.run()
    assert env.labels() == chapters(2, 3, 4, 5) and env.src.asked.count("Chapter 1") == 2
    lines = [x for x in capsys.readouterr().out.splitlines() if x.strip()]
    assert lines[-2:] == ["  Chapter 2: 5% missing (950 of 1,000 words)", "  Chapter 5: 10% missing (900 of 1,000 words)"]
    assert "2 saved chapters" in lines[-3] and "short" not in json.dumps(index(env)), "no mark stays"


def test_a_few_words_either_way_are_another_idea_of_a_word(env, capsys):
    pages(env, Chapter1=Page(body(10), stated=15), Chapter2=Page(body(9), stated=15))
    env.run()
    assert env.labels() == chapters(1, 3, 4, 5) and "% missing" not in capsys.readouterr().out


def test_a_resumed_run_still_names_what_the_stopped_one_saved_short(env, capsys):
    pages(env, Chapter1=Page(body(950), stated=1000))
    real = env.src.text

    def text(s, row, net):
        if row["label"] == "Chapter 2":
            raise KeyboardInterrupt
        return real(s, row, net)
    env.src.text = text
    with pytest.raises(KeyboardInterrupt):
        env.run()
    env.src.text = real
    capsys.readouterr()
    env.run()
    assert "Chapter 1" not in env.src.asked
    assert capsys.readouterr().out.rstrip().endswith("Chapter 1: 5% missing (950 of 1,000 words)")


@pytest.mark.parametrize("page", [
    Page([["p", "", "x " * 100, []]], ident="other"), [["p", "", "404 - Page not found", []]],
    [["p", "", "Please enable JavaScript to continue.", []]]])
def test_an_answer_that_is_another_page_is_not_saved(env, page):
    pages(env, Chapter2=page)
    env.run()
    assert env.labels() == chapters(1, 3, 4, 5) and told(env)["missed"] == 1


@pytest.mark.parametrize("label, text, is_", [
    ("Chapter 2", "404, page not found.", "empty"), ("Chapter 2", "Sign in to read this chapter.", "locked"), ("Chapter 2", "Panda Novel", "empty"),
    ("Error 404 - Page not found", prose(90, "w"), "empty")])
def test_what_the_site_saved_in_place_of_a_chapter_is_not_saved_nor_offered_for_ever(env, capsys, label, text, is_):
    """Its own word count fits these, so they are no bad answer."""
    env.src.lists["g1"][1] = label
    real = type(env.src).text
    env.src.text = lambda s, row, net: Page([["p", "", text, []]], stated=len(text.split())) if row["label"] == label else real(env.src, s, row, net)
    env.run()
    assert env.labels() == chapters(1, 3, 4, 5) and (told(env)[is_], told(env)["missed"]) == (1, 0)
    assert classes(look(env, capsys))[label] == is_
    env.run()
    assert env.src.asked == []


@pytest.mark.parametrize("page", [
    Page([["p", "", "x " * 100, []]], ident="g1-Chapter 2"), [["p", "", "He searched, and it was not found anywhere.", []]],
    [["p", "", "Page not found, said the screen. " + "x " * 90, []]]])
def test_a_story_may_say_what_a_site_says(env, page):
    pages(env, Chapter2=page)
    env.run()
    assert env.labels() == chapters(1, 2, 3, 4, 5)


def test_a_chapter_far_shorter_than_its_neighbours_gets_a_line(env, capsys):
    env.src.lists["g1"] = chapters(*range(1, 13))
    size = {"Chapter 1": 60, "Chapter 7": 290}
    env.src.text = lambda s, row, net: body(size.get(row["label"], 1000))
    env.run()
    out = capsys.readouterr().out
    assert "Chapter 1 has only 60 words; the chapters around it have about 1,000." in out and out.count("has only") == 1


# -- volumes put together from parts ---------------------------------------------------------------------

class Volumes:
    """A light novel whose source joins rows; `v`: sid -> [label, volume, rows, text]."""

    def __init__(self, env):
        env.src.form = LIGHT
        self.v = {"p1v1": ["Volume 1: Dawn", "Volume 1", 8, prose(100, "a")], "p5v6": ["Part 5 Volume 6", "Part 5 Volume 6", 3, prose(100, "b")]}
        env.src.units = lambda s, e, n: [{"sid": k, "label": x[0], "volume": x[1], "state": "open"} for k, x in self.v.items()]
        env.src.facts = lambda s, e: {"parts": {k: x[2] for k, x in self.v.items()}}

        def text(s, row, net):
            env.src.asked.append(row["sid"])
            x = self.v[row["sid"]]
            return Page([["h", "", "Row 1", []], ["p", "", x[3], []]], parts=x[2], removed=[["promo", "an ad"]])
        env.src.text = text


@pytest.fixture
def volumes(env):  # noqa: F811
    return Volumes(env)


def text_in(env):
    """The text of every book together."""
    out = ""
    for book in env.books():
        with zipfile.ZipFile(env.folder / book) as z:
            out += "".join(z.read(n).decode() for n in z.namelist() if n.endswith(".xhtml"))
    return out


def test_a_volume_comes_from_its_source_cleaned_and_is_one_book(env, volumes, monkeypatch):
    monkeypatch.setattr("novels.run.clean.clean", lambda *a, **k: pytest.fail("cleaned twice"))
    env.run()
    assert len(env.books()) == 2
    units = index(env)["units"].values()
    assert sorted(r["parts"] for r in units) == [3, 8]
    assert all("parts" not in r["info"] for r in units), "a listed row that changes would rewrite the book"
    assert "an ad" in json.dumps([json.loads(zipfile.ZipFile(env.folder / b).read("META-INF/aio-novel.json")) for b in env.books()])


def test_volumes_are_chosen_by_number_or_name_through_the_program(env, volumes, capsys):
    names = ["Part 1: Dawn Volume 1", "Part 1: Dawn Volume 2", "Part 2: Dusk Volume 1"]
    volumes.v = {f"v{n}": [name, name, 3, prose(50, f"t{n}x")] for n, name in enumerate(names)}
    env.stop("--chapters", "1")
    error = next(e for e in env.events if e["kind"] == "error")
    assert error["code"] == "novel_selection_unclear" and names[0] in error["message"] and names[2] in error["message"]
    assert env.src.asked == [] and not env.root.exists()
    env.run("--chapters", "2, part 2 volume 1")
    assert env.src.asked == ["v1", "v2"]


def test_a_volume_the_site_does_not_have_is_said_and_nothing_is_taken(env, volumes):
    volumes.v = {f"v{n}": [f"Volume {n}", f"Volume {n}", 3, prose(50, "a")] for n in range(2, 5)}
    env.stop("--chapters", "1")
    assert "the site has volumes 2 to 4" in next(e for e in env.events if e["kind"] == "error")["message"]
    assert env.src.asked == [] and not env.root.exists()


def test_what_a_source_took_out_of_a_chapter_is_in_the_books_record(env):
    env.src.text = lambda *a: Page([["p", "", prose(100, "a"), []]], removed=[["promo", "an ad"]])
    env.run("--chapters", "1")
    with zipfile.ZipFile(env.folder / env.books()[0]) as z:
        assert "an ad" in z.read("META-INF/aio-novel.json").decode()


def test_the_prompt_says_what_the_sites_version_lacks():
    ours = {"words": 1000, "pictures": 3, "italics": 4, "breaks": 0}
    seen = js("N.compareVersions(a[0])", {"ours": ours, "theirs": {"words": 2000, "pictures": 0, "italics": 0, "breaks": 0}})
    assert [(r["what"], r["ours"], r["theirs"], r["less"]) for r in seen["rows"]] == [
        ("Words", "1,000", "2,000", False), ("Pictures", "3", "0", True), ("Paragraphs with italics or bold", "4", "0", True)]
    assert seen["lost"] == "The site's version has no pictures and italics."
    assert js("N.compareVersions(a[0]).lost", {"ours": None, "theirs": ours}) == "Your book could not be read for the comparison."
    assert js("N.compareVersions(a[0]).lost", {"ours": ours, "theirs": ours}) is None


def test_another_upload_or_title_is_the_same_volume(env, volumes, capsys):
    env.run()
    before = env.books()
    volumes.v["p1v1"][0] = "Volume 1 (Light Novel)"
    volumes.v = {"p1v1": volumes.v["p1v1"], "p1v2": ["Volume 2", "Volume 2", 5, prose(100, "c")], "p5v6": volumes.v["p5v6"]}
    assert [u["is"] for u in look(env, capsys)["units"]] == ["held", "new", "held"] and env.src.asked == []
    env.run()
    assert env.src.asked == ["p1v2"] and set(before) < set(env.books()) and len(env.books()) == 3


def test_a_grown_volume_is_offered_and_never_replaced_by_itself(env, volumes, capsys):
    env.run()
    volumes.v["p1v1"][2:] = [26, prose(300, "a")]
    data = look(env, capsys)
    one = data["units"][0]
    assert (one["is"], one["why"], one["parts"]) == ("recheck", "grown", [8, 26])
    assert js("N.unitTag(a[0])", one)["text"] == "the site has 26 parts, yours 8"
    r, units = U.diff_novel({"meta": {}, "members": [{"folderPath": str(env.folder)}]}, data)
    assert r["novel"]["recheck"] == r["novel"]["grown"] == 1
    assert js("N.novelFacts(a[0])", r["novel"]) == ["1 with more text on the site"]
    crossed = U.patch_novel_ignored(U.result_row({}, r), units, [one["uid"]], True)
    assert crossed["novel"]["grown"] == crossed["novel"]["recheck"] == 0
    before = _stamps(env)
    env.run()
    assert env.src.asked == ["p1v1"] and _stamps(env) == before and told(env)["asks"] == 1 and told(env)["saved"] == 0
    assert js("N.unitTag(a[0])", look(env, capsys)["units"][0])["text"] == "in your book, a longer version waits for your decision"
    (q,) = open_questions(str(env.root))
    (ask,) = q["asks"]
    assert (q["folderPath"], ask["label"]) == (str(env.folder), "Volume 1: Dawn") and ask["theirs"]["words"] > ask["ours"]["words"]
    env.run()
    assert env.src.asked == [] and _stamps(env) == before and len(open_questions(str(env.root))) == 1


def _stamps(env):
    return {b: (env.folder / b).stat().st_mtime_ns for b in env.books()}


def _grow(env, volumes, rows=26, text=None):
    volumes.v["p1v1"][2:] = [rows, text or prose(300, "a")]
    env.run()


def _say(env, answer):
    """The app's answer to every open question, as the run it queues."""
    (q,) = open_questions(str(env.root))
    recipe = js("N.answerRecipe({...a[0], answers: a[1]})", q, {a["uid"]: answer for a in q["asks"]})
    env.run("--novel-job", json.dumps(R.novel_args(recipe["input"], {})["novelJob"]))


def test_replace_takes_the_version_that_is_already_here(env, volumes, capsys):
    env.run()
    _grow(env, volumes)
    _say(env, "replace")
    assert env.src.asked == [] and prose(300, "a") in text_in(env) and len(env.books()) == 2
    assert open_questions(str(env.root)) == [] and not (env.folder / CHOICE).exists()
    assert set(classes(look(env, capsys)).values()) == {"held"}


def test_keep_mine_asks_again_only_when_the_site_has_still_more(env, volumes, capsys):
    env.run()
    before = _stamps(env)
    _grow(env, volumes)
    _say(env, "keep")
    assert _stamps(env) == before and open_questions(str(env.root)) == [] and not (env.folder / CHOICE).exists()
    env.run()
    assert env.src.asked == [] and open_questions(str(env.root)) == []
    _grow(env, volumes, 30, prose(400, "a"))
    assert env.src.asked == ["p1v1"] and len(open_questions(str(env.root))[0]["asks"]) == 1
    _say(env, "replace")
    assert prose(400, "a") in text_in(env)


def test_a_question_left_open_is_about_the_newest_version(env, volumes):
    env.run()
    _grow(env, volumes)
    _grow(env, volumes, 30, prose(400, "a"))
    _say(env, "replace")
    assert prose(400, "a") in text_in(env) and open_questions(str(env.root)) == []


def test_an_edit_made_while_the_question_was_open_wins(env, volumes):
    env.run()
    _grow(env, volumes)
    _doubt(env, "Volume 1: Dawn", edited=True)
    _say(env, "replace")
    assert prose(300, "a") not in text_in(env) and open_questions(str(env.root)) == []


def test_a_version_that_got_lost_is_offered_again(env, volumes, capsys):
    env.run()
    _grow(env, volumes)
    shutil.rmtree(env.folder / CHOICE)
    _say(env, "replace")
    assert prose(300, "a") not in text_in(env) and open_questions(str(env.root)) == []
    assert classes(look(env, capsys))["Volume 1: Dawn"] == "recheck"


def test_a_run_stopped_before_it_could_ask_does_not_fetch_again(env, volumes, monkeypatch):
    env.run()
    with monkeypatch.context() as m:
        m.setattr("novels.run.Run._settle", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt))
        with pytest.raises(KeyboardInterrupt):
            _grow(env, volumes)
    env.run()
    assert env.src.asked == [] and len(open_questions(str(env.root))) == 1


def test_the_command_line_answers_with_a_flag(env, volumes):
    env.run()
    _grow(env, volumes)
    env.run("--replace-longer")  # one that was put aside
    assert env.src.asked == [] and prose(300, "a") in text_in(env) and open_questions(str(env.root)) == []
    volumes.v["p1v1"][2:] = [30, prose(400, "a")]
    env.run("--replace-longer")  # one that is new now
    assert prose(400, "a") in text_in(env) and open_questions(str(env.root)) == [] and not (env.folder / CHOICE).exists()


def test_the_flag_takes_the_sites_newest_not_the_copy_put_aside(env, volumes):
    env.run()
    _grow(env, volumes)
    volumes.v["p1v1"][2:] = [30, prose(400, "a")]
    env.run("--replace-longer")
    assert env.src.asked == ["p1v1"] and prose(400, "a") in text_in(env) and open_questions(str(env.root)) == []
    assert not list((env.folder / CHOICE).rglob("*.unit"))


def test_an_edited_volume_is_not_asked_about(env, volumes, capsys):
    env.run()
    _grow(env, volumes)
    _doubt(env, "Volume 1: Dawn", edited=True)
    env.run()
    assert open_questions(str(env.root)) == [] and not look(env, capsys)["units"][0].get("ask")


def test_a_volume_known_to_be_incomplete_is_fetched_once_more(env, volumes, capsys):
    real = env.src.text

    def short(*a):
        page = real(*a)
        page.parts, page.lacking = 6, True
        return page
    env.src.text = short
    env.run()
    assert classes(look(env, capsys))["Volume 1: Dawn"] == "recheck"
    env.run()
    assert set(classes(look(env, capsys)).values()) == {"held"} and open_questions(str(env.root)) == []


@pytest.mark.parametrize("how", ["not longer", "edited", "before parts were kept"])
def test_a_volume_that_must_stay_stays_and_is_not_offered_for_ever(env, volumes, capsys, how):
    real = env.src.text
    if how == "before parts were kept":
        env.src.text = lambda *a: real(*a).blocks
    env.run()
    env.src.text = real
    if how == "edited":
        _doubt(env, "Volume 1: Dawn", edited=True)
    volumes.v["p1v1"][2:] = [26, prose(90 if how == "not longer" else 300, "z")]
    env.run()
    assert env.src.asked == (["p1v1"] if how == "not longer" else [])
    assert prose(100, "a") in text_in(env)
    assert set(classes(look(env, capsys)).values()) == {"held"}
    env.run()
    assert env.src.asked == []
    if how == "not longer":
        volumes.v["p1v1"][2:] = [30, prose(400, "a")]
        env.run()
        assert env.src.asked == ["p1v1"] and len(open_questions(str(env.root))) == 1


def test_a_volume_whose_rows_do_not_all_have_text_is_not_grown_for_that(env, volumes, capsys):
    env.src.facts = lambda s, e: {"parts": {"p1v1": 12, "p5v6": 3}}
    env.run()
    assert set(classes(look(env, capsys)).values()) == {"held"}


def test_a_grown_volume_that_is_locked_now_rests(env, volumes, capsys, clock):
    env.run()
    volumes.v["p1v1"][2] = 26

    def shut(*a):
        raise Locked("no")
    env.src.text = shut
    env.run()
    assert env.events[-1]["ok"] and set(classes(look(env, capsys)).values()) == {"held"}
    clock[0] += 2 * DAY
    assert classes(look(env, capsys))["Volume 1: Dawn"] == "recheck"


# -- what is already on disk ------------------------------------------------------------------------------

def test_an_index_from_before_says_nothing_new(env, capsys):
    """Notes and records without any of the fields of locks, parts and moved lists."""
    env.run("--chapters", "1-3")
    path = env.folder / INDEX
    idx = index(env)
    idx["notes"] = {"*": {"listed": 5}}
    idx["notes"].update({u: {"state": "locked" if r["info"]["label"] == "Chapter 4" else "missing"}
                         for u, r in idx["units"].items() if r["info"]["label"] in chapters(4, 5)})
    path.write_text(json.dumps(idx), "utf-8")
    assert [(u["is"], u.get("why")) for u in look(env, capsys)["units"]][3:] == [("new", "unlocked"), ("new", "failed")]
    before = {b: (env.folder / b).stat().st_mtime_ns for b in env.books()}
    env.run("--chapters", "1-3")
    assert env.src.asked == [] and {b: (env.folder / b).stat().st_mtime_ns for b in env.books()} == before


def test_the_wait_is_counted_from_the_lock():
    note = {"met": 1000, "times": 3}
    assert plan.rests(note, 1000 + 4 * DAY - 1) and not plan.rests(note, 1000 + 4 * DAY)
    assert not plan.rests({}, 5) and not plan.rests(note, 10), "a clock that was set back ends the wait"
    assert plan.rests({"met": 1000, "times": 99}, 1000 + 13 * DAY) and not plan.rests({"met": 1000, "times": 99}, 1000 + 15 * DAY)


def test_a_bad_page_is_never_a_lock(env):
    env.src.fail = {"Chapter 2": BadBody("x")}
    env.run()
    assert told(env)["locked"] == 0 and notes(env)["Chapter 2"] == {"state": "missing"}
