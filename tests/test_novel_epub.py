"""novels/epub.py and novels/text.py on real files, through novels/store.py.

The storage rules themselves are tested with a toy codec in test_novel_store.py;
here: what we write is what we read, and what other programs do to a book.
"""
from __future__ import annotations

import io
import json
import os
import random
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib

import pytest
from PIL import Image

import metadata_editor
from novels import epub as E
from novels import text as T
from novels.store import Busy, Store


def jpeg(color):
    buf = io.BytesIO()
    Image.new("RGB", (8, 8), color).save(buf, "JPEG")
    return buf.getvalue()


RED, BLUE = jpeg("red"), jpeg("blue")


def body(n, extra=""):
    blocks = [["p", "", f"Chapter {n} begins & ends <here>.{extra}", [[0, 7, "b"], [8, 12, "i"]]],
              ["p", "system", "[Level up!]", []], ["p", "system", "Strength +1", []],
              ["p", "break", "* * *", []], ["p", "", "\u201cF**k,\u201d said Ch 5 \U0001f600.", [[2, 5, "i"]]]]
    assets = {}
    if n % 2:
        blocks.insert(1, ["img", "a.jpg", "A map", "The north"])
        assets["a.jpg"] = RED
    return T.Body(blocks, assets, [["promo", f"line of {n}"]] if n == 1 else [])


def uid(n):
    return f"{n:016x}"


def op(n, b=None, **kw):
    b = b or body(n)
    h = E.seal(b)
    rec = {"uid": uid(n), "key": f"{n * 1000:09d}", "trans": "own", "placed": True, "size": 500,
           "info": {"sid": f"s{n}", "label": f"Chapter {n}: A \"B\" & C", "volume": f"Volume {n // 3 + 1}"}}
    return {"id": uid(n), "op": "text", "rec": rec, "hash": h, "fetch": lambda: b, **kw}


META = {"title": "Trash of the Count", "authors": "A One, B Two", "description": "First line.\nSecond & last.",
        "tags": "Fantasy, Comedy", "publisher": ""}


@pytest.fixture
def novel(tmp_path):
    folder = tmp_path / "Trash of the Count"
    folder.mkdir()

    class N:
        path = folder
        codec = E.Epub("Trash of the Count", series="atsu:1")
        cover = codec.add_cover(BLUE)

        def store(self):
            return Store(str(folder), self.codec)

        def go(self, pending=(), **kw):
            res = self.store().converge(pending, meta={**META, "cover": self.cover}, **kw)
            return res

        def books(self):
            return sorted(str(p.relative_to(folder)).replace("\\", "/") for p in folder.rglob("*.epub"))

        def forget(self):
            (folder / ".aio_novel.json").unlink()

        @property
        def book(self):
            return str(folder / "Trash of the Count.epub")

        def texts(self):
            s = self.store().load()
            return {u: c.hash for u, c in s.live.items()}
    return N()


def members(path):
    with zipfile.ZipFile(path) as z:
        return {n: z.read(n) for n in z.namelist()}


def repack(path, change, drop=()):
    m = {k: v for k, v in members(path).items() if k not in drop}
    change(m)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for k, v in m.items():
            z.writestr(k, v)


def test_a_text_to_compare_with_is_the_one_that_was_read(novel):
    novel.go([op(1), op(2)])
    live = novel.store().load().live
    assert novel.codec.blocks(live[uid(2)]) == body(2).blocks
    novel.codec.close()
    os.remove(novel.book)
    novel.forget()
    novel.go([op(1)])
    with pytest.raises(E.Stale):
        novel.codec.blocks(live[uid(2)])
    novel.codec.close()


# -- text ------------------------------------------------------------------

def _random_blocks(rng):
    words = ["a", "\u201cQuote\u201d", "<b>", "&amp;", "x < y", "\n", "  ", "\t", "caf\u00e9", "\U0001f600", "\x07", "\u00a0", "F**k", "]]>"]
    out = []
    for _ in range(rng.randint(1, 8)):
        if rng.random() < 0.15:
            out.append(["img", f"p{rng.randint(1, 3)}.jpg", " alt \"x\" ", rng.choice(["", "cap <i>"])])
            continue
        text = " ".join(rng.choice(words) for _ in range(rng.randint(0, 9)))
        marks = [[rng.randint(-1, len(text)), rng.randint(0, len(text) + 2), rng.choice("bi")] for _ in range(rng.randint(0, 5))]
        out.append([rng.choice("pph"), rng.choice(["", "", *T.KINDS]), text, marks])
    return out


def test_a_page_reads_back_as_what_was_written():
    rng = random.Random(7)
    for _ in range(3000):
        blocks = T.canon(_random_blocks(rng))
        assert T.canon(blocks) == blocks
        page = T.render(blocks)[0]
        if blocks:
            ET.fromstring(f"<x>{page}</x>")  # well formed
        assert T.read(page)[0][0][1] == blocks


def test_the_first_half_of_a_hash_survives_lost_emphasis():
    a = T.digest([["p", "", "Some words here", [[0, 4, "b"]]]])
    b = T.digest([["p", "", "Some words", []], ["p", "", "here", []]])
    assert a != b and T.same_text(a, b)
    assert not T.same_text(a, T.digest([["p", "", "Some word here", []]]))


# -- the book --------------------------------------------------------------

def test_a_book_is_valid_and_complete(novel):
    res = novel.go([op(3), op(1), op(2)], records={uid(9): {"key": "000002500", "info": {"label": "Chapter 2.5"}}})
    assert res.written == ["Trash of the Count.epub"] and len(res.done) == 3
    m = members(novel.book)
    with zipfile.ZipFile(novel.book) as z:
        first = z.infolist()[0]
        assert (first.filename, first.compress_type) == ("mimetype", zipfile.ZIP_STORED)
    for name, data in m.items():
        if name.endswith((".xhtml", ".opf", ".ncx", ".xml")):
            ET.fromstring(data)
    ns = {"o": "http://www.idpf.org/2007/opf", "d": "http://purl.org/dc/elements/1.1/"}
    opf = ET.fromstring(m["EPUB/content.opf"])
    items = {i.get("id"): i.get("href") for i in opf.iterfind(".//o:item", ns)}
    listed = {"EPUB/" + h for h in items.values()}
    assert listed | {"mimetype", "EPUB/content.opf", "META-INF/container.xml", E.MANIFEST} == set(m)
    spine = [items[r.get("idref")] for r in opf.iterfind(".//o:itemref", ns)]
    assert spine == ["cover.xhtml", f"text/{uid(1)}.xhtml", f"text/{uid(2)}.xhtml", "text/gap-000002500.xhtml", f"text/{uid(3)}.xhtml"]
    assert [c.text for c in opf.iterfind(".//d:creator", ns)] == ["A One", "B Two"]
    nav = m["EPUB/nav.xhtml"].decode()
    assert nav.index("Chapter 2:") < nav.index("Missing: Chapter 2.5") < nav.index("Chapter 3:")
    page = m[f"EPUB/text/{uid(1)}.xhtml"].decode()
    assert page.count('<div class="system">') == 1 and "line of 1" not in page
    assert json.loads(m[E.MANIFEST])["units"][0]["removed"] == [["promo", "line of 1"]]


def test_a_second_run_changes_nothing_and_a_new_chapter_keeps_the_rest_byte_for_byte(novel):
    novel.go([op(1), op(2)])
    before, stamp = members(novel.book), os.stat(novel.book).st_mtime_ns
    assert novel.go([op(1)]).written == [] and os.stat(novel.book).st_mtime_ns == stamp
    novel.forget()
    assert novel.go().written == [] and os.stat(novel.book).st_mtime_ns == stamp
    novel.go([op(3)])
    after = members(novel.book)
    assert all(after[n] == before[n] for n in before if n.startswith(("EPUB/text", "EPUB/images")))


def test_every_chapter_really_parses_back_to_its_hash(novel):
    """read() trusts checksums; this takes them away so that it must parse."""
    novel.go([op(n) for n in range(1, 8)])
    want = novel.texts()

    def blind(m):
        man = json.loads(m[E.MANIFEST])
        for e in man["units"]:
            e["crc"] = 0
        m[E.MANIFEST] = json.dumps(man)
    repack(novel.book, blind)
    novel.forget()
    s = novel.store().load()
    assert {u: c.hash for u, c in s.live.items()} == want and not any(c.fresh for c in s.live.values())


GROUPS = [{"group": "book"}, {"group": "split", "split": ["ch", 2]}, {"group": "split", "split": ["size", 900]},
          {"group": "volume"}, {"group": "chapter"}, {"group": "book", "keep": True}, {"group": "volume", "keep": True}]


@pytest.mark.parametrize("a", range(len(GROUPS)))
@pytest.mark.parametrize("b", range(len(GROUPS)))
def test_regrouping_keeps_every_chapter_and_picture(novel, a, b):
    if a == b:
        pytest.skip("same grouping")
    base = {"group": "book", "split": None, "keep": False}
    novel.go([op(n) for n in range(1, 6)], settings={**base, **GROUPS[a]})
    want, files = novel.texts(), novel.books()
    res = novel.go(settings={**base, **GROUPS[b]})
    assert novel.texts() == want and len(want) == 5 and novel.books() != files or GROUPS[a]["group"] == GROUPS[b]["group"]
    assert not res.kept and not res.held
    for f in novel.books():
        m = members(str(novel.path / f))
        man = json.loads(m[E.MANIFEST])
        for e in man["units"]:
            assert zlib.crc32(m[e["file"]]) == e["crc"]
            for n, crc in e["assets"]:
                assert m[n] == RED and zlib.crc32(m[n]) == crc
            page = m[e["file"]].decode()
            assert json.loads(T.read(page)[1]["aio-unit"])["uid"] == e["rec"]["uid"]
            assert f'aio.{e["rec"]["uid"]}.{e["rec"]["rev"]}.{e["rec"]["hash"]}' in page
    novel.forget()
    assert novel.texts() == want


def test_file_names_are_not_read_as_comic_chapters_or_volumes(novel):
    import item_kinds
    import library_state
    from aio_core.library.chapters import KOMIKKU_CH_RE
    codec = E.Epub("Vol.3 Ch 5")
    rec = {"key": "000120000", "info": {"label": "Ch 12 - Vol.07"}}
    for stem in (codec.name("book", None), codec.name("part:3", None), codec.name("vol:Volume 4", None), codec.name("ch:x", rec),
                 codec.name("vol:Vol.4", None), codec.name("vol:", None)):
        assert not library_state.CHAPTER_FILE_RE.search(stem), stem
        assert not item_kinds.VOLUME_FILE_RE.search(stem), stem
        assert not KOMIKKU_CH_RE.match(stem), stem
    assert codec.name("vol:Volume 4", None).endswith("Volume 04")
    assert codec.name("ch:x", rec).startswith("000120000 ")


# -- what other programs do --------------------------------------------------

def edit(novel, old, new, n=2):
    name = f"EPUB/text/{uid(n)}.xhtml"
    repack(novel.book, lambda m: m.__setitem__(name, m[name].decode().replace(old, new).encode()))


def test_an_edited_chapter_wins_and_keeps_its_markup(novel):
    novel.go([op(1), op(2)])
    edit(novel, "said Ch 5", '<span style="color:red">shouted</span>')
    novel.go([op(2, body(2, " Corrected by the site."), correction=True), op(3)])
    page = members(novel.book)[f"EPUB/text/{uid(2)}.xhtml"].decode()
    assert '<span style="color:red">shouted</span>' in page and "Corrected by the site" not in page
    assert json.loads(T.read(page)[1]["aio-unit"])["edited"] is True
    novel.forget()
    s = novel.store().load()
    assert s.live[uid(2)].rec["edited"] and not s.live[uid(2)].fresh and len(s.live) == 3


def test_a_replaced_picture_and_the_users_own_files_stay(novel):
    novel.go([op(1), op(2)])
    name = f"EPUB/images/{uid(1)}/a.jpg"

    def change(m):
        m[name] = BLUE
        m["EPUB/fonts/mine.ttf"] = b"font"
        m["EPUB/style.css"] = b"p { color: green }"
    repack(novel.book, change)
    novel.go([op(3)])
    novel.go([op(4)])
    m = members(novel.book)
    assert m[name] == BLUE and m["EPUB/fonts/mine.ttf"] == b"font" and m["EPUB/style.css"] == b"p { color: green }"
    assert novel.store().load().live[uid(1)].rec["edited"]


def test_two_pictures_with_one_name_do_not_replace_each_other(novel):
    """A user points two chapters at a shared picture; after regrouping, two books
    with different pictures of that name are joined."""
    novel.go([op(2), op(4)], settings={"group": "chapter"})
    for f, pic in zip(novel.books(), (RED, BLUE)):
        def change(m, pic=pic):
            m["EPUB/images/shared.jpg"] = pic
            for n in list(m):
                if n.startswith("EPUB/text/"):
                    m[n] = m[n].replace(b"</section>", b'<p><img src="../images/shared.jpg" alt=""/></p></section>')
        repack(str(novel.path / f), change)
    want = novel.texts()
    assert not novel.go(settings={"group": "book"}).held
    assert novel.texts() == want
    novel.forget()
    assert novel.texts() == want


def test_the_metadata_editor_round_trip(novel, tmp_path):
    novel.go([op(1), op(2)])
    want = novel.texts()
    pic = tmp_path / "c.jpg"
    pic.write_bytes(RED)
    metadata_editor.update_metadata(novel.book, {"title": "My title", "writers": ["Someone"], "genres": ["X", "Y"]}, str(pic))
    assert novel.texts() == want
    novel.go([op(3)])
    got = metadata_editor.read_metadata(novel.book)
    assert (got["title"], got["writers"], got["genres"]) == ("My title", "Someone", "X, Y")
    assert got["synopsis"] == META["description"]
    m = members(novel.book)
    assert m[E.COVER] == RED and len(novel.store().load().live) == 3
    novel.go([op(4)])
    assert metadata_editor.read_metadata(novel.book)["title"] == "My title" and members(novel.book)[E.COVER] == RED


def test_a_site_change_reaches_fields_the_user_left_alone(novel):
    novel.go([op(1)])
    metadata_editor.update_metadata(novel.book, {"title": "My title"})
    novel.store().converge([op(2)], meta={**META, "title": "Renamed", "description": "New text", "cover": novel.cover})
    got = metadata_editor.read_metadata(novel.book)
    assert got["title"] == "My title" and got["synopsis"] == "New text"


def test_part_and_volume_titles_are_not_taken_for_the_users(novel):
    novel.go([op(n) for n in range(1, 5)], settings={"group": "split", "split": ["ch", 2]})
    assert metadata_editor.read_metadata(str(novel.path / "Trash of the Count - Part 002.epub"))["title"] == "Trash of the Count - Part 002"
    novel.forget()
    novel.go([op(5)], settings={"group": "book", "split": None})
    assert metadata_editor.read_metadata(novel.book)["title"] == "Trash of the Count"


def _convert(m):
    """What a converter does: our member gone, names and markup changed, the two
    chapters in one file and the second cut in two."""
    del m[E.MANIFEST]
    pages = [m.pop(f"EPUB/text/{uid(n)}.xhtml").decode() for n in (1, 2)]
    m["EPUB/x/pic.jpeg"] = m.pop(f"EPUB/images/{uid(1)}/a.jpg")
    inner = [re.search(r"<body>(.*)</body>", p, re.S)[1].replace("<b>", '<span class="bold">').replace("</b>", "</span>")
             .replace(f"../images/{uid(1)}/a.jpg", "pic.jpeg") for p in pages]
    at = inner[1].index('<p class="break">')
    html = "<html><body>%s</body></html>"
    m["EPUB/x/one.html"] = html % (inner[0] + inner[1][:at] + "</section>")
    m["EPUB/x/two.html"] = html % ("<section>" + inner[1][at:])
    m["EPUB/content.opf"] = (b'<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="a" href="x/one.html"/>'
                             b'<item id="b" href="x/two.html"/></manifest><spine><itemref idref="a"/><itemref idref="b"/></spine></package>')


def test_a_converted_book_is_read_but_never_written(novel):
    novel.go([op(1), op(2)])
    want = novel.texts()
    repack(novel.book, _convert)
    raw = open(novel.book, "rb").read()
    s = novel.store().load()
    # The same letters, so no edit; but the hash says that the emphasis is gone.
    assert all(T.same_text(c.hash, want[u]) and c.hash != want[u] and not c.rec.get("edited") for u, c in s.live.items())
    res = novel.go([op(3)])
    assert open(novel.book, "rb").read() == raw
    assert res.written == ["Trash of the Count (2).epub"]
    os.remove(novel.book)
    assert len(novel.store().load().live) == 3


def test_an_edit_in_a_converted_book_is_taken_over_with_its_picture(novel):
    novel.go([op(1), op(2)])
    edit(novel, "ends", "started", n=1)
    repack(novel.book, _convert)
    novel.go()
    m = members(str(novel.path / "Trash of the Count (2).epub"))
    page = m[f"EPUB/text/{uid(1)}.xhtml"].decode()
    assert "started" in page and m[f"EPUB/images/{uid(1)}/000.jpeg"] == RED


@pytest.mark.parametrize("index", [True, False])
@pytest.mark.parametrize("how", ["cut", "flip", "manifest", "directory"])
def test_a_damaged_book_gives_up_what_can_be_read_and_is_kept(novel, how, index):
    novel.go([op(n) for n in range(1, 9)])
    want = novel.texts()
    data = bytearray(open(novel.book, "rb").read())
    with zipfile.ZipFile(novel.book) as z:
        at = {i.filename: i.header_offset for i in z.infolist()}
        end = z.start_dir
    if how == "cut":
        data = data[:at[f"EPUB/text/{uid(6)}.xhtml"] + 40]
        lost = {6, 7, 8}
    elif how == "flip":
        p = at[f"EPUB/text/{uid(3)}.xhtml"] + 200
        data[p:p + 40] = bytes(40)
        lost = {3}
    elif how == "manifest":
        p = at[E.MANIFEST] + 100
        data[p:p + 40] = bytes(40)
        lost = set()
    else:
        data[end:] = bytes(len(data) - end)
        lost = set()
    open(novel.book, "wb").write(data)
    if not index:
        novel.forget()
    s = novel.store().load()
    assert {u: c.hash for u, c in s.live.items()} == {u: h for u, h in want.items() if int(u, 16) not in lost}
    res = novel.go()
    assert len(res.kept) == 1 and bytes(data) == open(novel.path / res.kept[0], "rb").read()
    res = novel.go([op(n) for n in lost])
    assert novel.texts() == want


def test_damage_the_index_cannot_know_about_is_noticed_before_it_spreads(novel):
    novel.go([op(n) for n in range(1, 5)])
    st = os.stat(novel.book)
    data = bytearray(open(novel.book, "rb").read())
    with zipfile.ZipFile(novel.book) as z:
        p = z.getinfo(f"EPUB/text/{uid(2)}.xhtml").header_offset + 200
    data[p:p + 40] = bytes(40)
    open(novel.book, "wb").write(data)
    os.utime(novel.book, ns=(st.st_atime_ns, st.st_mtime_ns))
    res = novel.go([op(5)])
    assert res.kept and sorted(int(u, 16) for u in novel.texts()) == [1, 3, 4, 5]


def test_someone_elses_book_is_left_alone(novel):
    with zipfile.ZipFile(novel.book, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("a.xhtml", "<p>aio. is a word</p>")
    raw = open(novel.book, "rb").read()
    assert novel.go([op(1)]).written == ["Trash of the Count (2).epub"]
    assert open(novel.book, "rb").read() == raw


def test_a_book_of_a_newer_version_is_not_touched(novel):
    novel.go([op(1)])

    def newer(m):
        m[E.MANIFEST] = json.dumps({**json.loads(m[E.MANIFEST]), "format": 2})
    repack(novel.book, newer)
    with pytest.raises(Busy):
        novel.go([op(2)])


@pytest.mark.skipif(os.name != "nt", reason="an open file blocks a replace on Windows only")
def test_a_book_held_open_waits_and_nothing_is_lost(novel, monkeypatch):
    from novels.store import Disk
    monkeypatch.setattr(Disk, "_BACKOFF", (0.01,))
    novel.go([op(1), op(2)])
    with open(novel.book, "rb"):
        res = novel.go([op(3)])
        assert res.held == ["Trash of the Count.epub"] and res.waiting == [uid(3)] and not res.done
    res = novel.go([op(3)], settings={"group": "split", "split": ["ch", 2]})
    assert len(novel.texts()) == 3 and res.done == [uid(3)]
    assert novel.books() == ["Trash of the Count - Part 001.epub", "Trash of the Count - Part 002.epub"]


# -- what a user adds is carried on, or the old file is kept --------------------

BOOK = {"group": "book", "split": None, "keep": False}
PARTS = {"group": "split", "split": ["ch", 2], "keep": False}


def anywhere(novel, words):
    """Members of any book, Kept copies included, that hold these bytes."""
    return [n for f in novel.path.rglob("*.epub") for n, v in members(str(f)).items() if words in v]


def spine(path):
    m = members(path)
    opf = ET.fromstring(m["EPUB/content.opf"])
    o = "{http://www.idpf.org/2007/opf}"
    at = {i.get("id"): i.get("href") for i in opf.iter(o + "item")}
    return [at[r.get("idref")] for r in opf.iter(o + "itemref")]


def rename_pages(m, *ns):
    for n in ns:
        m[f"EPUB/text/Chapter{n}.xhtml"] = m.pop(f"EPUB/text/{uid(n)}.xhtml").replace(b"ends", b"MINE")
        m["EPUB/content.opf"] = m["EPUB/content.opf"].replace(f"{uid(n)}.xhtml".encode(), f"Chapter{n}.xhtml".encode())


def test_pages_under_other_names_are_still_the_chapters(novel):
    blocks = body(2, " It ends.")
    novel.go([op(1), op(2, blocks), op(3)])
    repack(novel.book, lambda m: rename_pages(m, 1, 2, 3))
    assert len(novel.store().load().live) == 3
    novel.go([op(2), op(4)])
    page = members(novel.book)[f"EPUB/text/{uid(2)}.xhtml"]
    assert b"It MINE." in page and not anywhere(novel, b"It ends.")
    assert spine(novel.book)[1:] == [f"text/{uid(n)}.xhtml" for n in (1, 2, 3, 4)]


def add_page(m, name, after, text="<p>MINE</p>", nav=""):
    m[name] = f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head><body>{text}</body></html>'
    o = m["EPUB/content.opf"].decode()
    href = os.path.relpath(name, "EPUB").replace(os.sep, "/")
    o = o.replace("</manifest>", f'<item id="mine" href="{href}" media-type="application/xhtml+xml"/></manifest>')
    m["EPUB/content.opf"] = o.replace(f'<itemref idref="c{uid(after)}"/>', f'<itemref idref="c{uid(after)}"/><itemref idref="mine"/>').encode()
    if nav:
        m["EPUB/nav.xhtml"] = m["EPUB/nav.xhtml"].replace(b"</ol></nav>", f'<li><a href="{href}">{nav}</a></li></ol></nav>'.encode())


def test_an_added_page_keeps_its_place_through_updates_and_regrouping(novel):
    novel.go([op(n) for n in (1, 2, 3, 4)], settings=PARTS)
    part = str(novel.path / novel.books()[1])
    repack(part, lambda m: (add_page(m, "EPUB/text/half.xhtml", 3, '<p><img src="../images/n%201.png"/>MINE</p>', "My page"),
                            m.__setitem__("EPUB/images/n 1.png", b"png")))
    novel.go([op(n) for n in (5, 6)])
    assert spine(part)[1:] == [f"text/{uid(3)}.xhtml", "text/half.xhtml", f"text/{uid(4)}.xhtml"]
    assert not novel.go(settings=BOOK).kept
    assert spine(novel.book)[4] == "text/half.xhtml" and b"My page" in members(novel.book)["EPUB/nav.xhtml"]
    assert members(novel.book)["EPUB/images/n 1.png"] == b"png"
    novel.forget()
    assert novel.go().written == []
    novel.go(settings=PARTS)
    assert "text/half.xhtml" in spine(str(novel.path / novel.books()[1]))


def test_two_parts_with_different_things_of_one_name(novel):
    novel.go([op(n) for n in (1, 2, 3, 4)], settings=PARTS)
    for f, n, pic in zip(novel.books(), (1, 3), (RED, BLUE)):
        repack(str(novel.path / f), lambda m, n=n, pic=pic: (
            add_page(m, "notes.xhtml", n, '<p><img src="EPUB/images/p.jpg"/>MINE</p>'), m.__setitem__("EPUB/images/p.jpg", pic)))
    novel.go(settings=BOOK)
    m = members(novel.book)
    assert m["EPUB/images/p.jpg"] == RED and m["EPUB/images/p-1.jpg"] == BLUE
    assert b"EPUB/images/p-1.jpg" in m["notes-1.xhtml"] and "../notes-1.xhtml" in spine(novel.book)


def test_added_pages_keep_their_own_order_and_one_place_each(novel):
    novel.go([op(n) for n in (1, 2, 3, 4)], settings=PARTS)
    for f, n in zip(novel.books(), (1, 3)):  # the same page in both parts
        repack(str(novel.path / f), lambda m, n=n: add_page(m, "EPUB/star.xhtml", n))

    def two(m):
        add_page(m, "EPUB/a.xhtml", 4, "<p>second</p>")
        m["EPUB/content.opf"] = m["EPUB/content.opf"].replace(b'"mine"', b'"mine2"')
        add_page(m, "EPUB/b.xhtml", 4, "<p>first</p>")
    novel.go([op(5)])
    assert not novel.go(settings=BOOK).kept
    assert spine(novel.book)[1:] == [f"text/{uid(1)}.xhtml", "star.xhtml", f"text/{uid(2)}.xhtml", f"text/{uid(3)}.xhtml",
                                     "star-1.xhtml", *(f"text/{uid(n)}.xhtml" for n in (4, 5))]
    repack(novel.book, two)
    novel.go([op(6)])
    assert spine(novel.book)[-5:] == [f"text/{uid(4)}.xhtml", "b.xhtml", "a.xhtml", f"text/{uid(5)}.xhtml", f"text/{uid(6)}.xhtml"]


def test_files_outside_the_books_folder_stay_and_a_signature_keeps_the_old_file(novel):
    novel.go([op(1)])
    apple = "META-INF/com.apple.ibooks.display-options.xml"
    repack(novel.book, lambda m: (m.__setitem__("notes.txt", b"mine"), m.__setitem__(apple, b"<x/>")))
    assert not novel.go([op(2)]).kept
    m = members(novel.book)
    assert m["notes.txt"] == b"mine" and m[apple] == b"<x/>" and b"apple" not in m["EPUB/content.opf"]
    repack(novel.book, lambda m: m.__setitem__("META-INF/signatures.xml", b"<s/>"))
    assert novel.go([op(3)]).kept and not novel.go([op(4)]).kept


@pytest.mark.parametrize("change", ["MINE", "ends"])
def test_going_back_to_an_earlier_text_is_an_edit(novel, change):
    novel.go([op(1), op(2, body(2, " It ends."))])
    edit(novel, "ends", "MINE")
    novel.go()
    edit(novel, "MINE", "OTHER")
    novel.go()
    edit(novel, "OTHER", change)
    for _ in range(2):
        novel.go([op(2)])
        assert len(novel.texts()) == 2 and f"It {change}.".encode() in members(novel.book)[f"EPUB/text/{uid(2)}.xhtml"]


@pytest.mark.parametrize("keep", [True, False])
def test_a_note_between_heading_and_text_is_an_edit(novel, keep):
    novel.go([op(1), op(2)], settings={**BOOK, "keep": keep})
    book = next(novel.path.rglob("*Chapter 2*.epub")) if keep else novel.book
    name = f"EPUB/text/{uid(2)}.xhtml"
    repack(str(book), lambda m: m.__setitem__(name, m[name].replace(b"</h2>", b"</h2><p>MINE</p>")))
    novel.go([op(2, body(2, " v2"), correction=True)], settings=BOOK)
    page = members(novel.book)[name]
    assert b"MINE" in page and b" v2" not in page


def test_the_original_is_preferred_to_a_converted_copy(novel, tmp_path):
    novel.go([op(1), op(2)])
    before = members(novel.book)
    other = novel.path / "A converted one.epub"
    other.write_bytes(open(novel.book, "rb").read())
    repack(str(other), _convert)
    novel.go([op(3)])
    after = members(novel.book)
    assert all(after[n] == before[n] for n in before if uid(1) in n)


def test_a_converted_book_alone_without_an_index(novel):
    novel.go([op(1), op(2)])
    repack(novel.book, _convert)
    novel.forget()
    novel.go([op(3)])
    assert len(novel.texts()) == 3


def test_a_book_of_another_novel_is_not_joined(novel, tmp_path):
    novel.go([op(1), op(2)], settings={"hid": "A", "edition": "g"})
    mine = novel.texts()
    raw = open(novel.book, "rb").read()
    for hid, edition in (("B", "g"), ("A", "other")):
        for index in (True, False):
            def change(m, hid=hid, edition=edition):
                man = json.loads(m[E.MANIFEST])
                man["gen"] = 99
                man["settings"].update(hid=hid, edition=edition, rev=98)
                man["units"] = man["units"][:1]
                m[E.MANIFEST] = json.dumps(man)
            other = novel.path / "Other.epub"
            other.write_bytes(raw)
            repack(str(other), change)
            if not index:
                novel.forget()
            s = Store(str(novel.path), novel.codec, hid="A")
            assert s.converge(meta=META).others == ["Other.epub"] and novel.texts() == mine


def test_a_converted_book_of_another_novel_is_not_joined(novel):
    novel.go([op(1), op(2)])
    repack(novel.book, lambda m: m.pop(E.MANIFEST) and None)
    other = E.Epub("Another", series="atsu:2")
    assert other.read(novel.book) is None and novel.codec.read(novel.book).converted


def test_a_backup_is_never_removed(novel):
    novel.go([op(1), op(2)])
    backup = novel.path / "My backup.epub"
    backup.write_bytes(open(novel.book, "rb").read())
    raw = backup.read_bytes()
    assert novel.go([op(3)]).extras == ["My backup.epub"]
    assert novel.go(settings=PARTS).extras == ["My backup.epub"]
    for _ in range(2):
        assert novel.go().extras == ["My backup.epub"] and backup.read_bytes() == raw


def test_addresses_with_spaces_follow_their_pictures(novel):
    novel.go([op(2), op(4)], settings={"group": "chapter"})
    for f, pic in zip(novel.books(), (RED, BLUE)):
        def change(m, pic=pic):
            m["EPUB/images/my pic.jpg"] = pic
            for n in [n for n in m if n.startswith("EPUB/text/")]:
                m[n] = m[n].replace(b"</section>", b"<p><img alt='' src='../images/my%20pic.jpg'/></p></section>")
        repack(str(novel.path / f), change)
    novel.go()
    novel.go(settings=BOOK)
    m = members(novel.book)
    for n, pic in ((2, RED), (4, BLUE)):
        (b,) = [b for b in E._own(m[f"EPUB/text/{uid(n)}.xhtml"].decode(), uid(n), "") if b[0] == "img"]
        assert m[E._refs([b], "EPUB/text/x")[b[1]]] == pic


@pytest.mark.parametrize("title", [".hack Legend", "NUL", "\u6f22" * 130, "A very long title " * 12])
def test_any_title_gives_a_book_that_is_found_again(novel, title):
    novel.codec = E.Epub(title, series="atsu:1")
    novel.go([op(n) for n in (1, 2, 3)], settings=PARTS)
    assert novel.go([op(3)]).written == [] and len(novel.store().load().live) == 3
    assert all(len(b.encode()) < 240 and re.search(r"Part 00\d\.epub$", b) for b in novel.books())


def test_both_of_two_cut_books_are_read(novel):
    novel.go([op(n) for n in (1, 2, 3, 4)], settings=PARTS)
    for f in novel.books():
        with zipfile.ZipFile(novel.path / f) as z:
            cut = z.getinfo(E.MANIFEST).header_offset + 20
        (novel.path / f).write_bytes((novel.path / f).read_bytes()[:cut])
    assert len(novel.store().load().live) == 4


def test_a_drive_that_fails_is_not_a_damaged_book(novel, monkeypatch):
    novel.go([op(1), op(2)])
    novel.forget()
    raw, read = open(novel.book, "rb").read(), zipfile.ZipFile.read

    def failing(self, name, *a):
        if "text/" in str(name):
            raise OSError(5, "the network name is no longer available")
        return read(self, name, *a)
    monkeypatch.setattr(zipfile.ZipFile, "read", failing)
    with pytest.raises(Busy):
        novel.go([op(3)])
    assert open(novel.book, "rb").read() == raw and novel.books() == ["Trash of the Count.epub"]


def test_a_renamed_volume_keeps_its_own_title_and_cover(novel, tmp_path):
    novel.go([op(1), op(3), op(6)], settings={"group": "volume"})
    pic = tmp_path / "c.jpg"
    pic.write_bytes(RED)
    metadata_editor.update_metadata(str(novel.path / novel.books()[1]), {"title": "Mine"}, str(pic))
    rec = op(3)["rec"]
    assert not novel.go(records={uid(3): {"key": rec["key"], "info": {**rec["info"], "volume": "Volume 2: New"}}}).kept
    book = str(novel.path / novel.books()[1])
    assert "New" in book and metadata_editor.read_metadata(book)["title"] == "Mine" and members(book)[E.COVER] == RED


def test_a_cover_that_would_be_lost_keeps_the_old_file(novel, tmp_path):
    novel.go([op(n) for n in (1, 2, 3)], settings=PARTS)
    pic = tmp_path / "c.jpg"
    pic.write_bytes(RED)
    metadata_editor.update_metadata(str(novel.path / novel.books()[1]), {}, str(pic))
    assert novel.go(settings=BOOK).kept == ["Kept copies/Trash of the Count - Part 002.epub"]


def test_other_metadata_stays(novel):
    novel.go([op(1)])
    mine = b'<dc:date>2020-01-01</dc:date><dc:creator>X</dc:creator><meta name="calibre:series" content="A &amp; B"/></metadata>'
    repack(novel.book, lambda m: m.__setitem__("EPUB/content.opf", m["EPUB/content.opf"].replace(
        b"<dc:language>en<", b"<dc:language>de<").replace(b"</metadata>", mine)))
    for n in (2, 3):
        novel.go([op(n)])
        opf = members(novel.book)["EPUB/content.opf"]
        ET.fromstring(opf)
        assert all(opf.count(w) == 1 for w in (b">de<", b"2020-01-01", b'content="A &amp; B"', b"<dc:source>" if novel.codec.source else b">de<"))


def test_a_broken_book_of_someone_else_stops_nothing(novel):
    other = novel.path / "other.epub"
    with zipfile.ZipFile(other, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("content.opf", "<package/>" * 50)
        z.writestr("a.xhtml", "<p>a</p>")
    data = bytearray(other.read_bytes())
    data[45:50] = b"\xff" * 5
    other.write_bytes(data)
    assert novel.go([op(1)]).written


def test_a_wrapped_source_line_is_no_line_break():
    assert T.read("<p>one long\n   line<br/>\nnext <i>a<br/>b</i></p><pre>x\ny</pre>")[0][0][1] == [
        ["p", "", "one long line\nnext a\nb", [[19, 22, "i"]]], ["p", "", "x\ny", []]]


def test_an_edited_heading_is_not_escaped_twice():
    assert E._heads('<h3 id="s1">Cats &amp; <i>Dogs</i><br/>x</h3>') == [["s1", "Cats & Dogs x"]]


def test_the_title_of_one_part_is_not_given_to_the_others(novel):
    novel.go([op(n) for n in (1, 2, 3)], settings=PARTS)
    books = [str(novel.path / b) for b in novel.books()]
    for b in books:
        metadata_editor.update_metadata(b, {"title": "Trash of the Count - Part 002", "publisher": "P"})
    got = [metadata_editor.read_metadata(b) for b in books]
    assert [g["title"][-3:] for g in got] == ["001", "002"] and {g["publisher"] for g in got} == {"P"}
    novel.go(settings={"group": "chapter", "split": None})
    b = str(novel.path / novel.books()[0])
    metadata_editor.update_metadata(b, {"title": "Trash of the Count - Chapter 2: A \"B\" & C"})
    assert "Chapter 1" in metadata_editor.read_metadata(b)["title"]
    metadata_editor.update_metadata(b, {"title": "Trash of the Count - Special"})
    assert metadata_editor.read_metadata(b)["title"].endswith("Special")
