from __future__ import annotations

import builtins as _builtins
import html as _html
import os
import random
import re
import sys
import time
from typing import Dict, List, Optional
from urllib.parse import urljoin, urlparse

from .base import BaseSiteHandler, SearchHit, SiteBusyError, SiteComicContext
# _CURL_CFFI_AVAILABLE gates SUPPORTS_FAST_DOWNLOAD (curl_cffi async image path
# lives on BaseSiteHandler.fast_download_images). Re-exported for back-compat
# with anything that grepped this symbol on mangafire.py historically.
from .base import _CURL_CFFI_AVAILABLE  # noqa: F401
from . import mangafire_vrf


# ---------------------------------------------------------------------------
# MangaFire handler — mangafire.to (Vite SPA on a JSON API, `/api/v2` since the
# 2026-12-03 redeploy).
#
# What this module owns: the mangafire.to site handler — mapping the API's
# JSON onto the app's comic/chapter/volume/search shapes. It does NOT talk to
# the API itself: every read goes through sites/mangafire_vrf.py (grep
# api_get_many), which reads in a browser page using the site's own exported
# request signer and response decoder. Read that file's header for why.
#
# WHY EVERY READ NEEDS THE BROWSER (all three are true today, any one would do):
#   * every call needs a `vrf=` token minted by the site's VM-obfuscated
#     signer, and tokens now expire within ~10-20 minutes;
#   * success bodies are ENCRYPTED (`x-enc: 1`, application/octet-stream) and
#     only the site's exported decoder reads them;
#   * mangafire.to sits behind a Cloudflare Managed Challenge (since
#     ~2026-08-16) that no headless HTTP client passes.
# So there is no plain-HTTP API path any more; `scraper` / `make_request` are
# accepted for the BaseSiteHandler signature and unused for API reads. Images
# are on a separate CDN (`*.mfcdn*.xyz`) that is not challenged and stay on
# the inherited curl_cffi fast path — with a Referer, which that CDN requires.
#
# Failure contract (what callers can assume):
#   * mangafire_vrf.MangaFireReadError — retryable (429, 5xx, network, timeout,
#     undecodable body). Propagates from every download path; aio-dl.py turns
#     any handler exception into a chapter failure the retry / multi-source
#     machinery handles (grep get_chapter_images_failed).
#   * mangafire_vrf.MangaFireSigningError — no reader (no browser, Cloudflare,
#     site signer/decoder not found, token rejected twice, device clock off).
#     Propagates from download paths; search() turns it into "no hits".
#   * Any other non-2xx answer raises MangaFireApiAnswerError (below), except
#     a 404 on a chapter's or volume's page list, which is a genuinely empty
#     item ([]); search() turns that error into "no hits".
#   * A chapter or volume LIST is all-or-nothing: a page that fails raises.
#     A short list would be persisted as the series' chapter set.
#
# Endpoints (all GET, paths relative to the API base the reader discovers):
#   search        /titles?keyword={q}&limit={n}               -> {data[], meta{}}
#   detail        /titles/{hid}                               -> {data{…}}
#   chapter list  /titles/{hid}/chapters?language=&sort=number&order=asc
#                     &page=N&limit=100[&with_total=1]         -> {data[], meta{}}
#                 (limit caps at 100; meta.has_more; with_total adds
#                 meta.total + meta.last_page so pages 2..N go in ONE batch)
#   chapter pages /chapters/{cid}                             -> {data:{pages:{items:[{url,…}]}}}
#   volume list   /titles/{hid}/volumes?language=&page=N      -> {data:[{id,number,name,language,chapter_count}], meta{}}
#                 (paginated like chapters, default limit 30; filtered by
#                 `language` server-side since v2)
#   volume pages  /volumes/{vid}                              -> {data:{pages:{items:[…]}}}
#                 (volume ids and chapter ids are separate id spaces)
#   detail.has_volumes says whether a title has any volume releases at all.
#   Keys are snake_case since v2 (synopsis_html, alt_titles, latest_chapter,
#   created_at, chapter_count); authors/artists/genres carry `name`.
#
# ID model: the URL-facing series id is the short base-36 `hid` (e.g. "dkw",
# "zx3"); chapter and volume ids are base-36 strings too. Reader URLs:
# /title/{hid}-{slug}/chapter/{cid} and /title/{hid}-{slug}/volume/{vid}.
# Old library URLs of the form /manga/{slug}.{hid} 301-redirect to
# /title/{hid}-{slug} AND their hid is preserved, so existing series resume
# with no re-match — see _extract_hid, which parses both URL shapes. The
# library keys downloaded chapters on chapter NUMBERS, so the v2 change of
# chapter ids and reader URLs re-downloads nothing.
#
# Cross-file: BaseSiteHandler.fast_download_images (sites/base.py) consumes the
# List[str] from get_chapter_images + the FAST_DL_* attrs below. The search
# orchestrator (sites/search_orchestrator.py) probes via get_chapter_images.
# ---------------------------------------------------------------------------


# All bare print() calls in this module emit to stderr by default. Why: this
# handler logs progress/diagnostics via plain print(); when called from the
# orchestrator's search-time probe (sites/match_session.py),
# that chatter would otherwise land in stdout — which carries the JSON --search
# output for piped consumers. Explicit file=sys.stdout still opts out.
def _stderr_print(*args, **kwargs):
    kwargs.setdefault("file", sys.stderr)
    return _builtins.print(*args, **kwargs)


print = _stderr_print  # noqa: A001 — intentional shadow of builtins.print


# Optional jittered throttle between API reads. Env var read once at import.
# Default 0.0 → no delay; useful only if the API starts rate-limiting bursts.
# Applied before each read here AND passed into batched reads as gap_s, so a
# batch can't bypass it (sites/mangafire_vrf.py jitters it the same way).
_MF_DELAY_REQUEST: float = 0.0
try:
    _MF_DELAY_REQUEST = float(os.getenv("MANGAFIRE_DELAY_REQUEST", "0.0"))
except Exception:
    pass


def _mf_throttle() -> None:
    if _MF_DELAY_REQUEST <= 0:
        return
    time.sleep(_MF_DELAY_REQUEST * random.uniform(0.7, 1.3))


def _short(s: str, n: int = 220) -> str:
    s = (s or "").replace("\r", " ").replace("\n", " ")
    return s[:n] + ("…" if len(s) > n else "")


def _html_to_text(raw: Optional[str]) -> Optional[str]:
    """Flatten MangaFire's `synopsis_html` (contains <br>, <b>, <a>, &quot;, …)
    into plain text for the `desc` field. Kept dependency-free (no bs4) since
    the rest of the handler is pure JSON."""
    if not raw:
        return None
    s = re.sub(r"(?i)<\s*br\s*/?>", "\n", raw)
    s = re.sub(r"(?i)</\s*(?:p|div|li)\s*>", "\n", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = _html.unescape(s)
    s = re.sub(r"[ \t]+\n", "\n", s)
    s = re.sub(r"\n{3,}", "\n\n", s).strip()
    return s or None


class MangaFireApiAnswerError(RuntimeError):
    """The API answered, but not with data: a 4xx other than an allowed 404
    (retryable failures are mangafire_vrf.MangaFireReadError instead).
    Its own type so search() can keep its pre-v2 contract — a 4xx means "no
    hits", not "site down" — without also swallowing unrelated RuntimeErrors.
    ``status`` is the HTTP status."""

    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


class MangaFireSiteHandler(BaseSiteHandler):
    name = "mangafire"
    domains = ("mangafire.to",)

    # A chapter's page list is one in-page API read (~100-200 ms once the
    # reader is up), not a page render, so the orchestrator may probe at full
    # breadth for an accurate image-quality signal.
    EXPENSIVE_PROBE = False

    # Opt into BaseSiteHandler.fast_download_images (curl_cffi async + HTTP/2).
    SUPPORTS_FAST_DOWNLOAD = _CURL_CFFI_AVAILABLE
    # The image CDN (`*.mfcdn*.xyz`) answers 403 WITHOUT a Referer and 200 with
    # this one (measured 2026-12-03) — load-bearing, not defensive. UA pins a
    # current desktop Chrome; impersonate profile (JA3/JA4) comes from base.
    FAST_DL_REFERER_FROM = "https://mangafire.to/"
    FAST_DL_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    )

    _BASE_URL = "https://mangafire.to"

    # Set once by _warn_signing_unavailable_once; class-level so the suppression
    # spans every handler instance the search fan-out creates.
    _signing_warned = False

    # Rows per chapter-list page: the server's cap. Volume lists use the
    # server's default (30) — a cap for that endpoint was never measured.
    _CHAPTER_PAGE_LIMIT = 100
    # Backstop on list pagination (≈50k chapters at 100 a page). Reaching it
    # raises rather than returning what was read: see _api_get_all.
    _MAX_LIST_PAGES = 500

    # When both an "official" and an "unofficial" scan exist for the same
    # chapter number (common), keep this one; fall back to the other when the
    # preferred type is absent (e.g. newest chapters often only have
    # unofficial). Overridable via env MANGAFIRE_CHAPTER_TYPE. Both types serve
    # real pages — this is a quality/consistency choice, not availability.
    _DEFAULT_CHAPTER_TYPE = "official"

    # MangaFire status strings → the app's conventional labels.
    _STATUS_MAP = {
        "releasing": "Ongoing",
        "finished": "Completed",
        "on_hiatus": "Hiatus",
        "discontinued": "Cancelled",
        "not_yet_released": "Upcoming",
    }

    # ----------------------------- session -----------------------------

    def configure_session(self, scraper, args) -> None:
        # This scraper now only fetches images (API reads go through the
        # browser reader). The Referer is what the image CDN requires; the
        # other headers match the site and the CDN ignores them.
        scraper.headers.update(
            {
                "Referer": self._BASE_URL + "/",
                "User-Agent": self.FAST_DL_USER_AGENT,
                "X-Requested-With": "XMLHttpRequest",
                "Accept": "application/json",
            }
        )

    # ----------------------------- helpers -----------------------------

    def _extract_hid(self, url: str) -> str:
        """Return the short base-36 series id (hid) from any MangaFire URL.

        Handles both schemes:
          new:  /title/{hid}-{slug}[/chapter/{cid}]  -> hid before the first '-'
          old:  /manga/{slug}.{hid}                -> hid after the last '.'
        hids are [a-z0-9] and never contain '-', so the split is unambiguous.
        Old library URLs still resolve because their hid was preserved on the
        relaunch (and the old URL 301-redirects anyway)."""
        path = urlparse(url or "").path
        m = re.match(r"^/title/([^/?#-]+)-", path)
        if m:
            return m.group(1)
        m = re.match(r"^/title/([^/?#-]+)/?$", path)  # bare /title/{hid}
        if m:
            return m.group(1)
        if "." in path:
            return path.split(".")[-1].split("/")[0]
        return ""

    @staticmethod
    def _busy(exc: Optional[Exception]) -> SiteBusyError:
        """search()'s contention outcome. Raised rather than returned as [] so
        the orchestrator can tell "another AIO process had the browser" from "no
        matches" and from "site down" — the first must neither strike the site
        nor count toward recommending it be disabled (see SiteBusyError).
        Raising does not reach the ProbeFailureCache: _run_one catches this type
        before its generic failure branch."""
        detail = f": {exc}" if exc else ""
        return SiteBusyError(
            "MangaFire skipped — another AIO process was using its browser and "
            f"the temporary-profile fallback did not get through{detail}",
            reason="profile_busy",
        )

    def _warn_signing_unavailable_once(self, exc: Exception) -> None:
        """One warning per process. Search fan-out probes several candidates and
        the orchestrator may retry, so an un-suppressed message would repeat
        dozens of times for a single missing dependency."""
        if getattr(type(self), "_signing_warned", False):
            return
        type(self)._signing_warned = True
        print(f"[!] MangaFire: skipping search — {exc}")

    # ----------------------------- API reads -----------------------------
    # The only code here that calls the reader in sites/mangafire_vrf.py
    # (search() also catches its exception types). Every caller below gets a
    # decoded JSON dict or an exception; none of them sees a status code
    # (contract: module header, "Failure contract").

    def _result_payload(
        self, result: Dict, path: str, *, label: str, missing_ok: bool = False
    ) -> Optional[Dict]:
        """The decoded body of one reader result, or None for an allowed 404.

        mangafire_vrf.api_get_many has already raised for everything a retry
        could fix (429, 5xx, network, undecodable), so what reaches here is an
        answer: 2xx, or a 4xx the server means. A 4xx other than an allowed 404
        raises: a None here would read as "no more rows" to a list caller."""
        status = int(result.get("status") or 0)
        data = result.get("data")
        if 200 <= status < 300 and isinstance(data, dict):
            return data
        if status == 404 and missing_ok:
            print(f"[!] MangaFire {label}: not found ({path}).")
            return None
        detail = result.get("message") or result.get("code") or _short(str(result.get("text") or data or ""), 160)
        raise MangaFireApiAnswerError(
            f"MangaFire {label}: HTTP {status} for {path}: {detail}", status=status
        )

    def _api_get(
        self, path: str, pairs: List[tuple], *, label: str, missing_ok: bool = False
    ) -> Optional[Dict]:
        """GET one API path (relative to the API base, e.g. `/titles/zx3`) and
        return its decoded JSON body. `pairs` is the ordered query params.
        Raises per the module header's failure contract; None only for a 404
        when `missing_ok`."""
        _mf_throttle()
        result = mangafire_vrf.api_get(path, pairs)
        return self._result_payload(result, path, label=label, missing_ok=missing_ok)

    def _api_get_all(
        self, path: str, pairs: List[tuple], *, label: str, limit: Optional[int] = None
    ) -> List[Dict]:
        """Every row of a paginated list endpoint (`{data: [...], meta:
        {has_more, last_page?}}`), in server order. All-or-nothing: any page
        that fails raises, so a caller never persists a truncated list.

        Page 1 asks for `with_total=1`, which adds meta.last_page; pages
        2..last_page then go in ONE batched browser round-trip (user decision
        D2, plan sync-temp/plans/mangafire-v2-api.md). If the list grew while
        we read it (a chapter uploaded mid-read) the last page still says
        has_more, so reading continues one page at a time until it doesn't —
        the same loop that serves a server that stops sending last_page."""
        base = list(pairs) + ([("limit", limit)] if limit else [])
        first = self._api_get(path, base + [("page", 1), ("with_total", 1)], label=f"{label} p1")
        rows: List[Dict] = [x for x in (first.get("data") or []) if isinstance(x, dict)]
        meta = first.get("meta") or {}
        page = 1
        last_page = meta.get("last_page")
        if meta.get("has_more") and isinstance(last_page, int) and last_page > 1:
            if last_page > self._MAX_LIST_PAGES:
                raise RuntimeError(
                    f"MangaFire {label}: {last_page} pages exceeds the {self._MAX_LIST_PAGES}-page backstop"
                )
            specs = [(path, base + [("page", n)]) for n in range(2, last_page + 1)]
            _mf_throttle()
            results = mangafire_vrf.api_get_many(specs, gap_s=_MF_DELAY_REQUEST)
            for (spec_path, spec_pairs), result in zip(specs, results):
                body = self._result_payload(result, spec_path, label=f"{label} p{spec_pairs[-1][1]}")
                rows.extend(x for x in (body.get("data") or []) if isinstance(x, dict))
                meta = body.get("meta") or {}
            page = last_page
        while meta.get("has_more"):
            page += 1
            if page > self._MAX_LIST_PAGES:
                raise RuntimeError(
                    f"MangaFire {label}: still has_more after {self._MAX_LIST_PAGES} pages"
                )
            body = self._api_get(path, base + [("page", page)], label=f"{label} p{page}")
            rows.extend(x for x in (body.get("data") or []) if isinstance(x, dict))
            meta = body.get("meta") or {}
        return rows

    @staticmethod
    def _page_urls(payload: Optional[Dict]) -> List[str]:
        """Image URLs from a chapter/volume detail body. v2 nests them one
        level down (`data.pages.items[]`). None (an allowed 404) → []."""
        data = (payload or {}).get("data")
        pages = data.get("pages") if isinstance(data, dict) else None
        items = pages.get("items") if isinstance(pages, dict) else None
        if not isinstance(items, list):
            return []
        return [
            p["url"]
            for p in items
            if isinstance(p, dict) and isinstance(p.get("url"), str) and p.get("url")
        ]

    def _map_status(self, raw) -> Optional[str]:
        if not raw:
            return None
        return self._STATUS_MAP.get(str(raw).lower(), str(raw).replace("_", " ").title())

    @staticmethod
    def _fmt_num(num) -> str:
        """Format a chapter `number` (JSON int or float) as the `chap` string.
        Integer-valued -> "1187"; fractional -> "24.1" (no trailing zeros)."""
        try:
            f = float(num)
        except (TypeError, ValueError):
            return str(num).strip()
        if f.is_integer():
            return str(int(f))
        return ("%f" % f).rstrip("0").rstrip(".")

    @staticmethod
    def _num_sort_key(chap: str):
        try:
            return (0, float(chap))
        except (TypeError, ValueError):
            return (1, 0.0)

    def _chapter_type_preference(self) -> str:
        v = (os.getenv("MANGAFIRE_CHAPTER_TYPE", "") or "").strip().lower()
        return v if v in ("official", "unofficial") else self._DEFAULT_CHAPTER_TYPE

    def _prefer_chapter(self, new: Dict, cur: Dict) -> bool:
        """True if `new` should replace `cur` as the kept entry for a chapter
        number. Prefers the configured type; within the same type keeps the
        newer created_at."""
        pref = self._chapter_type_preference()
        new_t = (new.get("type") or "").lower()
        cur_t = (cur.get("type") or "").lower()
        if new_t == pref and cur_t != pref:
            return True
        if cur_t == pref and new_t != pref:
            return False
        return int(new.get("created_at") or 0) > int(cur.get("created_at") or 0)

    # ----------------------------- context -----------------------------

    def fetch_comic_context(self, url: str, scraper, make_request) -> SiteComicContext:
        hid = self._extract_hid(url)
        if not hid:
            raise RuntimeError(f"MangaFire: could not extract series id from URL: {url}")

        data = self._api_get(f"/titles/{hid}", [], label="detail", missing_ok=True)
        payload = data.get("data") if isinstance(data, dict) else None
        if not isinstance(payload, dict) or not payload:
            raise RuntimeError(f"MangaFire: empty/invalid detail for hid={hid} ({url})")

        def _names(key: str) -> List[str]:
            return [
                str(x.get("name")).strip()
                for x in (payload.get(key) or [])
                if isinstance(x, dict) and x.get("name")
            ]

        title = (payload.get("title") or "").strip() or "Unknown Title"
        slug = payload.get("slug") or ""
        poster = payload.get("poster") or {}
        cover = poster.get("large") or poster.get("medium") or poster.get("small")
        alt_names = [t.strip() for t in (payload.get("alt_titles") or []) if isinstance(t, str) and t.strip()]
        languages = [l for l in (payload.get("languages") or []) if isinstance(l, str) and l]
        year = payload.get("year") if isinstance(payload.get("year"), int) else None
        canonical_url = urljoin(self._BASE_URL, payload.get("url") or f"/title/{hid}-{slug}")

        comic = {
            "hid": hid,
            "title": title,
            "slug": slug,
            "desc": _html_to_text(payload.get("synopsis_html")),
            "cover": cover,
            "authors": _names("authors"),
            "artists": _names("artists"),
            "genres": _names("genres"),
            "status": self._map_status(payload.get("status")),
            "url": canonical_url,
            # Stashed for get_chapters + any downstream language selection.
            "_languages": languages,
            # Read by has_volumes / get_volumes so a title without volumes
            # costs no volume request. None when the detail omits the field.
            "_has_volumes": (
                bool(payload["has_volumes"]) if "has_volumes" in payload else None
            ),
        }
        if year is not None:
            comic["year"] = year
        if alt_names:
            comic["alt_names"] = alt_names

        return SiteComicContext(comic=comic, title=title, identifier=hid, soup=None)

    # ----------------------------- chapters -----------------------------

    def get_chapters(self, context: SiteComicContext, scraper, language: str, make_request) -> List[Dict]:
        """Every chapter number once, ascending. Raises when any list page
        fails (never returns a partial list: see _api_get_all)."""
        hid = context.identifier
        if not hid:
            return []
        slug = (context.comic or {}).get("slug") or ""
        lang = (language or "en").strip() or "en"

        raw = self._api_get_all(
            f"/titles/{hid}/chapters",
            [("language", lang), ("sort", "number"), ("order", "asc")],
            label="chapters",
            limit=self._CHAPTER_PAGE_LIMIT,
        )

        # The list carries one row per release, so a number can appear more
        # than once (official + unofficial scans). Keep one per number.
        chosen: Dict[str, Dict] = {}
        for it in raw:
            if it.get("number") is None or it.get("id") is None:
                continue
            key = self._fmt_num(it.get("number"))
            cur = chosen.get(key)
            if cur is None or self._prefer_chapter(it, cur):
                chosen[key] = it

        chapters: List[Dict] = []
        for it in chosen.values():
            cid = it.get("id")
            chap = self._fmt_num(it.get("number"))
            name = (it.get("name") or "").strip() or f"Chapter {chap}"
            chapters.append(
                {
                    "hid": str(cid),  # base-36 chapter id → get_chapter_images
                    "chap": chap,
                    "title": name,
                    "url": f"{self._BASE_URL}/title/{hid}-{slug}/chapter/{cid}",
                    "uploaded": int(it.get("created_at") or 0),
                    "type": it.get("type"),
                }
            )
        chapters.sort(key=lambda c: self._num_sort_key(c["chap"]))
        return chapters

    # ----------------------------- images -----------------------------

    def get_chapter_images(self, chapter: Dict, scraper, make_request) -> List[str]:
        """Page image URLs, or [] for a chapter the API says does not exist
        (404). Read failures raise (module header, "Failure contract")."""
        cid = chapter.get("hid")
        if not cid:
            print("[!] Chapter missing id; cannot fetch images.")
            return []
        return self._page_urls(
            self._api_get(f"/chapters/{cid}", [], label=f"pages {cid}", missing_ok=True)
        )

    # ----------------------------- volumes -----------------------------
    # Native volume releases. Callers go through BaseSiteHandler.list_volumes /
    # get_item_images, never these two directly (see the contract in
    # sites/base.py, grep _ITEM_KIND_VOLUME).

    def has_volumes(self, context: SiteComicContext) -> Optional[bool]:
        return (context.comic or {}).get("_has_volumes")

    def get_volumes(self, context: SiteComicContext, scraper, language: str, make_request) -> List[Dict]:
        hid = context.identifier
        if not hid or self.has_volumes(context) is False:
            return []
        slug = (context.comic or {}).get("slug") or ""
        lang = (language or "en").strip().lower() or "en"
        items = self._api_get_all(
            f"/titles/{hid}/volumes", [("language", lang)], label="volumes"
        )
        volumes: List[Dict] = []
        for it in items:
            if it.get("id") is None or it.get("number") is None:
                continue
            # The server filters on `language`; this check only keeps a server
            # that stops filtering from mixing languages into one volume list.
            # An item with no language field is kept: dropping it would hide a
            # real release.
            item_lang = str(it.get("language") or "").strip().lower()
            if item_lang and item_lang != lang:
                continue
            vid = it.get("id")
            num = self._fmt_num(it.get("number"))
            volumes.append(
                {
                    "hid": str(vid),  # volume id → get_volume_images
                    "chap": num,
                    "title": (it.get("name") or "").strip() or f"Volume {num}",
                    "url": f"{self._BASE_URL}/title/{hid}-{slug}/volume/{vid}",
                    "chapter_count": it.get("chapter_count"),
                }
            )
        volumes.sort(key=lambda v: self._num_sort_key(v["chap"]))
        return volumes

    def get_volume_images(self, volume: Dict, scraper, make_request) -> List[str]:
        vid = volume.get("hid")
        if not vid:
            print("[!] Volume missing id; cannot fetch images.")
            return []
        return self._page_urls(
            self._api_get(f"/volumes/{vid}", [], label=f"volume pages {vid}", missing_ok=True)
        )

    # ----------------------------- search -----------------------------

    def search(
        self,
        query: str,
        scraper,
        make_request,
        *,
        language: str = "en",
        limit: int = 20,
    ) -> List[SearchHit]:
        clean = (query or "").strip()
        if not clean:
            return []
        try:
            n_limit = max(1, int(limit))
        except (TypeError, ValueError):
            n_limit = 20

        # No reader degrades to "no hits", never an exception. WHY: the
        # orchestrator's persistent ProbeFailureCache (sites/search_orchestrator.py
        # :_run_one -> record_failure, threshold 2, TTL 1h) would blocklist
        # mangafire.to for an hour after two raised searches — and if the user
        # then installs the browser dependency they'd still be locked out. Same
        # deliberate override of base.py:search's "let errors propagate" rule
        # that sites/comix.py:search makes, for the same reason.
        #
        # A RETRYABLE read failure (MangaFireReadError: 429, 5xx, network)
        # still propagates, as a make_request HTTP error did before the API
        # moved into the browser: that IS the site being down. Any other 4xx
        # (MangaFireApiAnswerError) is "no hits", as it was then.
        #
        # Raised ON PURPOSE either way: SiteBusyError, when another AIO process
        # held the browser profile (mangafire_vrf.profile_contended). On the
        # temporary profile a failure is typically a Cloudflare check only the
        # shared profile's saved session passes — contention, not the site.
        # The orchestrator catches that type before its ProbeFailureCache
        # branch, so it costs no blocklist strike.
        try:
            data = self._api_get(
                "/titles", [("keyword", clean), ("limit", n_limit)], label="search"
            )
        except mangafire_vrf.MangaFireSigningError as e:
            if mangafire_vrf.profile_contended():
                raise self._busy(e) from e
            self._warn_signing_unavailable_once(e)
            return []
        except mangafire_vrf.MangaFireReadError as e:
            if mangafire_vrf.profile_contended():
                raise self._busy(e) from e
            raise
        except MangaFireApiAnswerError as e:
            print(f"[!] {e}")
            return []
        items = data.get("data") if isinstance(data, dict) else None
        if not isinstance(items, list) or not items:
            return []

        hits: List[SearchHit] = []
        seen: set = set()
        total = len(items)
        for idx, it in enumerate(items):
            if len(hits) >= n_limit:
                break
            if not isinstance(it, dict):
                continue
            title = (it.get("title") or "").strip()
            rel = it.get("url") or ""
            if not title or not rel:
                continue
            abs_url = urljoin(self._BASE_URL, rel).split("?")[0].split("#")[0]
            if abs_url in seen:
                continue
            seen.add(abs_url)

            poster = it.get("poster") or {}
            cover = poster.get("large") or poster.get("medium") or poster.get("small")

            hint: Optional[int] = None
            latest = it.get("latest_chapter")
            try:
                if latest is not None:
                    hint = int(float(latest))
            except (TypeError, ValueError):
                hint = None

            year = it.get("year") if isinstance(it.get("year"), int) else None
            raw_score = max(0.05, 1.0 - (idx / max(1, total)))

            hits.append(
                SearchHit(
                    site=self.name,
                    title=title,
                    url=abs_url,
                    cover=cover,
                    # v2 list rows carry no alt titles; the detail read does.
                    alt_titles=[],
                    year=year,
                    language=language if language and language.lower() != "all" else None,
                    chapter_count_hint=hint,
                    raw_score=raw_score,
                    # MangaFire is an aggregator, not an official publisher.
                    is_official=False,
                )
            )
        return hits
