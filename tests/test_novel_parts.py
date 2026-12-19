"""The small parts of the prose engine: matching a fresh chapter list with the known
one, chapters waiting on disk, the locks, and how --chapters is read.
"""
from __future__ import annotations

import json
import random
import subprocess
import sys

import pytest

from novels import identity, locks, run
from novels import text as T
from novels.pending import Pending


def p(text, kind="", marks=()):
    return ["p", kind, text, [list(m) for m in marks]]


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
