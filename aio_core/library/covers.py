"""Library covers: the thumb-cache folder (`<userData>/thumb-cache`), filled in
the background after a scan answered. Port of library.js's cover half
(library.js was deleted in P3; git 1d8e8b5).

Three families share the folder, each named by an MD5 (scan.cache_path, scan.archive_thumb_path):
  cover_<md5 of the cover URL>.jpg  official covers from `seriesMeta.cover`;
  <md5 of the PDF path>.jpg         page 1 of a PDF, rendered by the HOST
                                    (`host.pdfThumb`: mupdf on Electron main,
                                    as before; it cannot load in a worker
                                    from the asar, see hash-pool.js).
  arc_<md5 of the archive path>_<mtime>.jpg  the first page of a CBZ/EPUB, when
                                    the series has nothing else (archive_cover.py;
                                    the old desktop app showed initials).
Order per scan: web covers first, then PDF and archive thumbs for the series
that still have no picture. Every success is a `library.thumb`
event (renderer channel library-thumb-ready). One worker thread for all
scans: a refresh while covers download queues behind them instead of
starting a second downloader on the same files.

Departures from library.js (plan D-P3-1 and §15.4):
- a redirected cover is stored under its ORIGINAL URL; library.js recursed
  with the redirect target as the key, so the scan (which looks up the
  original) never found it and re-downloaded it on every scan;
- the file is written to a temp name and renamed, so a scan never shows a
  half-written cover;
- no system proxy (Node's https.get used none either).

Read by: aio_core/library/service.py.
"""

from __future__ import annotations

import os
import queue as _q
import sys
import threading
import traceback
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from .. import jsval
from .archive_cover import make_thumb
from .scan import archive_thumb_path, cache_key_hash, cache_path, cover_archive

COVER_REQUEST_HEADERS = {
    # What sites/mangadex.py configure_session sends; several manga CDNs refuse
    # a request without a User-Agent.
    "User-Agent": "AIO-Webtoon-Downloader/1.0 (+https://github.com/Thundia2/AIO-Webtoon-Downloader)",
    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.5",
}
COVER_MAX_REDIRECTS = 3
COVER_TIMEOUT_S = 15
PDF_THUMB_TIMEOUT_S = 180
_REDIRECTS = (301, 302, 303, 307, 308)


def cleanup_orphan_covers(entries: list, thumb_cache_dir: str) -> int:
    """Delete cover_*.jpg files no entry's seriesMeta.cover names any more."""
    if not thumb_cache_dir or not os.path.isdir(thumb_cache_dir):
        return 0
    referenced = set()
    for e in entries:
        cover = jsval.get(e.get("seriesMeta"), "cover")
        if isinstance(cover, str) and cover:
            referenced.add("cover_" + cache_key_hash(cover) + ".jpg")
    removed = 0
    try:
        names = os.listdir(thumb_cache_dir)
    except OSError:
        return 0
    for f in names:
        if not f.startswith("cover_") or not f.endswith(".jpg") or f in referenced:
            continue
        try:
            os.unlink(os.path.join(thumb_cache_dir, f))
            removed += 1
        except OSError:
            pass
    return removed


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):  # noqa: D401 - handled by download_cover
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def _referer(url: str) -> str:
    # pstatic/webtoons cover CDNs refuse a request without the webtoons Referer;
    # anything else gets its own origin (WHATWG `new URL(u).origin`: lowercase
    # host, the port only when it is not the scheme's default).
    try:
        p = urllib.parse.urlsplit(url)
        default = {"http": 80, "https": 443}.get(p.scheme.lower())
        port = p.port
        origin = (f"{p.scheme.lower()}://{p.hostname}{'' if port in (None, default) else f':{port}'}"
                  if p.hostname else None)
    except ValueError:
        origin = None
    if origin is None:
        return "https://www.webtoons.com/"
    lowered = url.lower()
    return "https://www.webtoons.com/" if ("pstatic.net" in lowered or "webtoon" in lowered) else origin + "/"


def _request_url(url: str) -> str:
    """*url* as a browser would send it: ledgers hold covers as scraped, with raw
    spaces or Korean file names, which urllib refuses. Existing %-escapes stay."""
    p = urllib.parse.urlsplit(url.strip())
    host = p.hostname or ""
    if not host.isascii():
        host = host.encode("idna").decode("ascii")
        netloc = host if p.port is None else f"{host}:{p.port}"
    else:
        netloc = p.netloc
    keep = "%!$&'()*+,;=:@/~[]"
    return urllib.parse.urlunsplit((p.scheme, netloc, urllib.parse.quote(p.path, safe=keep),
                                    urllib.parse.quote(p.query, safe=keep + "?"), ""))


def download_cover(cover_url: str, thumb_cache_dir: str, opener=_OPENER) -> str:
    """The cached cover for *cover_url*, downloading it when missing. Raises on
    any failure (non-200, >3 redirects, <100 bytes, timeout)."""
    os.makedirs(thumb_cache_dir, exist_ok=True)
    dest = cache_path(thumb_cache_dir, cover_url, "cover_")
    if os.path.exists(dest):
        return dest
    url = cover_url
    for _hop in range(COVER_MAX_REDIRECTS + 1):
        if not url.lower().startswith(("http://", "https://")):
            raise ValueError(f"not an http(s) URL: {url}")
        url = _request_url(url)
        req = urllib.request.Request(url, headers={**COVER_REQUEST_HEADERS, "Referer": _referer(url)})
        try:
            resp = opener.open(req, timeout=COVER_TIMEOUT_S)
        except urllib.error.HTTPError as e:
            resp = e  # an HTTPError is the response for a 3xx/4xx/5xx
        with resp:
            status = resp.status if hasattr(resp, "status") else resp.code
            if status in _REDIRECTS:
                location = resp.headers.get("Location")
                if not location:
                    raise RuntimeError(f"HTTP {status} for {url} (no Location header)")
                # http.client reads headers as latin-1; a raw UTF-8 Location comes out garbled.
                try:
                    location = location.encode("latin-1").decode("utf-8")
                except UnicodeError:
                    pass
                url = urllib.parse.urljoin(url, location)
                continue
            if status != 200:
                raise RuntimeError(f"HTTP {status} for {url}")
            data = resp.read()
        if len(data) < 100:
            raise RuntimeError("Downloaded image too small")
        tmp = f"{dest}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(data)
        os.replace(tmp, dest)
        return dest
    raise RuntimeError(f"Too many redirects (>{COVER_MAX_REDIRECTS}) following {cover_url}")


class CoverWorker:
    """One thread that runs each scan's cover batch in turn."""

    def __init__(self, thumb_cache_dir: str, notify: Callable[[str, Any], None],
                 request: Callable[[str, Any], Any], download: Callable[[str, str], str] = download_cover,
                 prepare_images: Callable[[], None] = lambda: None):
        """prepare_images: called before each cover from an archive (aio_core/service.py, grep _once)."""
        self._dir = thumb_cache_dir
        self._notify = notify
        self._request = request
        self._download = download
        self._prepare_images = prepare_images
        self._mail: "_q.Queue[Optional[list]]" = _q.Queue()
        self._thread = threading.Thread(target=self._loop, name="aio-core-covers", daemon=True)
        self._thread.start()

    def submit(self, entries: list) -> None:
        """Queue the covers a scan's entries still lack (main.js scan-library's selection)."""
        web = [(jsval.get(e["seriesMeta"], "cover"), e["folderPath"]) for e in entries
               if jsval.truthy(jsval.get(e["seriesMeta"], "cover")) and not e["webCoverCached"]]
        pdf = [(e["coverPdfPath"], e["folderPath"]) for e in entries if e["coverPdfPath"] and not e["thumbPath"]]
        archives = [(cover_archive(e), e["folderPath"]) for e in entries if not e["thumbPath"] and cover_archive(e)]
        if web or pdf or archives:
            self._mail.put([web, pdf, archives])

    def stop(self) -> None:
        self._mail.put(None)

    def _loop(self) -> None:
        while True:
            batch = self._mail.get()
            if batch is None:
                return
            try:
                self._run(*batch)
            except Exception:  # noqa: BLE001 - one bad batch must not end the worker
                print(f"[library] cover batch failed:\n{traceback.format_exc()}", file=sys.stderr, flush=True)

    def _run(self, web: list, pdf: list, archives: list) -> None:
        covered = set()
        for url, folder in web:
            try:
                path = self._download(url, self._dir)
            except Exception as e:  # noqa: BLE001 - library.js logged and went on
                print(f"[library] cover download failed for {url}: {e}", file=sys.stderr, flush=True)
                continue
            covered.add(folder)
            self._notify("library.thumb", {"folderPath": folder, "thumbPath": path})
        for pdf_path, folder in pdf:
            if folder in covered:
                continue
            out = cache_path(self._dir, pdf_path)
            try:
                if not os.path.exists(out):
                    os.makedirs(self._dir, exist_ok=True)
                    self._request("host.pdfThumb", {"pdfPath": pdf_path, "outPath": out}).result(PDF_THUMB_TIMEOUT_S)
            except Exception as e:  # noqa: BLE001
                print(f"[library] thumbnail failed for {pdf_path}: {e}", file=sys.stderr, flush=True)
                continue
            self._notify("library.thumb", {"folderPath": folder, "thumbPath": out})
        for path, folder in archives:
            if folder in covered:
                continue
            try:
                out = archive_thumb_path(self._dir, path)
                if not os.path.exists(out):
                    self._prepare_images()
                    make_thumb(path, out)
                    self._drop_older(out)
            except Exception as e:  # noqa: BLE001 - the card keeps its initials
                print(f"[library] no cover from {path}: {e}", file=sys.stderr, flush=True)
                continue
            self._notify("library.thumb", {"folderPath": folder, "thumbPath": out})

    def _drop_older(self, thumb: str) -> None:
        """Delete the pictures made from earlier states of *thumb*'s archive."""
        name = os.path.basename(thumb)
        family = name.rsplit("_", 1)[0] + "_"
        try:
            for f in os.listdir(self._dir):
                if f.startswith(family) and f != name:
                    os.unlink(os.path.join(self._dir, f))
        except OSError:
            pass  # only disk space; the next one tries again
