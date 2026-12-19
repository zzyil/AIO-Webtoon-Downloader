"""MangaKatana: opening chapters numbered by ordinal ("0.1".."0.9", "0.10"..)
get numbers that differ as floats (sites/mangakatana.py _renumber_openers).
"""

import importlib
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup

from sites.mangakatana import MangaKatanaSiteHandler
from sites.mangapill import MangaPillSiteHandler

aio = importlib.import_module("aio-dl")

# Berserk as the site lists it, newest first (2026-12): 16 openers, then 1 up.
BERSERK = ["2", "1", *(f"0.{n}" for n in range(16, 0, -1))]


def _chapters(labels):
    rows = "".join(
        f'<tr><td><div class="chapter"><a href="https://mangakatana.com/manga/b.1/c{x}">'
        f"Chapter {x}: T</a></div></td></tr>" for x in labels)
    soup = BeautifulSoup(f"<table>{rows}</table>", "html.parser")
    return MangaKatanaSiteHandler().get_chapters(SimpleNamespace(soup=soup), None, "en", None)


def _labels(labels):
    return [c["chap"] for c in _chapters(labels)]


def test_berserk_openers_become_hundredths_and_keep_their_pages():
    chapters = _chapters(BERSERK)
    got = {c["url"].rsplit("/c", 1)[1]: c["chap"] for c in chapters}
    assert got == {"2": "2", "1": "1", **{f"0.{n}": f"{n / 100:g}" for n in range(1, 17)}}
    for raw, ch in zip(BERSERK, chapters):
        assert ch["title"] == f"Chapter {raw}: T"
        assert ch["hid"] == ch["url"] == f"https://mangakatana.com/manga/b.1/c{raw}"


def test_berserk_labels_are_unique_in_the_ledger_and_for_chapters():
    labels = _labels(BERSERK)
    assert len({float(x) for x in labels}) == len(labels)
    assert [aio._chap_label_str(x) for x in labels] == labels
    assert len(aio._run_claimed_chapter_labels(labels, [])) == len(labels)
    # One failed opener costs only itself.
    claimed = aio._run_claimed_chapter_labels(labels, [{"chap": "0.1"}])
    assert set(labels) - set(claimed) == {"0.1"}
    assert [x for x in labels if aio.is_chapter_wanted(float(x), "0.1")] == ["0.1"]


def test_berserk_openers_carry_the_numbers_mangapill_gives_them():
    pill = [{"chap": str(n), "title": f"Chapter {n}"} for n in range(1, 17)]
    pill += [{"chap": str(n), "title": f"Group 2 Chapter {n}"} for n in range(1, 21)]
    MangaPillSiteHandler()._separate_restarted_groups(pill)
    want = {c["chap"] for c in pill if float(c["chap"]) < 1}
    assert {x for x in _labels(BERSERK) if float(x) < 1} == want


@pytest.mark.parametrize("labels, want", [
    (["1", "0.5"], ["1", "0.5"]),                                  # a real half chapter
    (["0.3", "0.2", "0.1", "0"], ["0.3", "0.2", "0.1", "0"]),      # no clash, no proof
    (["0.1", "0.1"], ["0.1", "0.1"]),                              # one label twice
    (["0.0", "0"], ["0.0", "0"]),                                  # equal, not ordinals
    (["1.10", "1.1"], ["1.10", "1.1"]),                            # 1 and up untouched
    (["0.100", "0.10", "0.1"], ["0.100", "0.10", "0.1"]),          # ordinal 100: would be 1
    (["0.10", "0.1", "0.01"], ["0.10", "0.1", "0.01"]),            # 0.01 is taken
    (["0.10", "0.1", "0"], ["0.1", "0.01", "0"]),                  # a 0 stays 0
    (["0.10", "0.1", "0.1"], ["0.1", "0.01", "0.01"]),             # versions stay together
])
def test_other_listings(labels, want):
    assert _labels(labels) == want
