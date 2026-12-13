"""aio_core/library/archive_cover.py: a series with no web cover, cover.jpg or PDF
shows the first page of its first CBZ/EPUB, found again by the next scan."""

from __future__ import annotations

import io
import os
import time
import zipfile

import pytest
from PIL import Image

from aio_core.library import archive_cover as ac
from aio_core.library.scan import archive_thumb_path
from aio_core.library.service import Library
from aio_core.service import _once


def picture(color, size=(80, 120), fmt="JPEG", mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, color).save(out, fmt)
    return out.getvalue()


def archive(path, members):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with zipfile.ZipFile(path, "w") as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return path


def near(pixel, want):
    return all(abs(a - b) < 12 for a, b in zip(pixel, want))


@pytest.mark.parametrize("names,is_epub,want", [
    (["10.jpg", "2.jpg", "ComicInfo.xml"], False, "2.jpg"),
    (["Chapter_10/0001.jpg", "Chapter_2/0002.png", "Chapter_2/0001.png"], False, "Chapter_2/0001.png"),
    (["0001.jpg", "0000_cover.jpg"], False, "0000_cover.jpg"),
    (["_aio/a.png", "__MACOSX/0.jpg", "0001.webp"], False, "0001.webp"),
    (["EPUB/images/c1_0001.jpg", "EPUB/images/cover.jpg"], True, "EPUB/images/cover.jpg"),
    (["EPUB/images/c1_0002.jpg", "EPUB/images/c1_0001.jpg"], True, "EPUB/images/c1_0001.jpg"),
    (["ComicInfo.xml"], False, None),
])
def test_which_member_is_the_cover(names, is_epub, want):
    assert ac.first_image(names, is_epub) == want


def test_a_long_strip_is_cut_to_its_top_and_shrunk(tmp_path):
    strip = Image.new("RGB", (800, 12000), (0, 0, 255))
    strip.paste((255, 0, 0), (0, 0, 800, 1200))
    data = io.BytesIO()
    strip.save(data, "PNG")
    out = str(tmp_path / "cache" / "t.jpg")
    ac.make_thumb(archive(str(tmp_path / "a.cbz"), {"1.png": data.getvalue()}), out)
    with Image.open(out) as img:
        assert img.format == "JPEG" and img.size == (320, 480)
        assert near(img.getpixel((160, 10)), (255, 0, 0)) and near(img.getpixel((160, 470)), (255, 0, 0))


@pytest.mark.parametrize("fmt,mode,color", [("PNG", "RGBA", (0, 0, 0, 0)), ("WEBP", "RGB", (255, 255, 255)),
                                            ("PNG", "L", 255)])
def test_other_formats_and_transparency_become_a_white_jpeg(tmp_path, fmt, mode, color):
    out = str(tmp_path / "t.jpg")
    ac.make_thumb(archive(str(tmp_path / "a.cbz"), {"1.img.png": picture(color, fmt=fmt, mode=mode)}), out)
    with Image.open(out) as img:
        assert img.mode == "RGB" and near(img.getpixel((5, 5)), (255, 255, 255))


def test_a_bad_archive_leaves_no_file(tmp_path):
    bad = tmp_path / "a.cbz"
    bad.write_bytes(b"not a zip")
    out = tmp_path / "c" / "t.jpg"
    with pytest.raises(zipfile.BadZipFile):
        ac.make_thumb(str(bad), str(out))
    with pytest.raises(Exception):
        ac.make_thumb(archive(str(tmp_path / "b.cbz"), {"1.jpg": b"junk"}), str(out))
    assert not out.parent.exists() or not os.listdir(out.parent)


def _collate(groups):
    ranks = []
    for g in groups:
        strings = g["strings"] if isinstance(g, dict) else g
        order = {s: i for i, s in enumerate(sorted(set(strings), key=ac._reading_order))}
        ranks.append([order[s] for s in strings])
    return ranks


def test_the_scan_queues_it_and_the_next_scan_finds_it(tmp_path, monkeypatch):
    from concurrent.futures import Future

    root = tmp_path / "manga"
    red, blue = picture((255, 0, 0)), picture((0, 0, 255))
    first = archive(str(root / "Cbz" / "Cbz Ch 2.cbz"), {"1.jpg": red})
    archive(str(root / "Cbz" / "Cbz Ch 10.cbz"), {"1.jpg": blue})
    archive(str(root / "HasCover" / "HasCover Ch 1.cbz"), {"1.jpg": blue})
    (root / "HasCover" / "cover.jpg").write_bytes(red)
    (root / "Broken").mkdir()
    (root / "Broken" / "Broken Ch 1.cbz").write_bytes(b"x")
    monkeypatch.setenv("AIO_OUTPUT_DIR", str(root))

    def host(method, params):
        f = Future()
        f.set_result(_collate(params["groups"])) if method == "host.collate" else f.set_exception(RuntimeError(method))
        return f

    events = []
    lib = Library(str(tmp_path / "data"), lambda m, p: events.append((m, p)), host, lambda: str(tmp_path),
                  prepare_images=lambda: events.append(("prepared", None)))
    try:
        scan = lib.methods()["core.library.scan"]
        assert all(e["thumbPath"] is None for e in scan({}).result(10))
        end = time.monotonic() + 10
        while time.monotonic() < end and not any(m == "library.thumb" for m, _ in events):
            time.sleep(0.01)
        thumb = archive_thumb_path(lib.thumb_cache_dir, first)
        order = [m for m, _ in events if m in ("prepared", "library.thumb")]
        assert order[0] == "prepared"  # the host's codec goes in before a picture is opened
        assert [p for m, p in events if m == "library.thumb"] == [
            {"folderPath": str(root / "Cbz"), "thumbPath": thumb}]
        with Image.open(thumb) as img:  # chapter 2, not chapter 10
            assert near(img.convert("RGB").getpixel((5, 5)), (255, 0, 0))
        again = {e["title"]: e["thumbPath"] for e in scan({}).result(10)}
        assert again == {"Cbz": thumb, "HasCover": None, "Broken": None}

        # A cover picked in the metadata editor rewrites the archive: new picture, old one gone.
        archive(first, {"0000_cover.jpg": blue, "1.jpg": red})
        os.utime(first, (time.time() + 5, time.time() + 5))
        assert {e["title"]: e["thumbPath"] for e in scan({}).result(10)}["Cbz"] is None
        edited = archive_thumb_path(lib.thumb_cache_dir, first)
        end = time.monotonic() + 10
        while time.monotonic() < end and (not os.path.exists(edited) or os.path.exists(thumb)):
            time.sleep(0.01)
        with Image.open(edited) as img:
            assert near(img.convert("RGB").getpixel((5, 5)), (0, 0, 255))
        assert not os.path.exists(thumb)
    finally:
        lib.stop()


def test_the_host_prepares_images_once_for_covers_and_edits():
    calls = []
    prepare = _once(lambda: calls.append(1))
    prepare(), prepare()
    assert calls == [1]
    _once(None)()  # the desktop has nothing to prepare
