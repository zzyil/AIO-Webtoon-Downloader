"""Which hosts this process could not read: behind a Cloudflare check it has not
got past, or refused in some other way while it tried to.

Why it exists: handlers swallow a check in many places (a search helper that
reads any refusal as "no hits", a chapter request whose failure means "no
chapters"), so a blocked site used to look like an empty one: an update check
said "up to date", a search said nothing. Raising from the session instead
would be retried by make_request and swallowed by those same handlers. So the
fact is recorded here, and whoever is about to report "nothing" asks first.

Who writes: every shared HTTP session, through watch_session (grep it in
sites/http_session.py); sites/crawlee_utils.py's rescue; sites/mangafire_vrf.py
and sites/playwright_utils.py for checks seen in a page. Who reads: aio-dl.py
--list-chapters (grep _exit_if_check_pending) and sites/search_orchestrator.py
(grep check_names).

Two kinds, kept apart because only one is a person's to fix: a check
(note_check, pending_check), and a rescue that failed for a reason of its own,
such as a dead server behind the check (note_failed; unread returns both).

The last answer wins: a host that answers normally again is off the record.
Process-wide, which is per job (every run is its own process). Imports nothing
of the project: http_session.py loads it into every run, and crawlee_utils
pulls in zendriver.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional, Tuple
from urllib.parse import urlparse

# The `error` / `status` word the update check and the search report it with.
# Cross-file: aio_core/library/update_check.py, aio_core/search.py, SearchTab.jsx.
NEEDS_CHECK = "needs_check"

# host without www. -> why it could not be read, "" for a check (a dict: its operations are atomic)
_pending: dict = {}


def _host(url_or_host: str) -> str:
    text = str(url_or_host or "")
    host = (urlparse(text).hostname if "://" in text else text.split("/")[0].split(":")[0]) or ""
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def note_check(url_or_host: str) -> None:
    host = _host(url_or_host)
    if host:
        _pending[host] = ""


def note_failed(url_or_host: str, why: str) -> None:
    host = _host(url_or_host)
    if host:
        _pending[host] = " ".join(str(why).split())[:300] or "unknown error"


def note_passed(*urls_or_hosts: Optional[str]) -> None:
    """Pass the URL asked for AND the one that answered: a site that moved is
    recorded under its new host (the session hook sees the final URL)."""
    for item in urls_or_hosts:
        _pending.pop(_host(item or ""), None)


def _recorded(urls_or_hosts: Iterable[str]) -> list:
    """(host, why) for each of these hosts, or subdomain of one, on the record."""
    hosts = [h for h in map(_host, urls_or_hosts) if h]
    return [(p, why) for h in hosts for p, why in list(_pending.items()) if p == h or p.endswith("." + h)]


def _hosts_of(handler: Any) -> list:
    base = getattr(handler, "base_url", None)
    return [*(getattr(handler, "domains", None) or ()), *([base] if isinstance(base, str) else [])]


def pending_check(*urls_or_hosts: str) -> Optional[str]:
    """The first of these hosts (or a subdomain of one) still behind a check, else None."""
    return next((host for host, why in _recorded(urls_or_hosts) if not why), None)


def pending_for(handler: Any, *urls: str) -> Optional[str]:
    """pending_check for a site handler: its domains, its base_url, and `urls`."""
    return pending_check(*urls, *_hosts_of(handler))


def unread(handler: Any, *urls: str) -> Optional[Tuple[str, str]]:
    """(host, why) for the first of the handler's hosts this process could not
    read; why is "" for a check. None when nothing stood in the way."""
    return next(iter(_recorded([*urls, *_hosts_of(handler)])), None)


def reset() -> None:
    _pending.clear()


def watch_response(response: Any, *_args: Any, **_kwargs: Any) -> None:
    """A requests response hook. Reads headers only: the body may be a streamed image.

    `cf-mitigated: challenge` is Cloudflare's own mark for a check (its block
    page has none). A bare 403/429 or a server error says nothing either way."""
    headers = getattr(response, "headers", None) or {}
    url = getattr(response, "url", "") or ""
    if str(headers.get("cf-mitigated") or "").lower() == "challenge":
        note_check(url)
    elif getattr(response, "status_code", 0) not in (403, 429) and response.status_code < 500:
        note_passed(url)


def watch_session(session: Any) -> None:
    session.hooks.setdefault("response", []).append(watch_response)
