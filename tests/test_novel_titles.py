"""novels/titles.py on the titles the sites really have (novelarchive.st, novelbuddy.me,
atsu.moe, lightnovel.to)."""
from __future__ import annotations

import pytest

from novels.titles import fold_title, volume_of

_KONO = "konosuba gods blessing on this wonderful world"
_MUSHOKU = "mushoku tensei jobless reincarnation"
_REZERO = "re zero starting life in another world"
_BOOKWORM = "ascendance of a bookworm"


@pytest.mark.parametrize("title, key, arc, number, subtitle", [
    ("Overlord, Vol. 4: The Lizardman Heroes", "overlord", 1, 4, "The Lizardman Heroes"),
    ("Overlord, Vol. 12: The Paladin of the Sacred Kingdom Part I", "overlord", 1, 12, "The Paladin of the Sacred Kingdom Part I"),
    ("Classroom of the Elite Vol. 4", "classroom of the elite", 1, 4, ""),
    ("Classroom of the Elite Vol. 11.5", "classroom of the elite", 1, 11.5, ""),
    ("Classroom of the Elite: Year 2 Vol. 4.5", "classroom of the elite", 2, 4.5, ""),
    ("Classroom of the Elite Year 2 Vol. 3", "classroom of the elite", 2, 3, ""),
    ("Mushoku Tensei: Jobless Reincarnation (Light Novel) Vol. 4", _MUSHOKU, 1, 4, ""),
    ("Mushoku Tensei: Jobless Reincarnation Vol. 26", _MUSHOKU, 1, 26, ""),
    ("The Rising of the Shield Hero, Volume 2", "the rising of the shield hero", 1, 2, ""),
    ("The Rising of the Shield Hero Volume 20", "the rising of the shield hero", 1, 20, ""),
    ("The Rising of the Shield Hero Vol 07", "the rising of the shield hero", 1, 7, ""),
    ("The Apothecary Diaries: Volume 01", "the apothecary diaries", 1, 1, ""),
    ("Konosuba: God\u2019s Blessing on This Wonderful World!, Vol. 2 (light novel)", _KONO, 1, 2, ""),
    ("Konosuba: God's Blessing on This Wonderful World!, Vol. 3", _KONO, 1, 3, ""),
    ("Konosuba: God\u2019s Blessing on This Wonderful World!, Vol. 7: 110-Million Bride", _KONO, 1, 7, "110-Million Bride"),
    ("Re:ZERO -Starting Life in Another World-, Vol. 5", _REZERO, 1, 5, ""),
    ("Re:ZERO: -Starting Life in Another World-, Vol. 04", _REZERO, 1, 4, ""),
    ("86\u2014EIGHTY-SIX, Vol. 10: Fragmental Neoteny", "86 eighty six", 1, 10, "Fragmental Neoteny"),
    ("So I\u2019m a Spider, So What?, Vol. 1", "so im a spider so what", 1, 1, ""),
    ("Ascendance of a Bookworm: Part 5 Avatar of a Goddess Volume 6", _BOOKWORM, 5, 6, ""),
    ("Ascendance of a Bookworm Part 5 Avatar of a Goddess Volume 11", _BOOKWORM, 5, 11, ""),
    ("Ascendance of a Bookworm: Part 4 Founder of the Royal Academy\u2019s So-Called Library Committee Volume 9", _BOOKWORM, 4, 9, ""),
    ("A Tale: Part II, Vol. 3", "a tale", 2, 3, ""),
    ("A Tale - Vol. 3 - The End", "a tale", 1, 3, "The End"),
    ("\uff21 Tale\u3000\uff36ol\uff0e\uff14", "a tale", 1, 4, ""),
])
def test_a_volume_and_its_series(title, key, arc, number, subtitle):
    v = volume_of(title)
    assert (v.key, v.arc[0], v.number, v.subtitle, v.extra) == (key, arc, number, subtitle, "")
    assert fold_title(v.story) == key


def test_the_names_for_people():
    v = volume_of("Ascendance of a Bookworm: Part 5 Avatar of a Goddess Volume 6")
    assert (v.story, v.arc) == ("Ascendance of a Bookworm", (5, "Part 5"))
    assert volume_of("Classroom of the Elite: Year 2 Vol. 2").arc == (2, "Year 2")
    assert volume_of("Re:ZERO -Starting Life in Another World-, Vol. 5")[1:3] == ("Re:ZERO -Starting Life in Another World-", (1, ""))
    assert volume_of("So I'm a Spider, So What?, Vol. 8").story == "So I'm a Spider, So What?"


@pytest.mark.parametrize("title, key", [
    ("Re:ZERO -Starting Life in Another World- Ex, Vol. 1: The Dream of the Lion King", _REZERO + " ex"),
    ("Re:ZERO -Starting Life in Another World- Short Story Collection, Vol. 1", _REZERO + " short story collection"),
    ("86\u2014EIGHTY-SIX: Alter, Vol. 1: The Reaper\u2019s Occasional Adolescence", "86 eighty six alter"),
    ("Ascendance of a Bookworm: Official Fanbook Volume 5", _BOOKWORM + " official fanbook"),
    ("Konosuba: An Explosion on This Wonderful World! Bonus Story, Vol. 1", "konosuba an explosion on this wonderful world bonus story"),
    ("Konosuba: Another Chapter of God\u2019s Blessing on this Wonderful World! (Volume 1)",
     "konosuba another chapter of gods blessing on this wonderful world"),
    ("Wolf & Parchment: New Theory Spice & Wolf, Vol. 1", "wolf parchment new theory spice wolf"),
    ("Mushoku Tensei: Redundant Reincarnation Vol. 2 BOOKWALKER Exclusive Short Stories",
     "mushoku tensei redundant reincarnation bookwalker exclusive short stories"),
    ("A Tale: Year 2 Short Stories Vol. 1", "a tale year 2 short stories"),
    ("A Tale Fanfiction Vol. 1", "a tale (fan)"),
    ("The Best Part I Ever Had, Vol. 2", "the best part i ever had"),
])
def test_a_side_book_is_its_own_story(title, key):
    v = volume_of(title)
    assert v.key == key == fold_title(v.story) and v.arc == (1, "")


@pytest.mark.parametrize("title", [
    "Konosuba God's Blessing On This Wonderful World! (Light Novel Vol 1-17)", "A Tale Vol. 1 ~ 3", "A Tale Volumes 1 to 3",
    "Ascendance of a Bookworm: Fanbook 4", "Overlord Hyperion Slayer [Book 2]", "Classroom Of The Elite Year 2", "Overlord",
    "Volume 3", "Vol. 3: The End", "(Volume)", "Revolver 3", "",
])
def test_what_names_no_single_volume(title):
    assert volume_of(title) is None


@pytest.mark.parametrize("folded, titles", [
    ("overlord", ["Overlord", "OVERLORD ", "MTL-Overlord", "MTL - Overlord", "\uff2fverlord\u200b"]),
    ("overlord (ln)", ["Overlord (LN)", "Overlord (Light Novel)", "Overlord [Ln]", "Overlord (Volume)", "overlord light novel"]),
    ("overlord (wn)", ["Overlord (WN)", "Overlord (Wn)", "Overlord (Web Novel KR)", "overlord web novel"]),
    ("warlock of the magus world (fan)", ["Warlock of The Magus World (FanFiction)", "Warlock of The Magus World Fan Fiction"]),
    ("the rising of the shield hero after story (fan)", ["The Rising of the Shield Hero : After-Story (FANMADE)"]),
    ("omniscient readers viewpoint", ["Omniscient Reader\u2019s Viewpoint", "Omniscient Reader's Viewpoint"]),
    ("overlord flower interstellar", ["Overlord Flower [Interstellar]", "MTL-Overlord Flower [Interstellar]"]),
    ("light novel", ["Light Novel"]),
    ("\u6b4c", ["\u6b4c"]), ("???", ["???"]), ("!!", ["!!"]), ("", [""]),
])
def test_titles_that_are_equal(folded, titles):
    assert [fold_title(t) for t in titles] == [folded] * len(titles)
