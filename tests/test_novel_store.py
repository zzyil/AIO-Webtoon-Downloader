"""novels/store.py under a kill at every write, in every file grouping.

The store runs on an in-memory disk that can stop before any change, or halfway
through a write. After each stop the folder is optionally disturbed (index lost,
old or cut short; the waiting chapters gone; a book edited, renamed or held
open), the operation runs again, and the result is compared with the same
operation left alone. `AIO_STORE_FULL=1` also stops the second run at every step
(slow; the normal run samples those).
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import posixpath

import pytest

from novels import store as S

ROOT = os.path.join(os.sep, "lib", "Novel")
FULL = bool(os.environ.get("AIO_STORE_FULL"))


class Killed(BaseException):
    pass


class MemDisk:
    """S.Disk in memory. `kill_at` = the change to stop before; `torn` = stop
    halfway through it instead, when it is a write."""

    def __init__(self):
        self.f, self.clock, self.n, self.kill_at, self.torn, self.held, self.log = {}, 0, 0, None, False, set(), []

    def clone(self):
        d = MemDisk()
        d.f, d.clock = dict(self.f), self.clock
        return d

    @staticmethod
    def _k(path):
        return path.replace("\\", "/")

    def _step(self, what, write=None):
        self.n += 1
        self.log.append(what)
        if self.n == self.kill_at:
            if self.torn and write:
                self._put(write[0], write[1][:len(write[1]) // 2])
            raise Killed(what)

    def _put(self, path, data):
        self.clock += 1
        self.f[self._k(path)] = (data, self.clock)

    def list(self, folder):
        pre = self._k(folder).rstrip("/") + "/"
        return sorted({k[len(pre):].split("/")[0] for k in self.f if k.startswith(pre)})

    def stamp(self, path):
        e = self.f.get(self._k(path))
        return (len(e[0]), e[1]) if e else None

    def read(self, path):
        e = self.f.get(self._k(path))
        return e[0] if e else None

    def mkdir(self, path):
        pass

    def rmdir(self, path):
        pass

    def write(self, path, data):
        self._step(f"write {path}", (path, data))
        self._put(path, data)

    def move(self, src, dst):
        self._step(f"move {src} > {dst}")
        if self._k(dst) in self.held or self._k(src) in self.held:
            raise PermissionError(dst)
        self.f[self._k(dst)] = self.f.pop(self._k(src))

    def remove(self, path):
        if self._k(path) in self.f:
            self._step(f"remove {path}")
            if self._k(path) in self.held:
                raise PermissionError(path)
            del self.f[self._k(path)]


def h(text):
    return hashlib.sha1(text.encode()).hexdigest()[:10]


class ToyCodec:
    """A book as lines: manifest, one line per chapter (carrying the markers a
    converter would leave), "end". A missing end is damage; a missing manifest
    is a converted book."""
    ext = ".epub"

    def __init__(self, disk):
        self.disk = disk

    def name(self, slot, rec):
        kind, _, n = slot.partition(":")
        return {"book": "Novel", "part": f"Novel - Part {n}", "vol": f"Novel - Vol {n}",
                "ch": f"{rec['key']} Chapter" if rec else ""}[kind]

    def write(self, path, book):
        man = {"slot": book.slot, "layout": book.layout, "gen": book.gen, "settings": book.settings, "dead": book.dead,
               "gaps": book.gaps, "written": book.written, "recs": {u: c.rec for u, c in book.units.items()}}
        lines = [{"manifest": man, "meta": book.meta}]
        lines += [{"u": u, "rev": c.rec["rev"], "hash": c.rec["hash"], "key": c.rec["key"], "text": c.fetch()}
                  for u, c in book.units.items()]
        self.disk.write(path, "\n".join([*map(json.dumps, lines), "end"]).encode())

    def read(self, path):
        raw = self.disk.read(path)
        if raw is None:
            return None
        man, units, meta, whole = None, {}, {}, False
        for line in raw.decode().split("\n"):
            whole = whole or line == "end"
            try:
                x = json.loads(line)
            except ValueError:
                continue
            if "manifest" in x:
                man, meta = x["manifest"], x["meta"]
            elif "u" in x:
                rec = man["recs"][x["u"]] if man else {"uid": x["u"], "rev": x["rev"], "hash": x["hash"], "key": x["key"]}
                units[x["u"]] = S.Copy(rec, h(x["text"]), lambda t=x["text"]: t)
        if man is None:
            if not units:
                if raw.startswith(b'{"manifest'):
                    raise S.Damaged(None)
                return None
            return S.Book("", 0, 0, S.DEFAULT_SETTINGS, units, converted=True)
        book = S.Book(man["slot"], man["layout"], man["gen"], man["settings"], units, man["dead"], man["gaps"],
                      meta, man["written"])
        if not whole:
            raise S.Damaged(book)
        return book

    def fetch(self, path, uid):
        return self.read(path).units[uid].fetch()


# ── helpers ──

def store(disk, **kw):
    return S.Store(ROOT, ToyCodec(disk), disk, **kw)


def key(n):
    return f"{int(n * 1000):09d}"


def text(uid, n, body=None, trans="own", placed=True, fill=None, id_=None, **kw):
    body = body or f"text of {uid}"
    return {"id": id_ or f"t-{uid}-{h(body)}", "op": "text", "hash": h(body), "fetch": lambda: body, **kw,
            "rec": {"uid": uid, "key": key(n), "trans": trans, "placed": placed, "fill": fill, "size": len(body),
                    "info": {"label": str(n), "volume": 1 if n < 5 else 2}}}


def edit(disk, path, uid, new):
    """What an EPUB editor does: the chapter's text changes, our markers stay."""
    path = MemDisk._k(path)
    out = []
    for line in disk.f[path][0].decode().split("\n"):
        if line.startswith('{"u"') and json.loads(line)["u"] == uid:
            line = json.dumps({**json.loads(line), "text": new})
        out.append(line)
    disk._put(path, "\n".join(out).encode())


def books(disk, sub=""):
    folder = posixpath.join(MemDisk._k(ROOT), sub) if sub else MemDisk._k(ROOT)
    return [posixpath.join(folder, n) for n in disk.list(folder) if n.endswith(".epub")]


def final_books(disk):
    return books(disk) + books(disk, S.EXPORTS)


def view(disk):
    """The state a reader of the folder would see, without revisions."""
    s = store(disk).load()
    return {
        "texts": {u: c.fetch() for u, c in s.live.items()},
        "order": sorted(s.live, key=lambda u: (s.recs[u]["key"], u)),
        "marks": {u: (c.rec.get("trans"), bool(c.rec.get("placed")), bool(c.rec.get("edited")), c.rec.get("fill"))
                  for u, c in s.live.items()},
        "group": {k: s.settings[k] for k in ("group", "split", "keep")},
    }


def files_view(disk):
    out = {}
    for p in final_books(disk):
        b = ToyCodec(disk).read(p)
        out[posixpath.relpath(p, MemDisk._k(ROOT))] = [(u, c.fetch()) for u, c in b.units.items()]
    return out


def every_text(disk):
    """Every chapter text readable anywhere in the folder."""
    got = set()
    for p, (raw, _t) in disk.f.items():
        if p.endswith(".epub"):
            for line in raw.decode().split("\n"):
                try:
                    x = json.loads(line)
                except ValueError:
                    continue
                if "u" in x:
                    got.add(x["text"])
    return got


GROUPS = {
    "book": {"group": "book", "split": None, "keep": False},
    "split": {"group": "split", "split": ["ch", 3], "keep": False},
    "size": {"group": "split", "split": ["size", 30], "keep": False},
    "volume": {"group": "volume", "split": None, "keep": False},
    "chapter": {"group": "chapter", "split": None, "keep": False},
    "keep": {"group": "book", "split": None, "keep": True},
    "split+keep": {"group": "split", "split": ["ch", 3], "keep": True},
}


def base(group):
    """u4 locked; u2 edited by the user and taken in; u5-u7 stand-ins."""
    d = MemDisk()
    s = store(d)
    s.converge([text(f"u{n}", n) for n in (1, 2, 3)]
               + [text(f"u{n}", n, trans="other", placed=False, fill=f"src{n}") for n in (5, 6, 7)]
               + [text("u8", 8)],
               settings=GROUPS[group], records={"u4": {"key": key(4), "info": {"label": "4", "volume": 1}}},
               notes={"u4": {"state": "locked"}}, meta={"title": "Novel"})
    for p in final_books(d):
        if "u2" in ToyCodec(d).read(p).units:
            edit(d, p, "u2", "u2 in my words")
    s.converge()
    assert view(d)["texts"]["u2"] == "u2 in my words" and view(d)["marks"]["u2"][2]
    return d


OPS = {
    "append": dict(pending=lambda: [text("u9", 9), text("u10", 10)]),
    "insert": dict(pending=lambda: [text("u2b", 2.5)]),
    "fill the gap": dict(pending=lambda: [text("u4", 4, trans="ai", placed=False, fill="src4")]),
    "own text replaces a stand-in": dict(pending=lambda: [text("u5", 5, "u5 as the site has it")]),
    "own text for an edited chapter": dict(pending=lambda: [text("u2", 2, "u2 corrected by the site")]),
    "correction": dict(pending=lambda: [text("u3", 3, "u3 corrected", correction=True)]),
    "proven wrong": dict(pending=lambda: [{"id": "p", "op": "proof", "uid": "u6", "hash": h("text of u6"), "ok": False}]),
    "wrong, right text at hand": dict(pending=lambda: [
        {"id": "p", "op": "proof", "uid": "u6", "hash": h("text of u6"), "ok": False},
        text("u6", 6, "the right u6", trans="other", placed=True, fill="src9", correction=True)]),
    "proven right": dict(pending=lambda: [{"id": "p", "op": "proof", "uid": "u7", "hash": h("text of u7"), "ok": True}]),
    "site split a chapter": dict(pending=lambda: [
        text("u3a", 3.2), text("u3b", 3.4), {"id": "r", "op": "retire", "uid": "u3", "by": ["u3a", "u3b"]}]),
    "fills were one row off": dict(pending=lambda: [
        {"id": "a", "op": "align", "moves": {"u5": "u6", "u6": "u7", "u7": "u7b"},
         "fill": {"u5": "src5", "u6": "src6", "u7": "src7"}},
        text("u5", 5, "the missed one", trans="other", placed=True, fill="src4x")],
        records={"u7b": {"key": key(7.5), "info": {"label": "7b", "volume": 2}}}),
    "nothing to do": dict(pending=lambda: []),
    **{f"regroup to {g}": dict(pending=lambda: [text("u9", 9)], settings=GROUPS[g]) for g in GROUPS},
}


def run(disk, op, pending=None):
    kw = {k: v for k, v in OPS[op].items() if k != "pending"}
    return store(disk).converge(OPS[op]["pending"]() if pending is None else pending, **kw)


def stops(start, op):
    """(kill_at, torn) for every change the operation makes."""
    d = start.clone()
    run(d, op)
    for n, what in enumerate(d.log, 1):
        yield n, False
        if what.startswith("write"):
            yield n, True


def killed(start, op, at, torn):
    d = start.clone()
    d.kill_at, d.torn = at, torn
    with pytest.raises(Killed):
        run(d, op)
    d.kill_at, d.n = None, 0
    return d


BASES = {g: base(g) for g in GROUPS}
CASES = list(itertools.product(GROUPS, OPS))


# ── what each operation means ──

@pytest.mark.parametrize("group", GROUPS)
def test_what_wins(group):
    before = view(BASES[group])

    def after(op):
        d = BASES[group].clone()
        res = run(d, op)
        assert not res.held and not res.kept and not res.waiting
        return view(d), res
    v, _ = after("own text replaces a stand-in")
    assert v["texts"]["u5"] == "u5 as the site has it" and v["marks"]["u5"] == ("own", True, False, None)
    v, _ = after("own text for an edited chapter")
    assert v["texts"] == before["texts"]
    v, _ = after("proven wrong")
    assert "u6" not in v["texts"]
    v, _ = after("wrong, right text at hand")
    assert v["texts"]["u6"] == "the right u6"
    v, _ = after("site split a chapter")
    assert v["order"][2:5] == ["u3a", "u3b", "u5"]
    v, _ = after("fills were one row off")
    assert [v["texts"][u] for u in ("u5", "u6", "u7", "u7b")] == ["the missed one", "text of u5", "text of u6", "text of u7"]


def test_groupings_look_as_asked():
    names = lambda g: sorted(files_view(BASES[g]))  # noqa: E731
    assert names("book") == ["Novel.epub"]
    assert [[u for u, _ in v] for v in files_view(BASES["split"]).values()] == [["u1", "u2", "u3"], ["u5", "u6", "u7"], ["u8"]]
    assert names("volume") == ["Novel - Vol 1.epub", "Novel - Vol 2.epub"]
    assert len(names("chapter")) == 7 and len(names("keep")) == 8


def test_a_finished_part_is_left_alone():
    d = BASES["split"].clone()
    res = run(d, "append")
    assert res.written == ["Novel - Part 3.epub"]
    assert run(d, "insert").written == ["Novel - Part 1.epub"]


def test_one_new_chapter_touches_one_book_and_its_own_export():
    assert run(BASES["keep"].clone(), "append").written == ["Novel.epub", "Chapters/000009000 Chapter.epub",
                                                            "Chapters/000010000 Chapter.epub"]


# ── stopping ──

@pytest.mark.parametrize("group, op", CASES)
def test_settled_is_settled(group, op):
    d = BASES[group].clone()
    run(d, op)
    d.log.clear()
    run(d, op)  # tmp was not emptied yet: the same items again
    store(d).converge()
    assert [w for w in d.log if S.INDEX not in w] == []
    assert not [p for p in d.f if S.STAGE in p]


def disturbances(start):
    old_index = start.f[MemDisk._k(os.path.join(ROOT, S.INDEX))]
    ix = MemDisk._k(os.path.join(ROOT, S.INDEX))
    yield "nothing", lambda d: None
    yield "index lost", lambda d: d.f.pop(ix, None)
    yield "index from before", lambda d: d.f.__setitem__(ix, old_index)
    yield "index cut short", lambda d: d.f.__setitem__(ix, (old_index[0][:99], 0))


@pytest.mark.parametrize("group, op", CASES)
def test_killed_anywhere_then_run_again(group, op):
    start = BASES[group]
    want_d = start.clone()
    run(want_d, op)
    want, want_files, held = view(want_d), files_view(want_d), every_text(start)
    for at, torn in stops(start, op):
        dead = killed(start, op, at, torn)
        # Whatever is not replaced on purpose is readable at every instant.
        assert held & set(want["texts"].values()) <= every_text(dead), (at, torn)
        for name, disturb in disturbances(start):
            d = dead.clone()
            disturb(d)
            run(d, op)
            assert view(d) == want, (at, torn, name)
            assert files_view(d) == want_files, (at, torn, name)
            assert not [p for p in d.f if S.STAGE in p or S.KEPT in p], (at, torn, name)


@pytest.mark.parametrize("group, op", CASES)
def test_killed_and_the_waiting_chapters_are_gone(group, op):
    """A library copied without tmp: the whole operation counts, or none of it."""
    start = BASES[group]
    want_d = start.clone()
    run(want_d, op)
    allowed = [view(start), view(want_d)]
    for at, torn in stops(start, op):
        for name, disturb in disturbances(start):
            d = killed(start, op, at, torn)
            disturb(d)
            store(d).converge()
            assert view(d) in allowed, (at, torn, name)


@pytest.mark.parametrize("group, op", CASES)
def test_killed_twice(group, op):
    start = BASES[group]
    want_d = start.clone()
    run(want_d, op)
    want, want_files = view(want_d), files_view(want_d)
    for i, (at, torn) in enumerate(stops(start, op)):
        dead = killed(start, op, at, torn)
        for j, (at2, torn2) in enumerate(stops(dead, op)):
            if not FULL and (i + j) % 7:
                continue
            d = killed(dead, op, at2, torn2)
            run(d, op)
            assert (view(d), files_view(d)) == (want, want_files), (at, torn, at2, torn2)


@pytest.mark.parametrize("group, op", CASES)
def test_an_edit_made_after_a_kill_survives(group, op):
    start = BASES[group]
    for at, torn in stops(start, op):
        dead = killed(start, op, at, torn)
        for path in final_books(dead):
            for uid in list(ToyCodec(dead).read(path).units)[:2 if not FULL else None]:
                d = dead.clone()
                mine = f"my {uid}"
                edit(d, path, uid, mine)
                run(d, op)
                assert mine in every_text(d), (at, torn, path, uid)
                v = view(d)
                if uid in v["texts"] and not op.startswith("fills"):
                    assert v["texts"][uid] == mine, (at, torn, path, uid)


@pytest.mark.parametrize("group, op", CASES)
def test_a_book_held_open(group, op):
    """In turn, each book cannot be replaced: nothing is lost, and the next run
    after it is closed ends where an undisturbed one does."""
    start = BASES[group]
    want_d = start.clone()
    run(want_d, op)
    for path in final_books(start):
        d = start.clone()
        d.held = {path}
        res = run(d, op)
        if res.held:
            assert not res.done
            assert every_text(start) & set(view(want_d)["texts"].values()) <= every_text(d)
            assert view(d) == view(want_d)  # decided, though not yet in place
        # Another chapter arrives while it is still open, then it is closed.
        more = text("u20", 20)
        store(d).converge([*OPS[op]["pending"](), more])
        d.held = set()
        store(d).converge([*OPS[op]["pending"](), more])
        w = want_d.clone()
        store(w).converge([more])
        assert (view(d), files_view(d)) == (view(w), files_view(w)), path
        assert not [p for p in d.f if S.STAGE in p]


# ── files changed, moved or broken by others ──

@pytest.mark.parametrize("group", GROUPS)
def test_a_renamed_book_keeps_its_name(group):
    d = BASES[group].clone()
    old = final_books(d)[0]
    new = posixpath.join(posixpath.dirname(old), "Renamed by me.epub")
    d.f[new] = d.f.pop(old)
    run(d, "correction")
    run(d, "append")
    assert new in d.f and old not in d.f
    assert view(d)["order"] == ["u1", "u2", "u3", "u5", "u6", "u7", "u8", "u9", "u10"]


@pytest.mark.parametrize("group", ["book", "split", "chapter", "volume"])
def test_a_deleted_book_is_missing_not_new_and_comes_back_in_its_place(group):
    d = BASES[group].clone()
    was = files_view(d)
    gone = final_books(d)[0]
    lost = list(ToyCodec(d).read(gone).units)
    del d.f[gone]
    assert sorted(store(d).load().missing()) == sorted(lost)
    store(d).converge([text("u9", 9)])
    assert sorted(store(d).load().missing()) == sorted(lost)
    store(d).converge([text(u, int(u[1:])) for u in lost])
    now = files_view(d)
    for name, units in was.items():
        assert [u for u, _ in now[name]][:len(units)] == [u for u, _ in units]


def test_a_deleted_main_book_is_rebuilt_from_the_chapter_files():
    d = BASES["keep"].clone()
    want = files_view(d)
    del d.f[books(d)[0]]
    store(d).converge()
    assert files_view(d) == want


def test_an_edited_export_reaches_the_book_and_two_different_edits_are_both_kept():
    d = BASES["keep"].clone()
    (main,), export = books(d), next(p for p in books(d, S.EXPORTS) if "000003" in p)
    edit(d, export, "u3", "edited in the chapter file")
    store(d).converge()
    assert view(d)["texts"]["u3"] == "edited in the chapter file" == dict(files_view(d)["Novel.epub"])["u3"]
    edit(d, export, "u3", "one way")
    edit(d, main, "u3", "another way")
    res = store(d).converge()
    assert view(d)["texts"]["u3"] == "another way"
    assert res.kept == ["Kept copies/000003000 Chapter.epub"] and "one way" in every_text(d)
    d.log.clear()
    assert store(d).converge().kept == [] and all(S.INDEX in w for w in d.log)


@pytest.mark.parametrize("group", GROUPS)
def test_a_damaged_book_gives_what_it_can_and_is_set_aside(group):
    d = BASES[group].clone()
    path = final_books(d)[0]
    raw = d.f[path][0]
    d._put(path, raw[:raw.rindex(b'{"u"') + 5])
    res = store(d).converge([text("u9", 9)])
    s = store(d).load()
    assert set(s.live) | set(s.missing()) >= {"u1", "u2", "u3", "u5", "u6", "u7", "u8", "u9"}
    assert not s.damaged or group == "chapter"
    assert res.kept or group == "chapter"


def test_a_converted_book_is_read_once_and_never_written():
    d = BASES["book"].clone()
    (path,) = books(d)
    lines = d.f[path][0].decode().split("\n")[1:]
    d._put(path, "\n".join(lines).encode())
    edit(d, path, "u1", "reworded by the converter")
    raw = d.f[path][0]
    store(d).converge([text("u9", 9)])
    assert d.f[path][0] == raw and len(books(d)) == 2
    v = view(d)
    assert v["texts"]["u1"] == "reworded by the converter" and v["marks"]["u5"][0] == "other" and "u9" in v["texts"]
    d.log.clear()
    store(d).converge()
    assert all(S.INDEX in w for w in d.log)


def test_an_edit_taken_in_once_does_not_return_over_a_later_one():
    d = BASES["book"].clone()
    (path,) = books(d)
    d._put(path, "\n".join(d.f[path][0].decode().split("\n")[1:]).encode())
    edit(d, path, "u1", "first wording")
    store(d).converge()
    ours = next(p for p in books(d) if p != path)
    edit(d, ours, "u1", "second wording")
    for _ in range(3):
        store(d).converge()
        assert view(d)["texts"]["u1"] == "second wording"


def test_a_book_with_nothing_of_ours_left_is_reported_and_stepped_around():
    d = BASES["book"].clone()
    (path,) = books(d)
    d._put(path, b"someone else's book")
    res = store(d).converge([text("u9", 9)])
    assert res.foreign == ["Novel.epub"] and d.f[path][0] == b"someone else's book"
    assert "Novel (2).epub" in {posixpath.basename(p) for p in books(d)}
    assert "u1" in store(d).load().missing()


def test_a_conflict_copy_is_reported_and_left_alone():
    d = BASES["book"].clone()
    (path,) = books(d)
    copy = path.replace("Novel.epub", "Novel (conflict).epub")
    d._put(copy, d.f[path][0])
    edit(d, copy, "u1", "from the other machine")
    res = store(d).converge([text("u9", 9)])
    assert res.extras == ["Novel (conflict).epub"] and res.written == ["Novel.epub"]
    assert view(d)["texts"]["u1"] == "text of u1" and "from the other machine" in every_text(d)


def test_a_book_that_cannot_be_read_stops_everything():
    d = BASES["split"].clone()
    codec_read = ToyCodec.read

    class Locked(ToyCodec):
        def read(self, path):
            if "Part 2" in path:
                raise PermissionError(path)
            return codec_read(self, path)
    d.f.pop(MemDisk._k(os.path.join(ROOT, S.INDEX)))
    before = dict(d.f)
    with pytest.raises(S.Busy):
        S.Store(ROOT, Locked(d), d).converge([text("u9", 9)])
    assert d.f == before


@pytest.mark.parametrize("moment", ["00000.epub", S.COMMIT])
def test_a_book_changed_during_the_write_is_read_again(moment):
    d = BASES["book"].clone()
    (path,) = books(d)
    write, left = d.write, [1]

    def meddle(p, data):
        write(p, data)
        if p.endswith(moment) and left[0]:
            left[0] = 0
            edit(d, path, "u1", "saved just now")
    d.write = meddle
    store(d).converge([text("u9", 9)])
    v = view(d)
    assert v["texts"]["u1"] == "saved just now" and "u9" in v["texts"]


# ── series facts ──

def test_a_title_changed_by_the_user_stays_through_updates_and_regrouping():
    d = BASES["book"].clone()
    (path,) = books(d)
    lines = d.f[path][0].decode().split("\n")
    d._put(path, "\n".join([json.dumps({**json.loads(lines[0]), "meta": {"title": "My title"}}), *lines[1:]]).encode())
    title = lambda: {ToyCodec(d).read(p).meta["title"] for p in final_books(d)}  # noqa: E731
    for n in (9, 10):
        store(d).converge([text(f"u{n}", n)], meta={"title": "Novel", "author": "A"})
        assert title() == {"My title"}
    store(d).converge(settings=GROUPS["split"], meta={"title": "Novel", "author": "A"})
    store(d).converge([text("u11", 11)], meta={"title": "Novel"})
    assert title() == {"My title"}


def test_a_crossed_out_chapter_is_not_taken_and_leaves_no_gap_page():
    d = BASES["book"].clone()
    s = store(d)
    s.converge(notes={"u4": {"ignored": True}})
    res = s.converge([text("u4", 4)])
    assert res.refused and "u4" not in view(d)["texts"]
    s.converge([text("u9", 9)])
    assert ToyCodec(d).read(books(d)[0]).gaps == []


def test_a_split_waits_for_every_successor_and_never_undoes_an_edit():
    d = BASES["book"].clone()
    retire = {"id": "r", "op": "retire", "uid": "u3", "by": ["u3a", "u3b"]}
    res = store(d).converge([text("u3a", 3.2), retire])
    assert len(res.waiting) == 2 and "u3" in view(d)["texts"] and "u3a" not in view(d)["texts"]
    res = store(d).converge([text("u2a", 2.2), {**retire, "uid": "u2", "by": ["u2a"]}])
    assert len(res.refused) == 2 and view(d)["texts"]["u2"] == "u2 in my words"


def test_an_edited_stand_in_moves_with_its_source_chapter():
    d = BASES["split"].clone()
    path = next(p for p in books(d) if "Part 2" in p)
    edit(d, path, "u6", "u6 polished by me")
    run(d, "fills were one row off")
    v = view(d)
    assert v["texts"]["u7"] == "u6 polished by me" and v["marks"]["u7"][2]
    assert v["texts"]["u6"] == "text of u5" and not v["marks"]["u6"][2]


def test_the_ledger_is_told_after_the_index_is_written():
    d, seen = BASES["book"].clone(), []
    store(d, ledger=lambda s: seen.append((len(s.live), d.log[-1]))).converge([text("u9", 9)])
    assert seen[0][0] == 8 and seen[0][1].endswith(S.INDEX)


def test_uids_are_stable_and_do_not_collide():
    a = S.new_uid("atsu.moe", "x", [])
    assert a == S.new_uid("atsu.moe", "x", []) != S.new_uid("atsu.moe", "x", [a])


# ── the same module on a real disk ──

@pytest.mark.parametrize("group", ["split+keep"])
def test_on_a_real_folder(tmp_path, group):
    disk = S.Disk()
    s = S.Store(str(tmp_path), ToyCodec(disk), disk)
    s.converge([text(f"u{n}", n) for n in range(1, 8)], settings=GROUPS[group])
    res = s.converge([text("u8", 8)], settings=GROUPS["book"])
    assert res.written == ["Novel.epub"] and not res.held
    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == [S.INDEX, "Novel.epub"]
    assert len(s.load().live) == 8
    if os.name == "nt":
        with open(tmp_path / "Novel.epub", "rb"):
            disk._BACKOFF = (0.01,)
            res = s.converge([text("u9", 9)])
        assert res.held == ["Novel.epub"] and not res.done
        assert s.converge([text("u9", 9)]).done and len(s.load().live) == 9
        assert not (tmp_path / S.STAGE).exists()
