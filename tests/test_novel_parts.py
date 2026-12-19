"""The small parts of the prose engine: the cleaner, matching a fresh chapter list
with the known one, chapters waiting on disk, the locks, the atsu.moe reader, and
how --chapters is read. The atsu.moe answers are written by hand in the shape the
API had on 2026-12-18.
"""
from __future__ import annotations

import json
import random
import subprocess
import sys
from types import SimpleNamespace

import pytest

from novels import clean, identity, locks, run
from novels import text as T
from novels.pending import Pending
from novels.sources import BadBody, Net, SourceError
from novels.sources.atsu import AtsuNovels, to_blocks


def p(text, kind="", marks=()):
    return ["p", kind, text, [list(m) for m in marks]]


STORY = [p(f"Sentence {n} of a story that goes on for a good while and says many things.") for n in range(60)]


def cleaned(blocks, title="Chapter 767: The Birth (1)", **kw):
    out, removed, flags = clean.clean(blocks, title, **kw)
    return [b[2] for b in out], removed, flags


# -- cleaner --------------------------------------------------------------------

@pytest.mark.parametrize("line", ["Chapter 767: The Birth (1)", "<The Birth (1)>", "The Birth (1)"])
def test_the_title_is_not_repeated_in_the_text(line):
    out, removed, _ = cleaned([p(line), *STORY])
    assert out == [b[2] for b in STORY] and removed == [["title", line]]


@pytest.mark.parametrize("lines", [["TCF 767", "<The Birth (1)>"], ["The Birth (1)", "TCF 767"],
                                   ["Chapter 767: The Birth (1)", "TCF 767", "The Birth (1)"]])
def test_a_title_over_several_lines_goes_with_them(lines):
    assert cleaned([*map(p, lines), *STORY])[0] == [b[2] for b in STORY]


@pytest.mark.parametrize("title,lines", [
    ("Chapter 12: Help Me", ["\u201cHelp me!\u201d"]), ("Chapter 12: Run Away", ["Run away!", "Run away!!", "Run away..."]),
    ("Chapter 5: The Trial", ["DAY 5"]), ("Chapter 100: The Dungeon", ["HP 100"]), ("Chapter 3: Rain", ["Rain", "Rain"])])
def test_a_story_that_opens_with_its_title_keeps_its_lines(title, lines):
    out, _removed, _ = cleaned([*map(p, lines), *STORY], title)
    assert out[-len(STORY) - (1 if lines[0] == lines[-1] and len(lines) > 1 else len(lines))] == lines[0]


@pytest.mark.parametrize("line", [
    "He turned to the advanced chapters on sword intent and began to read.",
    "The captain pinned the new posting schedule to the barracks door.",
    "\u201cThe release schedule was moved up,\u201d the producer said.",
    "He typed the address the stalker had sent him, discord.gg/raven, and waited.",
    "T/N: The pun here is on the moon. A longer explanation is on our discord.gg/abc server.",
    "Translator\u2019s note: thank you Anna (patreon.com/x) for checking our Latin."])
def test_a_story_or_a_note_that_sounds_like_a_promo_stays(line):
    out, removed, _ = cleaned([p(line), *STORY, p(line)])
    assert out.count(line) == 2 and not removed


@pytest.mark.parametrize("line", [
    "Support us at patreon.com/abc to read ahead.", "discord.gg/abc", "Posting schedule: every day at 10 GMT",
    "Advanced chapters are available on our website!", "Read the latest chapters at site.com"])
def test_a_promo_goes(line):
    assert cleaned([*STORY, p(line)])[1] == [["promo", line]]


def test_error_pages_and_chapters_called_like_one():
    assert all(map(clean.is_junk_title, ["Error 404 - Page Not Found.", "404", "Page not found", "404 Not Found"]))
    assert not any(map(clean.is_junk_title, ["Chapter 3: Error 404", "", "Page Not Found in the Book", "Chapter 404"]))


def test_page_footers_by_their_numbers():
    foot = " Somebody | uploads.com"
    texts = ["One. 7" + foot, "8" + foot + " starts the page", "cut in the mid9" + foot, "OceanofPDF.com", "In February 2021" + foot,
             "Last." + foot]
    out = clean.clean([p(t) for t in texts], "Volume 1", site="atsumaru", volume=True)[0]
    assert [b[2] for b in out] == ["One.", "starts the page", "cut in the mid", "In February 2021", "Last."]


def test_headings_in_the_notes_at_the_end_are_no_contents():
    bold = lambda t: p(t, marks=[[0, len(t), "b"]])  # noqa: E731
    out = clean.clean([*STORY, bold("Chapter 1: A"), p("note"), bold("Chapter 2: B")], "Volume 1", volume=True)[0]
    assert not [b for b in out if b[0] == "h"]
    out = clean.clean([bold("Chapter 1: A"), *STORY, bold("Chapter 2: B"), *STORY], "Volume 1", volume=True)[0]
    assert len([b for b in out if b[0] == "h"]) == 2


@pytest.mark.parametrize("line", ["Chapter", "TCF 76", "The Birth of a nation was long.", "767"])
def test_a_first_line_that_is_not_the_title_stays(line):
    assert cleaned([p(line), *STORY])[0][0] == line


def test_promos_go_only_from_the_edges_and_are_kept_on_record():
    line = "Join us at discord.gg/abc for more."
    out, removed, _ = cleaned([*STORY[:30], p(line), *STORY[30:], p(line)])
    assert out.count(line) == 1 and removed == [["promo", line]]


@pytest.mark.parametrize("line", ["T/N: a pun on the word for moon.", "Translator: A  Editor: B", "I hate F**k ups", "* * *"])
def test_notes_credits_and_odd_lines_stay(line):
    assert cleaned([*STORY, p(line)])[0][-1] == line


def test_a_cleaner_that_would_take_too_much_takes_nothing():
    long = "Read the latest chapters at site.com " + "and then we walked home together in the rain " * 8
    out, removed, flags = cleaned([*STORY[:20], p(long)])
    assert out[-1] == long and removed == [] and flags


def test_a_page_footer_glued_to_a_sentence_is_cut_off_with_its_marks():
    text = "She spoke to them. 47 Somebody | uploads.com"
    out, removed, _ = clean.clean([p(text, marks=[[0, 3, "i"], [4, len(text), "b"]])], "Volume 1", site="atsumaru", volume=True)
    assert out[0][2] == "She spoke to them." and out[0][3] == [[0, 3, "i"], [4, 18, "b"]] and removed[0][0] == "site tail"
    assert cleaned([p(text)], site="other")[0] == [text]


# -- the fresh list against the known one ------------------------------------------

def rows(*labels):
    return [{"sid": f"s{x}", "label": f"Chapter {x}", "volume": "", "state": "open"} for x in labels]


def known(s):
    return {u: {"uid": u, **r} for u, r in s.records.items()}


def test_a_chapter_added_in_the_middle_moves_nothing():
    a = identity.sync({}, rows(1, 2, 3), "x")
    b = identity.sync(known(a), rows(1, "1b", 2, 3, 4), "x")
    key = {r["info"]["label"]: r["key"] for r in b.records.values()}
    assert all(b.records[u]["key"] == r["key"] for u, r in a.records.items())
    assert sorted(key, key=key.get) == ["Chapter 1", "Chapter 1b", "Chapter 2", "Chapter 3", "Chapter 4"] and b.moved == 0


def test_a_chapter_with_a_new_id_and_its_old_name_is_the_same_one():
    a = identity.sync({}, rows(1, 2, 3), "x")
    again = rows(1, 2, 3)
    again[1]["sid"] = "new"
    b = identity.sync(known(a), again, "x")
    assert b.order == a.order and not b.gone
    again[1]["label"] = "Something else"
    c = identity.sync(known(a), again, "x")
    assert len(c.gone) == 1 and c.order[1] not in a.order


def test_keys_stay_unique_and_in_order_however_lists_grow():
    rng = random.Random(3)
    have, listed, n = {}, [0], 0
    for _ in range(60):
        for _ in range(rng.randint(1, 5)):
            n += 1
            listed.insert(rng.randint(0, len(listed)), n)
        s = identity.sync(have, rows(*listed), "x")
        have = known(s)
        keys = [s.records[u]["key"] for u in s.order]
        assert keys == sorted(keys) and len(set(keys)) == len(keys) and s.moved == 0


@pytest.mark.parametrize("gap", [(1485, None), (1, 1485)])
def test_many_chapters_put_in_one_place_keep_short_keys(gap):
    """Keys are part of file names, and Windows ends a path at 260 characters."""
    first, last = gap
    here = [first, *range(last, last + 5)] if last else [*range(first, first + 5)]
    a = identity.sync({}, rows(*here), "x")
    b = identity.sync(known(a), rows(*range(1, 1500)), "x")
    keys = [b.records[u]["key"] for u in b.order]
    assert keys == sorted(set(keys)) and b.moved == 0 and max(map(len, keys)) <= 11


def test_a_second_interlude_is_not_the_lost_first_one():
    def named(*labels):
        return [{"sid": s, "label": t, "volume": "", "state": "open"} for s, t in labels]
    a = identity.sync({}, named(("i", "Interlude"), ("1", "C1"), ("2", "C2")), "x")
    b = identity.sync(known(a), named(("1", "C1"), ("2", "C2"), ("i2", "Interlude")), "x")
    assert b.order[-1] not in a.order and len(b.gone) == 1
    c = identity.sync(known(a), named(("i2", "Interlude"), ("1", "C1"), ("2", "C2")), "x")
    assert c.order == a.order


def test_a_whole_list_imported_again_is_recognised():
    a = identity.sync({}, rows(*range(1, 12)), "x")
    again = [{**r, "sid": "n" + r["sid"]} for r in rows(*range(1, 14))]
    b = identity.sync(known(a), again, "x")
    assert b.order[:11] == a.order and not b.gone
    again[0], again[1] = again[1], again[0]  # one that moved is a new one, not all the rest
    assert len(set(identity.sync(known(a), again, "x").order) & set(a.order)) == 10


@pytest.mark.parametrize("before,now", [([1, 2, 3, 5, 6, 4], range(1, 13)), ([1, 2, 3, "Notice"], range(1, 10))])
def test_new_chapters_follow_the_last_one_whatever_moved_or_left(before, now):
    a = identity.sync({}, rows(*before), "x")
    b = identity.sync(known(a), rows(*now), "x")
    fresh = [b.records[u]["key"] for u in b.order if u not in a.records]
    assert fresh == sorted(fresh) and fresh[0] > max(r["key"] for r in a.records.values())


def test_a_chapter_known_only_by_its_uid_gets_its_place_back():
    a = identity.sync({}, rows(1, 2), "x")
    bare = {u: {"uid": u, "rev": 1, "hash": "h"} for u in a.order}
    b = identity.sync(bare, rows(1, 2, 3), "x")
    assert b.order[:2] == a.order and b.records[a.order[0]] == a.records[a.order[0]]


def test_chapters_gone_long_ago_do_not_count_as_shrinking():
    a = identity.sync({}, rows(*range(20)), "x")
    assert identity.sync(known(a), rows(*range(9)), "x", last=10).order
    with pytest.raises(identity.ListingShrank):
        identity.sync(known(a), rows(1, 2), "x", last=10)


def test_a_list_that_shrank_is_not_believed():
    a = identity.sync({}, rows(*range(20)), "x")
    for few in ([], rows(1, 2)):
        with pytest.raises(identity.ListingShrank):
            identity.sync(known(a), few, "x")


# -- waiting chapters ---------------------------------------------------------------

def test_waiting_chapters_and_files_that_are_none(tmp_path):
    body = T.Body([p("Text \ud83d of it"), ["img", "a.jpg", "", ""]], {"a.jpg": b"\x00\xff"}, [["promo", "x"]])
    mine, other = Pending(str(tmp_path), "a:1:g"), Pending(str(tmp_path), "b:2:g")
    assert mine.empty()
    mine.save({"uid": "u1"}, "h1", body)
    other.save({"uid": "u2"}, "h2", body)
    (tmp_path / "units" / "u3.unit").write_bytes((tmp_path / "units" / "u1.unit").read_bytes()[:-5])
    assert list(mine.left()) == ["u1"]
    (op,) = mine.ops()
    got = op["fetch"]()
    assert (got.blocks, got.assets, got.removed) == (body.blocks, body.assets, body.removed)
    assert not (tmp_path / "units" / "u3.unit").exists()  # broken: useless to anyone
    mine.drop("u1")
    assert mine.left() == {} and not mine.empty()  # the other series' chapter is still there
    assert [(o["id"], o["hash"], o["correction"]) for o in other.ops()] == [("u2", "h2", False)]


def test_a_lock_holds_against_another_process(tmp_path):
    code = ("import sys; from novels.locks import run_lock, Locked\n"
            "try:\n with run_lock('s','h'): print('got')\nexcept Locked: print('locked')")

    def other():
        return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True).stdout.strip()
    with locks.run_lock("s", "h"):
        with locks.run_lock("s", "h"):  # the holder may take it again
            assert other() == "locked"
        assert other() == "locked"
    assert other() == "got"


# -- atsu.moe --------------------------------------------------------------------------

CHAPTER = {"paragraphs": ["One \U0001f600 two three", "[Level up]", "* * *"], "kinds": ["", "system"],
           "marks": [{"at": 0, "from": 7, "to": 10, "style": "i"}, {"at": 9, "from": 0}, {"at": "x"}],
           "images": [{"at": 1, "key": "/novels/a.avif", "alt": "A"}, {"at": 99, "key": "static/z.avif"}], "wordCount": 9}


def test_atsu_text_marks_kinds_and_pictures():
    assert to_blocks(CHAPTER) == [
        ["p", "", "One \U0001f600 two three", [[6, 9, "i"]]],  # the site counts an emoji as two
        ["img", "https://cdn.atsu.moe/static/novels/a.avif", "A", ""],
        ["p", "system", "[Level up]", []], ["p", "", "* * *", []],
        ["img", "https://cdn.atsu.moe/static/z.avif", "", ""]]


def test_an_atsu_picture_at_an_odd_place_does_not_cost_the_chapter():
    out = to_blocks({"paragraphs": ["a"], "images": [{"at": "0", "key": "a"}, {"at": {"x": 1}, "key": "b"}, {"at": None, "key": "c"}]})
    assert [b[1][-1:] for b in out if b[0] == "img"] == ["a", "c", "b"]


@pytest.mark.parametrize("text,want", [
    ("*Source: Yen Press, Vol. 1*", "Source: Yen Press, Vol. 1"), ("a [Spanish](https://x.y/z_(b)) b", "a Spanish b"),
    ("What the F**k is *this* and F**k", "What the F**k is this and F**k"), ("**Bold** 2 * 3 * 4", "Bold 2 * 3 * 4")])
def test_a_synopsis_loses_its_markdown_only(text, want):
    from novels.sources.atsu import _plain
    assert _plain(text) == want


def test_an_atsu_chapter_cut_short_is_refused():
    with pytest.raises(BadBody, match="cut short"):
        to_blocks({"paragraphs": ["a few words"], "wordCount": 900})


def _net(answers):
    def request(url):
        path = url.split("/api/")[1].split("?")[0]
        status, payload = answers[path]
        return SimpleNamespace(status_code=status, text=str(payload), content=b"", json=lambda: payload)
    return Net(request)


def test_an_atsu_series_and_its_translations():
    def row(i, group, index, title):
        return {"id": i, "scanlationMangaId": group, "index": index, "title": title, "number": 1.5}
    listed = {"chapters": [row("B", "g1", 2, " Chapter\ufe0f  2 "), row("b", "g1", 1, ""), row("-c", "g2", 1, "X"), {"no": "id"}]}
    page = {"mangaPage": {"title": "A Tale (Volume)", "medium": "Novel", "synopsis": "**Bold** one", "poster": {"image": "posters/x.jpg"},
                          "authors": [{"name": "W", "type": "Author"}, {"name": "D", "type": "Artist"}],
                          "genres": [{"name": "Drama", "weight": "Unweighted"}, {"name": "Cook", "weight": "Incidental"}],
                          "scanlators": [{"id": "g1", "name": "One"}]}}
    net = _net({"manga/page": (200, page), "manga/allChapters": (200, listed)})
    src = AtsuNovels()
    s = src.series("https://atsu.moe/manga/aB-1", net)
    assert (s.id, s.form, s.authors, s.tags, s.description) == ("aB-1", "light_novel", ["W"], ["Drama"], "Bold one")
    assert s.cover == "https://cdn.atsu.moe/static/posters/x.jpg"
    assert [(e.id, e.name, e.count) for e in s.editions] == [("g1", "One", 2), ("g2", "g2", 1)]
    assert [(u["sid"], u["label"], u["volume"]) for u in src.units(s, "g1", net)] == [
        ("b", "Chapter 1", "Chapter 1"), ("B", "Chapter 2", "Chapter 2")]


@pytest.mark.parametrize("answer", [(404, "Chapter not found"), (200, {}), (200, []), (503, "busy")])
def test_an_atsu_answer_that_is_no_chapter_is_an_error_not_a_chapter(answer):
    s = SimpleNamespace(id="m")
    with pytest.raises(SourceError):
        AtsuNovels().text(s, {"sid": "c"}, _net({"read/novelChapter": answer}))


# -- --chapters and names ------------------------------------------------------------------

@pytest.mark.parametrize("spec,want", [
    ("all", [0, 1, 2, 3, 4]), ("", [0, 1, 2, 3, 4]), ("2", [1]), ("2-3, 5", [1, 2, 4]), ("4-", [3, 4]), ("-2", [3, 4]),
    ("1-99", [0, 1, 2, 3, 4]), ("0", []), ("9", []), ("3-2", []), ("-0", []), ("1.0-2.0", [0, 1])])
def test_chapters_are_places_in_the_list(spec, want):
    assert run.pick(spec, 5) == want


@pytest.mark.parametrize("spec", ["1.5", "abc", "1-2-3"])
def test_a_place_that_cannot_be_is_refused(spec):
    with pytest.raises(run.Stop):
        run.pick(spec, 5)


def test_ids_that_differ_in_case_get_folders_windows_can_tell_apart():
    a, b, c = run.hid_for("atsumaru", "aB"), run.hid_for("atsumaru", "Ab"), run.hid_for("atsumaru", "ab")
    assert len({x.lower() for x in (a, b, c)}) == 3 and json.dumps(a)
