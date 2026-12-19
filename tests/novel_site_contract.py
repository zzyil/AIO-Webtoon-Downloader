"""What every novel source must hold to, as a class to inherit, all offline.

A site's test file (tests/test_novel_<site>.py) declares what its recorded site says and
what must come of it; the tests here do the rest, ending with a whole download and an
update through the real main(), make_request and handler. An example: tests/test_novel_atsu.py.

    class TestSite(NovelSiteContract):
        site = "name"                     # its row in novels/sources/registry.py
        ...
        def reply(self, url): return Answer(...)
"""
from __future__ import annotations

import importlib
import json
import re
import sys
import time
import zipfile
from collections import Counter
from typing import Any, Dict, Optional, Tuple

import pytest
import requests

import sites
from novels import clean, locks
from novels import text as T
from novels.run import hid_for
from novels.search import Hit
from novels.sources import Net, Page, SourceError, best_edition
from novels.sources.registry import BY_NAME, canonical, is_novel_link


class Answer:
    """A response as the run's session gives it. `body`: text, bytes, or JSON's data."""
    encoding = "utf-8"
    reason = ""

    def __init__(self, body: Any = "", status: int = 200, kind: str = "") -> None:
        self.status_code = status
        self.content = body if isinstance(body, bytes) else (body if isinstance(body, str) else json.dumps(body)).encode()
        self.headers = {"content-type": kind or ("application/json" if isinstance(body, (dict, list)) else "text/html; charset=utf-8")}

    @property
    def text(self) -> str:
        return self.content.decode(errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


def letters(texts) -> Counter:
    """Every sign but white space and the invisible ones, which the cleaner takes out
    unrecorded. Words cannot be compared: a mark glued to a word makes one of two."""
    return Counter(re.sub("[\\s\u200b-\u200d\ufeff]+", "", "".join(texts)))


class Session:
    """In place of create_http_session's."""

    def __init__(self, reply) -> None:
        self.headers, self.cookies, self.asked, self._reply = {}, requests.cookies.RequestsCookieJar(), [], reply

    def request(self, method, url, **kw):
        return self.get(url, **kw)

    def get(self, url, params=None, **_kw):
        url = requests.Request("GET", url, params=params).prepare().url
        self.asked.append(url)
        return self._reply(url)


class NovelSiteContract:
    site: str
    links: Dict[str, str]              # link -> series id; the first is the one that gets downloaded
    foreign: Tuple[str, ...] = ()      # links on the site that lead to no novel
    labels: Tuple[str, ...]            # the list of the first link's best edition, in order
    locked: Tuple[str, ...] = ()       # of these, the ones the site keeps shut
    texts: Dict[str, Tuple[str, str, int]]  # sid -> (first line, last line, words) as the site sends it, before cleaning
    failures: Dict[str, type]          # sid -> what a text that is none raises
    query: str
    hits: Tuple[Tuple[str, Optional[int], bool], ...]  # (title, count, ai) that `query` finds
    nothing: str = "no such novel"     # a query the site answers with "found nothing"
    added: str                         # the label of the chapter the list has more once `grown` is set
    grown = False

    def reply(self, url: str) -> Answer:
        """What the site says to a request, pictures and covers too."""
        raise NotImplementedError

    def is_text(self, url: str) -> bool:
        """The request is for a chapter's text."""
        raise NotImplementedError

    # -- helpers --
    @pytest.fixture(autouse=True)
    def _quick(self, monkeypatch):
        monkeypatch.setattr(time, "sleep", lambda s: None)

    @property
    def source(self):
        return BY_NAME[self.site].source()

    def net(self, reply=None) -> Net:
        def request(url, headers=None):
            r = (reply or self.reply)(url)
            if r.status_code >= 500:
                r.raise_for_status()
            return r
        return Net(request)

    def read(self):
        """(source, series, best edition, rows) of the first link."""
        src, net = self.source, self.net()
        s = src.series(canonical(next(iter(self.links))), net)
        e = best_edition(s.editions)
        return src, s, e, src.units(s, e.id, net)

    # -- links --
    def test_the_site_is_offered(self):
        src = self.source
        assert src.built and src.site == self.site
        assert src.keeps <= {"italics", "pictures", "count"}
        assert self.site in [h.name for h, _s in sites.novel_sources()]

    def test_every_form_of_link_leads_to_its_series(self):
        for link, want in self.links.items():
            assert is_novel_link(link) and sites.get_handler_for_url(link).name == self.site, link
            s = self.source.series(canonical(link), self.net())
            assert s.id == want, link
            assert re.fullmatch(r"[\w-]+", s.id, re.ASCII), "it goes into folder names"
            assert canonical(s.url) == s.url, "on today's host"
            assert self.source.series(s.url, self.net()).id == want, "the stored link leads back"

    def test_a_link_to_something_else_is_refused(self):
        for link in self.foreign:
            with pytest.raises(SourceError):
                self.source.series(canonical(link), self.net())

    # -- the list --
    def test_the_list(self):
        _src, s, e, rows = self.read()
        assert s.title and s.title == s.title.strip()
        assert [r["label"] for r in rows] == list(self.labels)
        assert [r["label"] for r in rows if r["state"] == "locked"] == list(self.locked)
        for r in rows:
            assert set(r) == {"sid", "label", "volume", "state"} and all(isinstance(v, str) for v in r.values()), r
            assert r["sid"] and r["label"] and r["state"] in ("open", "locked"), r
        assert len({r["sid"] for r in rows}) == len(rows)
        assert len({x.id for x in s.editions}) == len(s.editions)
        assert (e.count, e.locked) == (len(rows), len(self.locked))

    def test_what_the_list_says_beyond_its_rows(self):
        src, s, e, rows = self.read()
        facts = src.facts(s, e.id)
        assert set(facts) <= {"positional", "parts"}
        assert set(facts.get("parts", ())) <= {r["sid"] for r in rows if r["volume"]}
        assert all(isinstance(n, int) and n > 0 for n in facts.get("parts", {}).values())

    # -- texts --
    def test_texts_are_whole_and_lose_only_what_is_on_record(self):
        src, s, _e, rows = self.read()
        label = {r["sid"]: r["label"] for r in rows}
        assert self.texts
        for sid, (first, last, words) in self.texts.items():
            row = next((r for r in rows if r["sid"] == sid), {"sid": sid, "label": "", "volume": "", "state": "open"})
            page = src.text(s, row, self.net())
            page = page if isinstance(page, Page) else Page(page)
            blocks = T.canon(page.blocks)
            lines = [b[2] for b in blocks if b[0] != "img"]
            assert (lines[0], lines[-1], T.words(blocks)) == (first, last, words), sid
            assert page.ident in ("", sid)
            if "count" in src.keeps:
                assert page.stated and page.received >= page.stated * 0.98, "the site's own count is there, and counted its way"
            if page.parts is None:  # else the source has cleaned it row by row
                kept, removed, _flags = clean.clean(blocks, label.get(sid, ""), rules=src.rules, volume=bool(row["volume"]))
                assert letters(b[2] for b in kept if b[0] != "img") + letters(t for _rule, t in removed) == letters(lines), sid

    def test_what_is_no_text_is_said_and_not_returned(self):
        src, s, _e, _rows = self.read()
        assert self.failures
        for sid, kind in self.failures.items():
            with pytest.raises(kind):
                src.text(s, {"sid": sid, "label": sid, "volume": "", "state": "open"}, self.net())

    # -- search --
    def test_the_search(self):
        found = self.source.search(self.query, self.net())
        assert all(isinstance(h, Hit) and h.site == self.site and h.count != 0 for h in found)
        assert [(h.title, h.count, h.ai) for h in found] == list(self.hits)
        assert all(is_novel_link(h.url) and canonical(h.url) == h.url for h in found)
        assert self.source.search(self.nothing, self.net()) == []

    @pytest.mark.parametrize("answer", [Answer({}), Answer([]), Answer("<html></html>"), Answer("busy", 503)])
    def test_an_answer_that_is_none_is_no_empty_result(self, answer):
        with pytest.raises(SourceError):
            self.source.search(self.query, self.net(lambda url: answer))

    # -- a whole run --
    def test_a_download_and_an_update(self, monkeypatch, tmp_path, capsys):
        aio = importlib.import_module("aio-dl")
        link = next(iter(self.links))
        session = Session(lambda url: self.reply(url))
        monkeypatch.setattr(aio, "create_http_session", lambda: session)
        monkeypatch.setattr(locks, "_folder", lambda: str(tmp_path / "locks"))
        monkeypatch.setenv("AIO_COORD_ENABLED", "0")
        monkeypatch.chdir(tmp_path)
        (tmp_path / "tmp").mkdir()

        def run(*argv):
            session.asked.clear()
            capsys.readouterr()
            monkeypatch.setattr(sys, "argv", ["aio-dl.py", link, "--output-dir", str(tmp_path / "manga"),
                                              "--temp-dir", str(tmp_path / "tmp"), *argv])
            aio.main()
            return sum(map(self.is_text, session.asked))
        open_ = len(self.labels) - len(self.locked)
        assert run() == open_
        (book, *_more) = sorted((tmp_path / "manga").rglob("*.epub"))
        ledger = json.loads((book.parent / ".aio_series.json").read_text("utf-8"))
        assert ledger["hid"] == hid_for(self.site, self.links[link]) and ledger["site"] == self.site
        assert ledger["novel"]["units"] == open_ and ledger["novel"]["missing"] == 0
        with zipfile.ZipFile(book) as z:
            assert z.testzip() is None
        assert run() == 0, "nothing is asked for twice"
        run("--list-chapters")
        listed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert [u["is"] for u in listed["units"]] == ["locked" if x in self.locked else "held" for x in self.labels]
        self.grown = True
        assert run() == 1
        ledger = json.loads((book.parent / ".aio_series.json").read_text("utf-8"))
        assert ledger["novel"]["units"] == open_ + 1
        run("--list-chapters")
        listed = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert self.added in [u["label"] for u in listed["units"] if u["is"] == "held"]
