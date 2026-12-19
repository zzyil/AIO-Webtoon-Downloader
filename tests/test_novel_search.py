"""novels/search.py: the order of the results and the reading of sample chapters. The
deadline over all sites and the kinds of errors are in tests/test_novel_sites.py. Titles,
counts and places are those of real answers."""
from __future__ import annotations

import json
import sys
import threading

import pytest

from novels import search as S
from novels.search import Hit, search
from novels.sources import LIGHT, BadBody, Check, Edition, Empty, Gone, Locked, Page, Series, Source, SourceError
from tests.test_volume_pipeline import aio  # noqa: F401 - fixture

RICH = frozenset({"italics", "pictures", "count"})


class Site(Source):
    """`books`: title -> the texts of its chapters: a Page, or what reading raises."""

    def __init__(self, site, *hits, keeps=RICH, books=None, form="web_novel", volume="", locked=(), ai=False, before=None):
        self.site, self.hits, self.keeps, self.books = site, hits, frozenset(keeps), books or {}
        self.form, self.volume, self.locked, self.ai, self.before, self.asked, self.busy = form, volume, locked, ai, before, [], False

    def search(self, query, net):
        return list(self.hits)

    def _ask(self, what):
        assert not self.busy, "one request at a time"
        self.busy = True
        self.asked.append(what)
        if self.before:
            self.before(what)
        self.busy = False

    def series(self, url, net):
        self._ask("series " + url)
        return Series(url, url, url, form=self.form, editions=[Edition("", "", len(self.books.get(url, ())), ai=self.ai)])

    def units(self, series, edition, net):
        self._ask("units")
        return [{"sid": str(n), "label": f"Chapter {n}", "volume": self.volume, "state": "locked" if n in self.locked else "open"}
                for n, _t in enumerate(self.books[series.id], 1)]

    def text(self, series, row, net):
        self._ask("text " + row["sid"])
        got = self.books[series.id][int(row["sid"]) - 1]
        if isinstance(got, Exception):
            raise got
        return got


def hit(site, title, count=10, **kw):
    return Hit(site, title, title, count=count, **kw)


def look(query, *sites):
    hits, errors = search(query, [(s, None) for s in sites], 5)
    assert errors == []
    return hits


def rows(hits):
    out = {}
    for h in hits:
        out.setdefault(h["story"], []).append((h["site"], h["title"]))
    assert [n for n, _h in out.items()] == sorted(out) and [h["story"] for h in hits] == sorted(h["story"] for h in hits)
    return list(out.values())


# -- fit ------------------------------------------------------------------------------------

@pytest.mark.parametrize("query, title, alts, fit", [
    ("overlord", "Overlord (LN)", [], 5),
    ("The Apothecary Diaries", "Apothecary Diaries", [], 5),
    ("so im a spider so what", "So I\u2019m a Spider, So What?", [], 5),
    ("Overlord, Vol. 4", "Overlord", [], 5),
    ("overlord (wn)", "Overlord (WN)", [], 5),
    ("overlord (wn)", "Overlord (LN)", [], 4),
    ("warlock of the magus world", "Warlock of The Magus World (FanFiction)", [], 4),
    ("mushoku tensei", "Mushoku Tensei: Jobless Reincarnation", [], 4),
    ("overlord", "MTL-overlord the summoner of miracles", ["Overlord"], 4),
    ("overlord", "Harem Overlord", [], 3),
    ("overlord", "Some Other Tale", ["Overlord"], 3),
    ("\u60aa\u5f79\u4ee4\u5b22", "\u4e59\u5973\u30b2\u30fc\u30e0\u306e\u60aa\u5f79\u4ee4\u5b22", [], 3),
    ("so i'm a spider, so what?", "I'm A Spider, So What? (WN)", [], 2),
    ("omniscent reader", "Omniscient Reader", [], 2),
    ("overlord", "Overload", [], 0),
])
def test_how_well_a_title_fits(query, title, alts, fit):
    assert S._fit(query, hit("a", title, alt_titles=alts)) == fit


def test_a_title_among_a_sites_first_two_stays_in_sight():
    """The site may know a name it does not send: this query's second hit is the same
    story under its Japanese name."""
    names = ["I'm A Spider, So What? (WN)", "Kumo Desu ga, Nani ka?", "So I'm A Villain, So What?", "Reverend Ecstasy", "B", "C"]
    hits = look("So I'm a Spider, So What?", Site("a", *(hit("a", n) for n in names)))
    assert [(h["title"], h["fit"]) for h in hits] == [(names[0], 2), (names[1], 1), (names[2], 0), (names[3], 0), (names[4], 0)]


def test_one_site_cannot_flood_the_results():
    flood = [hit("a", "Harem Overlord"), hit("a", "Omnipotent Overlord"), *(hit("a", f"Overlord {n}") for n in range(40)), hit("a", "Overlord")]
    hits = look("overlord", Site("a", *flood), Site("b", hit("b", "Overlord")))
    assert len([h for h in hits if h["site"] == "a"]) == S.PER_SITE
    assert rows(hits)[0] == [("a", "Overlord"), ("b", "Overlord")]
    assert {"Harem Overlord", "Omnipotent Overlord"} < {h["title"] for h in hits}


# -- rows -----------------------------------------------------------------------------------

def test_a_row_is_one_story_in_one_version():
    a = Site("a", hit("a", "Overlord (Light Novel)", 173), hit("a", "MTL-overlord the summoner of miracles", 108, ai=True, alt_titles=["Overlord"]),
             hit("a", "Overlord (WN)", 125), hit("a", "Overlord (FanFiction)", 490))
    b = Site("b", hit("b", "Overlord", 16, form=LIGHT), hit("b", "OVERLORD", 181), keeps=())
    assert rows(look("overlord", a, b)) == [
        [("a", "Overlord (Light Novel)"), ("b", "Overlord")],  # whole volumes are the light novel
        [("b", "OVERLORD")], [("a", "Overlord (WN)")], [("a", "Overlord (FanFiction)")],
        [("a", "MTL-overlord the summoner of miracles")]]


def test_rows_come_by_fit_and_then_by_how_many_sites_have_them():
    a = Site("a", hit("a", "Re:Zero All Sins"), hit("a", "Re:Zero Duo"), hit("a", "Re:Zero", ai=True), hit("a", "Guts x Re:Zero"))
    b = Site("b", hit("b", "Re:Zero Duo"))
    assert [r[0][1] for r in rows(look("re:zero", a, b))] == ["Re:Zero", "Re:Zero Duo", "Re:Zero All Sins", "Guts x Re:Zero"]
    a = Site("a", hit("a", "Tale: One", ai=True), hit("a", "Tale: Two"))
    assert [r[0][1] for r in rows(look("tale", a))] == ["Tale: Two", "Tale: One"]


@pytest.mark.parametrize("forms", [("unknown", LIGHT), (LIGHT, "unknown")])
def test_whole_volumes_rank_like_chapters(forms):
    a = Site("a", *(hit("a", f"Tale: {n}", form=f) for n, f in zip(("One", "Two"), forms)))
    assert [r[0][1] for r in rows(look("tale", a))] == ["Tale: One", "Tale: Two"]
    b = Site("b", hit("b", "Tale: Two", form=forms[1]))
    assert [r[0][1] for r in rows(look("tale", a, b))] == ["Tale: Two", "Tale: One"]


@pytest.mark.parametrize("plain, first", [(1000, "rich"), (1110, "rich"), (1112, "plain"), (2000, "plain")])
def test_formatting_wins_until_a_tenth_of_the_chapters_is_missing(plain, first):
    hits = look("t", Site("plain", hit("plain", "T", plain), keeps=()), Site("rich", hit("rich", "T", 1000)))
    assert [(h["site"], h["suggested"]) for h in hits] == [(first, True), ({"plain": "rich", "rich": "plain"}[first], False)]


def test_locked_chapters_do_not_count():
    hits = look("t", Site("a", hit("a", "T", 738, locked=700)), Site("b", hit("b", "T", 100)))
    assert [h["site"] for h in hits] == ["b", "a"]
    assert (hits[0]["why"], hits[1]["lacks"]) == (["most chapters", "keeps italics and pictures"], ["700 locked"])
    (only,) = look("t", Site("a", hit("a", "T", 7, locked=7)))
    assert not only["suggested"]


def test_a_machine_translation_is_below_everything():
    hits = look("t", Site("ai", hit("ai", "MTL-T", 2397, ai=True)), Site("plain", hit("plain", "T", 3), keeps=()),
                Site("odd", hit("odd", "T", None), keeps=()))
    assert [(h["site"], h["suggested"]) for h in hits] == [("plain", True), ("odd", False), ("ai", False)]
    assert "most chapters" not in hits[2]["why"] and hits[0]["story"] == hits[2]["story"]


def test_volumes_are_not_measured_against_chapters():
    hits = look("overlord", Site("a", hit("a", "Overlord (LN)", 173), hit("a", "Overlord [LN]", 137), keeps={"italics"}),
                Site("b", hit("b", "Overlord", 16, form=LIGHT)))
    assert [h["count"] for h in hits] == [16, 173, 137]
    assert [h["why"] for h in hits] == [["keeps italics and pictures"], ["most chapters", "keeps italics"], ["keeps italics"]]
    assert hits[1]["lacks"] == ["no pictures"]


# -- sample chapters ------------------------------------------------------------------------

def page(stated=1000, counted=1000):
    return Page([["p", "", "x", []]], stated=stated, counted=counted)


def book(site, texts, **kw):
    return Site(site, hit(site, "T", len(texts)), books={"T": texts}, **kw)


@pytest.fixture
def clock(monkeypatch):
    """Time that passes only when a test says so."""
    at = [100.0]
    monkeypatch.setattr(S, "_now", lambda: at[0])
    return at


def test_the_first_middle_and_last_open_chapter_are_read(clock):
    a = book("a", [page()] * 3 + [page(counted=960)] + [page()] * 5, locked=(1, 9))
    b = book("b", [page(), page(counted=995)])
    hits = {h["site"]: h["probe"] for h in look("t", a, b)}
    assert a.asked == ["series T", "units", "text 2", "text 5", "text 8"]
    assert b.asked == ["series T", "units", "text 1", "text 2"]
    assert hits == {"a": {"sampled": 3, "missing": 0.0, "checkable": True}, "b": {"sampled": 2, "missing": 0.0, "checkable": True}}


def test_the_worst_chapter_is_what_is_said(clock):
    (h,) = look("t", book("a", [page(), page(counted=960), page(counted=900)]))
    assert h["probe"] == {"sampled": 3, "missing": 0.1, "checkable": True}


def test_a_source_that_leaves_the_counting_to_its_caller_is_checked_too(clock):
    (h,) = look("t", book("a", [Page([["p", "", "w " * 90, []]], stated=100)]))
    assert h["probe"] == {"sampled": 1, "missing": 0.1, "checkable": True}


def test_a_site_without_word_counts_is_not_asked(clock):
    a = book("a", [page()] * 3, keeps={"italics"})
    assert look("t", a)[0]["probe"] == {"sampled": 0, "missing": None, "checkable": False} and a.asked == []
    b = book("b", [[["p", "", "x", []]], page(stated=None, counted=5)])  # it says it has them, and then has not
    assert look("t", b)[0]["probe"] == {"sampled": 2, "missing": None, "checkable": False}


def test_what_is_not_read_for_a_sample(clock):
    """Machine translations, whole volumes however they show, other titles, and all but
    the first two rows; a flood of equal entries costs PROBE_PER_SITE of them."""
    a = Site("a", hit("a", "T (WN)"), hit("a", "T"), hit("a", "T (LN)"), hit("a", "MTL-T", ai=True), hit("a", "T: More"),
             books={t: [page()] for t in ("T", "T (WN)", "T (LN)", "MTL-T", "T: More")})
    hits = look("t", a)
    assert {x for x in a.asked if x.startswith("series")} == {"series T (WN)", "series T"}
    assert [h["title"] for h in hits if h["probe"]] == ["T (WN)", "T"]
    for volumes in (Site("a", hit("a", "T", form=LIGHT), books={"T": [page()]}), book("a", [page()], form=LIGHT), book("a", [page()], ai=True)):
        assert look("t", volumes)[0]["probe"] is None and not any(x.startswith("text") for x in volumes.asked)
    rows_of_volumes = book("a", [page()], volume="Volume 1")
    assert look("t", rows_of_volumes)[0]["probe"]["sampled"] == 0 and rows_of_volumes.asked == ["series T", "units"]
    many = Site("a", *(hit("a", "T", n) for n in range(1, 9)), books={"T": [page()]})
    look("t", many)
    assert many.asked.count("series T") == S.PROBE_PER_SITE


@pytest.mark.parametrize("raised, texts", [
    (BadBody("x"), 3), (Gone("x"), 3), (Locked("x"), 3), (Empty("x"), 3),  # about that chapter
    (SourceError("busy"), 1), (Check("x"), 1), (KeyError("x"), 1)])        # about the site: it is left alone
def test_a_site_that_fails_costs_only_its_own_sample(clock, raised, texts):
    a, b = book("a", [raised, page(), page()]), book("b", [page()])
    probes = {h["site"]: h["probe"] for h in look("t", a, b)}
    assert probes == {"a": {"sampled": texts - 1, "missing": 0.0 if texts > 1 else None, "checkable": True},
                      "b": {"sampled": 1, "missing": 0.0, "checkable": True}}
    assert len([x for x in a.asked if x.startswith("text")]) == texts


@pytest.mark.parametrize("slow, asked, sampled", [("series T", 1, 0), ("units", 2, 0), ("text 1", 3, 1)])
def test_no_request_is_made_once_the_time_is_up(clock, slow, asked, sampled):
    def before(what):
        if what == slow:
            clock[0] += S.PROBE_SECONDS
    a = book("a", [page()] * 3, before=before)
    (h,) = look("t", a)
    assert len(a.asked) == asked and h["probe"]["sampled"] == sampled and h["probe"]["checkable"]


def test_a_site_that_hangs_does_not_hold_up_the_results(monkeypatch):
    monkeypatch.setattr(S, "PROBE_SECONDS", 0.2)
    hang, done = threading.Event(), threading.Event()

    def before(what):
        if what == "text 2":
            hang.wait(20)
            done.set()
    a, b = book("a", [page()] * 3, before=before), book("b", [page()] * 3)
    hits = {h["site"]: h["probe"] for h in look("t", a, b)}
    assert not done.is_set() and (hits["a"]["sampled"], hits["b"]["sampled"]) == (1, 3)
    hang.set()


def test_sites_are_read_at_once():
    both = threading.Barrier(2, timeout=10)
    a, b = (book(x, [page()], before=lambda what: what == "units" and both.wait()) for x in "ab")
    assert [h["probe"]["sampled"] for h in look("t", a, b)] == [1, 1]


def test_a_search_for_comics_reads_no_novel(aio, monkeypatch, capsys):  # noqa: F811
    import aio_search_cli

    def no(*a, **k):
        raise AssertionError("novels were searched")
    monkeypatch.setattr(S, "search", no)
    monkeypatch.setattr(aio_search_cli, "_search_novels", no)
    monkeypatch.setattr(aio_search_cli, "search_all", lambda *a, **k: [])
    monkeypatch.setattr(sys, "argv", ["aio-dl.py", "--search", "x", "--search-json"])
    aio.main()
    data = json.loads(capsys.readouterr().out)
    assert data["candidates"] == [] and "novels" not in data
