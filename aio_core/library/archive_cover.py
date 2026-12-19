"""A cover out of a CBZ or EPUB: the picture a series shows when it has no web
cover, no cover.jpg and no PDF. Used by covers.py's worker; scan.py only looks
for the result (both name it by `scan.cover_archive` + `scan.archive_thumb_path`).

The same code on both platforms, in the core's process. PDFs stay with the host
(`host.pdfThumb`), because rasterizing one needs the platform.

Pillow is imported on first use: the core must not pay for it at boot.
"""

from __future__ import annotations

import io
import os
import re
import zipfile
from typing import Optional

THUMB_WIDTH = 320
# A webtoon page is a strip many screens tall; the card shows its top.
MAX_ASPECT = 1.5
JPEG_QUALITY = 80
MAX_MEMBER_BYTES = 64 * 1024 * 1024  # of one page inside the archive
_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif", ".jxl", ".bmp")
_DIGITS = re.compile(r"([0-9]+)")


def _reading_order(name: str) -> list:
    return [(0, int(p), "") if p.isdigit() else (1, 0, p) for p in _DIGITS.split(name.lower()) if p]


def first_image(names: list, is_epub: bool) -> Optional[str]:
    """The member to show: an EPUB's own cover image (aio-dl.py and
    metadata_editor.py both write EPUB/images/cover.jpg), else the first page."""
    images = [n for n in names
              if n.lower().endswith(_IMAGE_EXTS)
              # _aio/: a chapter's audio/motion resources (aio-dl.py, grep "_aio/").
              and not n.startswith(("_aio/", "__MACOSX/"))]
    if is_epub:
        covers = [n for n in images if n.rsplit("/", 1)[-1].lower().startswith("cover")]
        images = covers or images
    return min(images, key=_reading_order, default=None)


def _image_module():
    from PIL import Image
    # Decoders that register themselves; absent ones only lose their format.
    for plugin in ("pillow_jxl", "pillow_avif"):
        try:
            __import__(plugin)
        except ImportError:
            pass
    return Image


def make_thumb(archive_path: str, out_path: str) -> None:
    """Write the JPEG thumbnail of *archive_path* to *out_path* (temp name, then
    rename: a scan never shows a half-written one). Raises when the archive has
    no picture Pillow can read."""
    with zipfile.ZipFile(archive_path) as zf:
        name = first_image(zf.namelist(), archive_path.lower().endswith(".epub"))
        if name is None:
            raise ValueError("no image in the archive")
        if zf.getinfo(name).file_size > MAX_MEMBER_BYTES:
            raise ValueError(f"{name} is too large for a cover")
        data = zf.read(name)
    with _image_module().open(io.BytesIO(data)) as img:
        # JPEG only: decode at the smallest scale that still covers the thumb.
        img.draft("RGB", (THUMB_WIDTH, THUMB_WIDTH))
        w, h = img.size
        top = img.crop((0, 0, w, min(h, max(1, int(w * MAX_ASPECT)))))
    if top.mode in ("RGBA", "LA", "PA") or "transparency" in top.info:
        rgba = top.convert("RGBA")
        top = _image_module().new("RGB", rgba.size, "white")
        top.paste(rgba, mask=rgba.getchannel("A"))
    else:
        top = top.convert("RGB")
    top.thumbnail((THUMB_WIDTH, int(THUMB_WIDTH * MAX_ASPECT) + 1))
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    tmp = f"{out_path}.{os.getpid()}.tmp"
    try:
        top.save(tmp, "JPEG", quality=JPEG_QUALITY)
        os.replace(tmp, out_path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
