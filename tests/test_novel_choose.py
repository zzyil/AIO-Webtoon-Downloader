"""novels/choose.py: what a typed --chapters means. The lists are made up after real ones:
a count that starts again in every volume or part, one from chapter 0, gaps, interludes."""
from __future__ import annotations

import pytest

from novels.choose import Unclear, choose, number, tokens


def rows(*labels, volumes=False):
    return [{"label": n, "volume": n if volumes else ""} for n in labels]


PLAIN = rows(*(f"Chapter {n}" for n in range(1, 6)))
ZERO = rows("Chapter 0", "Chapter 1: Lamp", "Chapter 2", "Interlude", "Chapter 3", "Chapter 3.5", "Chapter 4", "Epilogue")
AGAIN = rows("Volume 1 Prologue", "Volume 1 Chapter 1", "Volume 1 Chapter 2", "Volume 2 Chapter 1", "Volume 2 Chapter 2", "Volume 2 Chapter 3")
BOOKWORM = rows("Part 4: Founder of the Committee Volume 6", "Part 4: Founder of the Committee Volume 7", "Part 5: Avatar of a Goddess Volume 6", volumes=True)
CLASSROOM = rows("Volume 5", "Volume 6", "Year 2 Volume 5", "Year 2 Volume 6", volumes=True)
GAPS = rows("Volume 2: Run", "Volume 4.5", "Volume 6: Dusk", "Alter.1: The Reaper", "Volume 7", volumes=True)


@pytest.mark.parametrize("listed, spec, want", [
    (PLAIN, "all", [0, 1, 2, 3, 4]), (PLAIN, "", [0, 1, 2, 3, 4]), (PLAIN, "2", [1]), (PLAIN, "2-3, 5", [1, 2, 4]),
    (PLAIN, "4-", [3, 4]), (PLAIN, "-2", [3, 4]), (PLAIN, "1-99", [0, 1, 2, 3, 4]), (PLAIN, "0", []), (PLAIN, "9", []),
    (PLAIN, "3-2", []), (PLAIN, "-0", []), (PLAIN, "1.0 - 2.0", [0, 1]), (PLAIN, "9-", []),
    (ZERO, "0", [0]), (ZERO, "3", [4]), (ZERO, "3.5", [5]),
    (ZERO, "2-3", [2, 3, 4]),                # what stands between comes along
    (ZERO, "1-2", [1, 2]), (ZERO, "4", [6]), (ZERO, "3-", [4, 5, 6, 7]), (ZERO, "1-4", [1, 2, 3, 4, 5, 6]),
    (ZERO, "interlude", [3]), (ZERO, "ch. 1", [1]), (ZERO, "LAMP", [1]), (ZERO, "interlude - chapter 4", [3, 4, 5, 6]),
    (ZERO, "interlude -", [3, 4, 5, 6, 7]),
    (AGAIN, "3", [5]), (AGAIN, "vol 1 ch 2", [2]), (AGAIN, "volume 2 chapter 1 - 3", [3, 4, 5]), (AGAIN, "volume 2 chapter 2-", [4, 5]),
    (BOOKWORM, "7", [1]), (BOOKWORM, "part 5 volume 6", [2]), (BOOKWORM, "Part 4 Vol. 06", [0]), (BOOKWORM, "avatar of a goddess", [2]),
    (CLASSROOM, "volume 6", [1]), (CLASSROOM, "year 2 volume 6", [3]), (CLASSROOM, "volume 5 - volume 6", [0, 1]),
    (GAPS, "6", [2]), (GAPS, "1-4", [0]), (GAPS, "4.5,7-", [1, 4]), (GAPS, "6-7", [2, 3, 4]), (GAPS, "volume 6", [2]), (GAPS, "alter 1", [3]),
    (rows("So, a Lamp", "So, What?"), "so, what?", [1]), (rows("Chapter 1 -First part-", "Chapter 2"), "chapter 1 -first part-", [0]),
])
def test_what_is_chosen(listed, spec, want):
    assert choose(spec, listed)[0] == want


@pytest.mark.parametrize("listed, spec, says", [
    (AGAIN, "1", ["Volume 1 Chapter 1", "Volume 2 Chapter 1"]), (AGAIN, "1-3", ["Volume 1 Chapter 1", "in \"1-3\""]),
    (AGAIN, "volume 1", ["Volume 1 Prologue", "Volume 1 Chapter 2"]), (AGAIN, "chapter 2", ["Volume 1 Chapter 2", "Volume 2 Chapter 2"]),
    (BOOKWORM, "6", ["Founder", "Avatar", "volumes"]), (CLASSROOM, "6", ["Year 2 Volume 6"]),
    (rows("First Blood", "3000 Years Later"), "3", ["no numbers"]), (PLAIN, "chapter 9", ["called \"chapter 9\""]), (PLAIN, "1-2-3", ["cannot be read"]),
    (CLASSROOM, "year 2 volume 6 - volume 5", ["before"]), (rows("Interlude", "Interlude"), "interlude", ["choose in the app"]),
    (rows(*(f"Volume {n} Chapter 1" for n in range(30))), "1", ["and 20 more"]),
])
def test_what_fits_several_or_none_is_never_guessed(listed, spec, says):
    with pytest.raises(Unclear) as e:
        choose(spec, listed)
    assert all(x in str(e.value) for x in says), e.value


def test_what_the_site_lacks_is_told():
    assert choose("2, 9, 12-14", PLAIN) == ([1], ["9", "12-14"])


@pytest.mark.parametrize("name, n", [
    ("Chapter 12: 3 Lamps", 12), ("Volume 2 Chapter 3 \u2014 Ready", 3), ("Vol 1 Chapter 1.0: Welcome", 1), ("12. The Lamp", 12), ("12", 12),
    ("3000 Years Later", None), ("Volume 24 epilogue", None), ("Prologue", None), ("\uff23hapter 7", 7)])
def test_the_number_in_a_chapters_name(name, n):
    assert number({"label": name, "volume": ""}) == n


def test_names_are_compared_without_spelling():
    assert tokens("Vol. 06: Academy\u2019s So-Called") == tokens("volume 6 academys so called")
