from __future__ import annotations

import atexit
import builtins as _builtins
import concurrent.futures as _futures
import os
import queue
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import browser_identity as _bid
from . import cf_state as _cf_state
from . import profile_lock as _profile_lock

# ---------------------------------------------------------------------------
# MangaFire API reader.
#
# What this module owns: every read of mangafire.to's `/api/v2/*` JSON API.
# Since the 2026-12-03 redeploy a read needs THREE things only the site's own
# code can do: sign the request (`vrf=` query token), send it from a client
# Cloudflare has cleared, and DECRYPT the response (success bodies are
# `application/octet-stream` + `x-enc: 1` ciphertext; error bodies stay plain
# JSON). So the read itself happens inside a live mangafire.to page and Python
# only ever sees decoded JSON.
#
# Who reads from it: sites/mangafire.py only (grep `api_get_many`).
#
# Depends on: patchright (preferred) or playwright, lazily imported, or an
# embedder backend (Android WebView, sites/browser_backend.py). A run that
# never touches mangafire never launches a browser — the worker thread and the
# Chromium process are both created on first read, not at import.
#
# ---------------------------------------------------------------------------
# HOW: rebuild the site's API client from its own exports
#
# The site's entry chunk (`main-*.js`) imports three things from a library
# chunk (currently named `polyfill-*.js`, a decoy name) and wires them up:
#     ue = axios.create({baseURL:`/api/v2`, ...})
#     ue.interceptors.request.use(e => signer(e, e => ue.getUri(e)))
#     ue.interceptors.response.use(e => (buildCheck(e), decoder(e)))
# _BOOTSTRAP_JS imports the library chunks again (same URLs) and finds the
# three by BEHAVIOUR, never by export name or file name (both are build
# artifacts that rotate): axios = an export with `.create`; signer = a 2-arg
# export whose result `.url` carries `vrf=`; decoder = a 1-arg export that
# turns a real encrypted probe response into an object. It then reads with
# `fetch(signedUrl)` + decoder. The site's `buildCheck` is deliberately not
# called: on a build mismatch it drives the site's own "new version" UI.
#
# The signer and cipher are VM-obfuscated bytecode re-seeded per build;
# reversing them was tried and abandoned 2026-08-02 (memory
# mangafire-vrf-returned). We call them, we don't reimplement them.
#
# NEVER import the ENTRY chunk (`<script type="module" src>`). On desktop,
# Patchright's evaluate runs in an ISOLATED world with its own module map, so
# importing the entry re-runs the whole app against the shared DOM — measured
# 2026-12-03: the page body went from ~160 KB to 141 bytes. Library chunks are
# side-effect free to re-run, which is why the isolated world is otherwise the
# ideal place for this (the site's scripts can't see anything we create).
# On Android the same JS runs in the main world, where re-importing a loaded
# URL returns the existing instance.
#
# Tokens are NOT cacheable any more: `1zh.<base36(client Date.now()/600 s)>.<16>`,
# valid for ~10-20 min and timed by the DEVICE clock. Signing and fetching
# happen in the same evaluate, milliseconds apart, so expiry never matters —
# unless the device clock is >~10 min off, which _SignerSession.get_many
# reports by name instead of retrying (user decision 2026-12-03: report the
# clock, never patch the page's clock).
#
# THE OTHER JOB OF THIS BROWSER: get past Cloudflare. mangafire.to sits behind
# a Managed Challenge sitewide (since ~2026-08-16) that no headless client
# passes; see _ensure_cleared. Images live on a separate, unchallenged CDN and
# stay on the inherited curl_cffi fast path in sites/base.py.
#
# Cross-file: the daemon-thread + queue bridge below mirrors
# sites/comix.py:_ComixBrowserBridge (grep `_comix_worker_loop`) — Patchright's
# sync API demands that every call run on the one thread that started it, and
# that thread own an asyncio loop, which probe-pool and image-prefetch threads
# satisfy for neither. Keep the two structurally similar.
# ---------------------------------------------------------------------------

def _stderr_print(*args, **kwargs):
    """Same stdout-protection rule as sites/mangafire.py: diagnostics must not
    land on stdout, which carries --search-json's payload."""
    kwargs.setdefault("file", sys.stderr)
    return _builtins.print(*args, **kwargs)


print = _stderr_print  # noqa: A001 — intentional shadow of builtins.print


_BASE_URL = "https://mangafire.to"

# Wall-clock cap on one bridge call. Bootstrap (browser launch + page load +
# module scan) is the slow one; a steady-state read is ~100-200 ms. Reads go
# through api_get_many, which adds a per-item allowance (grep
# _PER_ITEM_TIMEOUT_S); this default covers the other bridge calls.
_SIGN_TIMEOUT_S = 90.0
_BOOTSTRAP_TIMEOUT_S = 120.0

# ---------------------------------------------------------------------------
# Cloudflare. mangafire.to went behind a Managed Challenge sitewide — including
# every /api/* path — around 2026-08-16 (measured 2026-08-19: plain requests,
# impit chrome, curl_cffi chrome and cloudscraper ALL get the interstitial, so
# no headless tier this repo owns can reach the site).
#
# That is what produced the original bug report: _bootstrap navigated to the
# homepage, landed on the interstitial, ran its module scan against it and
# truthfully reported "no vrf signer among 0 module candidates" — blaming the
# signer for a network-level block. Nothing here probes the DOM until
# _ensure_cleared says the page is real.
_CF_AUTO_CLEAR_TIMEOUT_S = 20.0
# After moving from a temporary profile to the shared one: how long to let the
# saved clearance take effect. Grep _move_to_shared_profile.
_CF_SAVED_SESSION_SETTLE_S = 5.0
_CF_SOLVE_TIMEOUT_ENV = "AIO_MANGAFIRE_CF_SOLVE_TIMEOUT"
_CF_DEFAULT_SOLVE_TIMEOUT_S = 180.0
# Set by tests so a regression into prompting fails instead of hanging; mirrors
# sites/comix.py's AIO_COMIX_NO_INTERACTIVE_WAF.
_NO_INTERACTIVE_CF_ENV = "AIO_MANGAFIRE_NO_INTERACTIVE_CF"
# Debug seam: forces the detector to fire ONCE (popped, not read, so one run
# tests one challenge). Mirrors AIO_COMIX_FORCE_WAF. "hold" keeps it firing until
# a person is asked: the way to see the window without a site that shows a check.
_FORCE_CF_ENV = "AIO_MANGAFIRE_FORCE_CF"

# Handoff budget, same shape and reasoning as comix's: a SUCCESS must not count
# against the allowance (one run can legitimately need more than one solve),
# while a decline must stop us nagging. Grep _may_prompt.
_CF_MAX_SOLVES = 3
_CF_MAX_FAILURES = 1
_CF_MIN_PROMPT_INTERVAL_S = 20.0
_CF_HANDOFF_LOCK = threading.Lock()
_CF_SOLVES_DONE = 0
_CF_FAILURES = 0
_CF_LAST_PROMPT_AT = 0.0

# How many times to try the channel launch before downgrading the identity.
#
# WHY THIS IS NOT 1: Chromium locks its user-data-dir, and this profile is shared
# by every process the app runs (the Electron app spawns searches and downloads
# separately, core/engine-host.js and core/runs-host.js, both carrying
# PLAYWRIGHT_BROWSERS_PATH). When another
# process holds it, Chrome starts and immediately self-exits — Playwright surfaces
# that as TargetClosedError with `exitCode=21`, which looks nothing like "this
# build doesn't know the channel" but hit the same except branch. The first cut
# downgraded the whole process to channel-less headless on that one transient
# collision, permanently reintroducing the HeadlessChrome client-hint leak for the
# rest of the run. Observed live 2026-08-20; the same launch succeeded on every
# retry afterwards.
#
# These retries are now the SECOND line of defence, not the first: the profile
# lock below means a launch normally happens only when nothing else holds the
# profile. Keep them anyway — the lock is best-effort on an unwritable location,
# and a peer that predates this code still races.
_CHANNEL_LAUNCH_ATTEMPTS = 3
_CHANNEL_RETRY_DELAY_S = 0.75

# How long to WAIT for a peer process to give the profile back before giving up.
#
# WHY WAITING BEAT RETRYING-THEN-DOWNGRADING (measured 2026-08-20): the two
# launches are different binaries, and only one of them respects the lock —
# `channel="chromium"` is full Chromium and REFUSES a held profile, while the
# channel-less fallback is `chromium_headless_shell` and GETS IN ANYWAY. So under
# contention the fallback was guaranteed to be taken and guaranteed to succeed,
# silently trading the clean identity for one that says HeadlessChrome in
# Sec-CH-UA, userAgentData.brands AND fullVersionList. Cloudflare then never
# auto-clears, and a background op may not ask a human — which is precisely why
# library update checks failed while ordinary downloads kept working.
#
# SIZED AGAINST THE CALLER'S DEADLINE, not against how long a peer might take.
# The app kills an update check at 60s (aio_core/library/update_check.py, grep
# LIST_TIMEOUT_MS), and the wait is only the FIRST thing that budget
# pays for — browser boot, any Cloudflare clear, the bootstrap and the actual API
# reads all come after it. So this deliberately leaves the majority of the 60s to
# the work: waiting the whole budget and then being killed mid-bootstrap is
# strictly worse than failing early with a message that names the real cause.
#
# 25s still covers what waiting can actually fix — a peer running its own check,
# which takes seconds. It cannot rescue a check that collides with a long
# DOWNLOAD holding the profile for minutes, and no value could. The sweep also
# caps browser-backed sites at one in-flight check (aio_core/engine.py, grep
# SERIAL_PROFILE_SITES),
# so in the normal case this wait is never exercised at all.
_PROFILE_WAIT_ENV = "AIO_MANGAFIRE_PROFILE_WAIT_S"
_PROFILE_WAIT_DEFAULT_S = 25.0

# ---------------------------------------------------------------------------
# TEMPORARY PROFILES — what happens when the shared profile is busy.
#
# The wait above cannot help the case that actually happens: a DOWNLOAD holds the
# profile for its whole run (minutes), so a search or an update check behind it
# used to wait 25s and then fail. Reading does not need the shared profile's
# saved session beyond its Cloudflare clearance — tokens are minted fresh per
# read in whatever page we have (see the module header) — so a loser now launches on a private, throwaway profile instead (grep
# _acquire_ephemeral). Measured 2026-10-17: a full search on a brand-new profile
# cleared Cloudflare on its own and returned the right hits, ~1.5s slower than on
# the shared profile.
#
#   who                                      waits for the shared profile, then
#   background (search, --list-chapters:     0s                  temporary profile
#     may not ask a human to solve anything)
#   foreground (a download)                  _PROFILE_WAIT_DEFAULT_S  temporary profile
#
# Background ops do not wait at all because waiting rarely pays: the holder is
# usually a download that will outlast any budget, while the fallback costs about
# a second and a half.
#
# The ONE thing a temporary profile lacks is a saved Cloudflare clearance. So when
# a temporary profile meets a check that does not clear on its own, the session
# moves to the shared profile (waiting the full budget) before giving up or
# asking a human — grep _move_to_shared_profile. A solve is therefore always
# earned by, and saved into, the shared profile.
#
# IDENTITY IS UNCHANGED: the temporary launch is the same channel launch with the
# same UA pin (seeded from the shared profile's UA cache). That is the property
# sites/profile_lock.py exists to protect; it was never the folder that leaked
# HeadlessChrome, it was the channel-less fallback binary.
#
# Temporary profiles live in _ephemeral_root(), one folder per session, each
# guarded by its own profile_lock. A folder whose lock is free belongs to a dead
# process and is swept before the next one is made — so a crash or a kill (the
# Electron app kills these processes on cancel) never leaks one for long.
_PROFILE_WAIT_BACKGROUND_S = 0.0

# Navigate+scan attempts before the signer is declared unavailable. The document
# can be REPLACED under the scan (Cloudflare clearing does exactly that), which
# no in-page wait can survive — only a fresh navigation can. Two is enough: the
# retry exists for a transient, and a third would push a --list-chapters run
# past the sweep's 60s kill for no extra coverage.
_BOOTSTRAP_ATTEMPTS = 2
_BOOTSTRAP_RETRY_DELAY_S = 1.0

# Reads of the live document to attempt before concluding it is unreadable.
# Cloudflare's clear swaps the document out, and a read during that window
# raises rather than returning the new page — see _page_html for why answering
# "" there is actively dangerous rather than merely lossy.
_PAGE_READ_ATTEMPTS = 4
_PAGE_READ_RETRY_DELAY_S = 0.4


def _profile_wait_budget() -> float:
    try:
        return max(0.0, float(os.environ.get(_PROFILE_WAIT_ENV) or _PROFILE_WAIT_DEFAULT_S))
    except (TypeError, ValueError):
        return _PROFILE_WAIT_DEFAULT_S

# Substrings that mean the CHANNEL itself is the problem, so retrying is pointless
# and downgrading is correct. Everything else is treated as transient.
_CHANNEL_UNSUPPORTED_MARKERS = (
    "unsupported channel",
    "unknown channel",
    "is not supported",
    "executable doesn't exist",
    "executable does not exist",
    "unexpected keyword argument",
)


def _channel_unsupported(exc: BaseException) -> bool:
    """True when the failure says this Playwright/Chromium can't do `channel=`.

    Deliberately a whitelist: an unrecognised error is treated as transient and
    retried, because the cost of retrying a real incompatibility is one extra
    launch attempt, while the cost of misreading a transient collision as an
    incompatibility is running the whole process with a detectable identity.
    """
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _CHANNEL_UNSUPPORTED_MARKERS)


# The reader's default viewport is fine for a headless scrape but hands a HUMAN
# a window whose content sits below the bottom of any real display — see the
# "Playwright viewport vs OS window" note: viewport= is device-metrics
# EMULATION and holds regardless of window size, so a window a person must use
# needs the EMULATED viewport shrunk to fit or it reads as blank + unscrollable.
_INTERACTIVE_VIEWPORT = {"width": 1280, "height": 720}


# Why the reader is unusable, if it is. Written by the worker thread when it
# reaches a sticky verdict, read by _SignerSession._unavailable_message so the
# raised error names the actual cause (missing browser binary, disabled by env,
# …) instead of a generic "unavailable". Plain str assignment — no lock needed.
_LAST_UNAVAILABLE_REASON: Optional[str] = None

# Did this process ever find the shared profile held by a peer? Sticky for the
# process: a search or an update check is one short process, and the question
# its caller asks afterwards is "was a failure here caused by contention?" —
# read through profile_contended() by sites/mangafire.py:search, which turns a
# contended failure into SiteBusyError (no strike against the site).
_PROFILE_CONTENDED = False


class MangaFireSigningError(RuntimeError):
    """The API cannot be read at all right now: no browser, a Cloudflare wall,
    the site's signer/decoder not found, or a token the server keeps rejecting
    (including because the device clock is off). Callers in sites/mangafire.py
    let this propagate on download paths (a chapter that can't be read must
    fail loudly, not return an empty page list) and swallow it in search()."""


class MangaFireReadError(RuntimeError):
    """One read failed in a way a later retry may fix: rate limited (429),
    server error (5xx), no HTTP answer, an undecodable body, or the bridge
    timed out. Download paths let it propagate so the chapter watchdog retries
    the chapter; a chapter LIST must never be returned short because of it.
    ``status`` is the HTTP status, 0 when there was none."""

    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


# Above this device-clock offset a token rejection is blamed on the clock and
# not retried. Tokens are bucketed by the DEVICE clock in 10-minute steps and
# the server also takes the previous bucket, so real breakage starts around
# 10 min; 60 s only decides how a rejection is WORDED, so it errs towards
# naming the clock. User decision 2026-12-03: report it, never patch the
# page's clock.
_CLOCK_SKEW_LIMIT_S = 60


def _is_token_rejection(result: Dict[str, Any]) -> bool:
    """A 403 whose JSON names a token problem. The v2 API says
    `{"message":"Invalid token.","code":"invalid_token"}`; match the code when
    there is one, the message otherwise (`Missing token.` has been seen without
    a code). Kept narrow so a Cloudflare 403 page is never read as one."""
    if int(result.get("status") or 0) != 403:
        return False
    code = str(result.get("code") or "").lower()
    if code:
        return "token" in code
    return "token" in str(result.get("message") or "").lower()


def _is_cloudflare_block(result: Dict[str, Any]) -> bool:
    """A 403 that is not the API's own JSON: Cloudflare's block or challenge
    page, i.e. the clearance this page held has lapsed. Retryable after a
    fresh navigation (see get_many), unlike a token rejection."""
    return int(result.get("status") or 0) == 403 and not isinstance(result.get("data"), dict)


def _clock_message(offset_s: float) -> str:
    direction = "behind" if offset_s > 0 else "ahead of"
    return (
        f"MangaFire rejected the API token because this device's clock is "
        f"{abs(int(offset_s))}s {direction} the site's. MangaFire's tokens are "
        f"timed by the device clock; set the clock automatically and retry"
    )


def _describe_bootstrap(info: Dict[str, Any]) -> str:
    """One line naming each part the in-page scan found — the triage step from
    memory diagnosing-site-changes: a missing chunk list means the page was not
    ready; chunks but no signer means the export changed shape; a signer but a
    failed probe means tokens or the clock."""
    yn = lambda v: "yes" if v else "no"  # noqa: E731
    parts = [
        f"chunks {info.get('chunks', 0)} (entry skipped {info.get('entries', 0)})",
        f"axios {yn(info.get('axios'))}",
        f"signer {info.get('signer') or 'no'}",
        f"decoder {yn(info.get('decoder') or info.get('plain'))}",
    ]
    if info.get("probeStatus") or info.get("probeCode"):
        parts.append(f"probe {info.get('probeStatus') or '-'} {info.get('probeCode') or ''}".rstrip())
    offset = info.get("offsetS")
    if isinstance(offset, (int, float)):
        parts.append(f"clock offset {int(offset)}s")
    msg = "site reader not found: " + "; ".join(parts) + f" [{info.get('page', '')}]"
    if (
        isinstance(offset, (int, float))
        and abs(offset) > _CLOCK_SKEW_LIMIT_S
        and "token" in str(info.get("probeCode") or "")
    ):
        msg = _clock_message(offset) + f" ({msg})"
    return msg


def _discard_legacy_token_cache() -> None:
    """Delete the pre-2026-12-03 `vrf-cache.json` token cache. Tokens now
    expire in minutes, so every entry in it is a guaranteed 403; nothing reads
    it any more. Best effort and idempotent."""
    try:
        os.remove(os.path.join(_profile_dir(), "vrf-cache.json"))
    except OSError:
        pass


# ---------------------------------------------------------------------------
# The in-page bootstrap. See the module header for the mechanism; this block
# is the contract with _SignerSession._bootstrap.
#
# Returns a plain object (never throws for "not found" — the Python side words
# the failure): {ok, base, signer, chunks, entries, axios, decoder, plain,
# probeStatus, probeCode, offsetS, build, page}. `offsetS` is server Date minus
# device clock, from the probe response, so a token rejection can be blamed on
# the clock by name. Installs window.__aioMfGetMany on success.
#
# Per-call timeouts on every export we call: a candidate that is not the
# signer may return a promise that never settles, and an evaluate that hangs
# costs the caller its whole bridge timeout.
# ---------------------------------------------------------------------------
_BOOTSTRAP_JS = r"""
() => {
  window.__aioMfReady = (async () => {
    const entrySrcs = () => new Set(
      [...document.querySelectorAll('script[type="module"][src]')].map((el) => el.src)
    );
    const collect = () => {
      const seen = new Set();
      const out = [];
      const add = (u) => {
        if (!u || seen.has(u)) return;
        if (!/\.(js|mjs)(\?|$)/.test(u)) return;
        seen.add(u);
        out.push(u);
      };
      document
        .querySelectorAll('script[type="module"][src], link[rel="modulepreload"][href]')
        .forEach((el) => add(el.src || el.href));
      try {
        performance.getEntriesByType('resource').forEach((e) => add(e.name));
      } catch (e) {}
      return out;
    };

    // WAIT for the chunk list instead of reading it once: right after
    // Cloudflare clears, the document is replaced and may still be parsing
    // (measured 2026-08-20), and the chunks come from a different origin
    // (s.mfcdn.nl) that can be slow. A one-shot read there sees nothing.
    let urls = collect();
    const deadline = Date.now() + 15000;
    while (urls.length === 0 && Date.now() < deadline) {
      await new Promise((r) => setTimeout(r, 150));
      urls = collect();
    }
    if (document.readyState === 'loading') {
      await new Promise((resolve) => {
        const done = () => resolve();
        document.addEventListener('DOMContentLoaded', done, { once: true });
        setTimeout(done, 5000);
      });
      urls = collect();
    }

    const withTimeout = (p, ms) => Promise.race([
      Promise.resolve(p),
      new Promise((_, rej) => setTimeout(() => rej(new Error('timeout')), ms)),
    ]);
    const entries = entrySrcs();
    const info = {
      ok: false, base: '', signer: '', chunks: 0, entries: entries.size,
      axios: false, decoder: false, plain: false, probeStatus: 0, probeCode: '',
      offsetS: null, build: '',
      page: 'readyState=' + document.readyState +
        ' scripts=' + document.querySelectorAll('script').length +
        ' url=' + location.href,
    };

    // The base path the site's own client uses, read from the entry chunk's
    // text (`.create({baseURL:`/api/v2`` today). Fetching a URL the page
    // already loaded is a cache hit and runs nothing. Falls back to the last
    // known value so a minified-differently build still gets a try.
    info.base = '/api/v2';
    for (const u of entries) {
      try {
        const src = await (await fetch(u)).text();
        const m = src.match(/\.create\(\{\s*baseURL:\s*[`'"]([^`'"]+)[`'"]/);
        if (m) { info.base = m[1]; break; }
      } catch (e) {}
    }

    const axes = [];
    const fns1 = [];
    const fns2 = [];
    for (const u of urls) {
      if (entries.has(u)) continue;  // never re-run the app: see module header
      let mod;
      try { mod = await import(u); } catch (e) { continue; }
      info.chunks += 1;
      let names;
      try { names = Object.keys(mod); } catch (e) { continue; }
      for (const key of names) {
        let v;
        try { v = mod[key]; } catch (e) { continue; }
        if (!v) continue;
        if (typeof v.create === 'function') axes.push(v);
        if (typeof v !== 'function') continue;
        if (v.length === 2) fns2.push([u, key, v]);
        else if (v.length === 1) fns1.push(v);
      }
    }

    let inst = null;
    let signer = null;
    let probe = null;
    outer: for (const ax of axes) {
      let candidate;
      try { candidate = ax.create({ baseURL: info.base }); } catch (e) { continue; }
      if (!candidate || typeof candidate.getUri !== 'function') continue;
      info.axios = true;
      for (const [u, key, f] of fns2) {
        try {
          const out = await withTimeout(f(
            { url: '/titles', method: 'get', params: { limit: 1 }, headers: {}, baseURL: info.base },
            (c) => candidate.getUri(c)
          ), 5000);
          if (out && typeof out.url === 'string' && /[?&]vrf=/.test(out.url)) {
            inst = candidate;
            signer = f;
            probe = out.url;
            info.signer = u.split('/').pop().split('?')[0] + '#' + key;
            break outer;
          }
        } catch (e) { /* not the signer */ }
      }
    }
    if (!signer) return info;

    // Self-test read. Proves the decoder and measures the clock in one go.
    let resp;
    try {
      resp = await fetch(probe, { credentials: 'include', headers: { Accept: 'application/json' } });
    } catch (e) {
      info.probeCode = 'network: ' + String(e).slice(0, 120);
      return info;
    }
    info.probeStatus = resp.status;
    info.build = resp.headers.get('x-build') || '';
    const served = Date.parse(resp.headers.get('date') || '');
    if (!Number.isNaN(served)) info.offsetS = Math.round((served - Date.now()) / 1000);
    const buf = await resp.arrayBuffer();
    const enc = resp.headers.get('x-enc');
    const decodeWith = async (f, data, status, encHeader, ctype) => {
      const r = await withTimeout(f({
        data, status, statusText: '',
        headers: { 'x-enc': encHeader, 'content-type': ctype },
        config: {}, request: {},
      }), 5000);
      return (r && r.data && typeof r.data === 'object' && !(r.data instanceof ArrayBuffer))
        ? r.data : null;
    };
    let decoder = null;
    if (resp.ok && enc) {
      const ctype = resp.headers.get('content-type') || '';
      for (const f of fns1) {
        try {
          const d = await decodeWith(f, buf.slice(0), resp.status, enc, ctype);
          if (d && Array.isArray(d.data)) { decoder = f; break; }
        } catch (e) { /* not the decoder */ }
      }
      info.decoder = !!decoder;
      if (!decoder) return info;
    } else {
      const text = new TextDecoder().decode(buf);
      let body = null;
      try { body = JSON.parse(text); } catch (e) {}
      if (!resp.ok) {
        info.probeCode = (body && body.code) || ('http ' + resp.status);
        return info;
      }
      // The site served plain JSON: encryption dropped. Readable without a
      // decoder; reads that do come back encrypted later will say so.
      if (!body || !Array.isArray(body.data)) return info;
      info.plain = true;
    }

    const one = async (path, pairs) => {
      const params = {};
      for (const [k, v] of (pairs || [])) params[k] = v;
      let signed;
      try {
        signed = await withTimeout(signer(
          { url: path, method: 'get', params, headers: {}, baseURL: info.base },
          (c) => inst.getUri(c)
        ), 10000);
      } catch (e) {
        return { status: 0, error: 'sign: ' + String(e).slice(0, 200) };
      }
      if (!signed || typeof signed.url !== 'string') {
        return { status: 0, error: 'signer returned no url' };
      }
      let r;
      try {
        r = await fetch(signed.url, { credentials: 'include', headers: { Accept: 'application/json' } });
      } catch (e) {
        return { status: 0, error: 'network: ' + String(e).slice(0, 200) };
      }
      const body = await r.arrayBuffer();
      const out = { status: r.status, build: r.headers.get('x-build') || '' };
      const encHeader = r.headers.get('x-enc');
      if (r.ok && encHeader) {
        if (!decoder) { out.error = 'encrypted response but no decoder was found at bootstrap'; return out; }
        try {
          const d = await decodeWith(decoder, body, r.status, encHeader, r.headers.get('content-type') || '');
          if (d) out.data = d; else out.error = 'decoder returned nothing';
        } catch (e) {
          out.error = 'decode: ' + String(e).slice(0, 200);
        }
        return out;
      }
      const text = new TextDecoder().decode(body);
      try { out.data = JSON.parse(text); } catch (e) {}
      if (!r.ok) {
        const d = out.data;
        out.code = (d && typeof d === 'object' && d.code) ? String(d.code) : '';
        out.message = (d && typeof d === 'object' && d.message) ? String(d.message) : '';
        out.text = text.slice(0, 400);
      } else if (out.data === undefined) {
        out.error = 'unparseable body: ' + text.slice(0, 200);
      }
      return out;
    };
    // Sequential on purpose: the site rate-limits bursts ("Too many
    // attempts"), and gapMs carries sites/mangafire.py's MANGAFIRE_DELAY_REQUEST
    // throttle into the batch, which would otherwise bypass it.
    window.__aioMfGetMany = async (specs, gapMs) => {
      const res = [];
      for (let i = 0; i < specs.length; i++) {
        if (i && gapMs > 0) await new Promise((r) => setTimeout(r, gapMs * (0.7 + 0.6 * Math.random())));
        res.push(await one(specs[i][0], specs[i][1]));
      }
      return res;
    };
    info.ok = true;
    return info;
  })();
  return window.__aioMfReady;
}
"""

_GET_MANY_JS = r"""
async ([specs, gapMs]) => {
  await window.__aioMfReady;
  if (typeof window.__aioMfGetMany !== 'function') throw new Error('reader missing after bootstrap');
  return await window.__aioMfGetMany(specs, gapMs);
}
"""

def _may_prompt() -> Optional[str]:
    """None when a verification window may be opened right now, else the reason
    it may not. CLAIMS the slot as a side effect, so a None return means "you
    are prompting now" — don't call it speculatively."""
    global _CF_LAST_PROMPT_AT
    if (os.environ.get(_NO_INTERACTIVE_CF_ENV) or "").strip() not in ("", "0"):
        return "disabled"
    with _CF_HANDOFF_LOCK:
        if _CF_FAILURES >= _CF_MAX_FAILURES:
            return "already_declined"
        if _CF_SOLVES_DONE >= _CF_MAX_SOLVES:
            return "solve_limit"
        waited = time.monotonic() - _CF_LAST_PROMPT_AT
        if _CF_LAST_PROMPT_AT and waited < _CF_MIN_PROMPT_INTERVAL_S:
            return "too_soon"
        _CF_LAST_PROMPT_AT = time.monotonic()
    return None


def _record_prompt_outcome(solved: bool) -> None:
    """A success spends one solve and RESETS the failure count; a failure spends
    the (deliberately tiny) failure allowance, so someone who declines once is
    not asked again this run."""
    global _CF_SOLVES_DONE, _CF_FAILURES
    with _CF_HANDOFF_LOCK:
        if solved:
            _CF_SOLVES_DONE += 1
            _CF_FAILURES = 0
        else:
            _CF_FAILURES += 1


def _profile_dir() -> str:
    """App-owned Chromium user-data dir. Persisted (not throwaway) so Cloudflare
    cookies for mangafire.to survive across runs and processes — a virgin
    profile per process is the most bot-like fingerprint available.

    Deliberately NOT the user's real Chrome profile: Chromium locks a user-data
    dir, so that would fail whenever Chrome is open. Same reasoning and layout
    as sites/comix.py:_comix_profile_dir. Override with AIO_MANGAFIRE_PROFILE_DIR.
    """
    override = (os.environ.get("AIO_MANGAFIRE_PROFILE_DIR") or "").strip()
    if override:
        return os.path.abspath(override)
    if sys.platform == "win32":
        root = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        root = os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    else:
        root = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache"
        )
    return os.path.join(root, "AIO-Webtoon-Downloader", "mangafire-profile")


def _ephemeral_root() -> str:
    """Parent of the temporary profiles. A sibling of the shared profile, so it
    follows AIO_MANGAFIRE_PROFILE_DIR and never lives inside a user-data-dir
    Chromium may rewrite."""
    return _profile_dir().rstrip("\\/") + "-tmp"


def _interactive_allowed() -> bool:
    """May the CURRENT call ask a human to solve a challenge? On the worker
    thread this reads the caller's permission, which _worker_loop re-enters
    around every call (see _call)."""
    try:
        from .crawlee_utils import interactive_solve_allowed
    except Exception:
        return False
    return bool(interactive_solve_allowed())


def _remove_profile_dir(path: str) -> None:
    """Delete a temporary profile and its lock file. Best effort: on Windows a
    just-closed Chromium can hold files for a moment, and whatever survives is
    swept by the next process (its lock is free by then)."""
    import shutil

    shutil.rmtree(path, ignore_errors=True)
    if not os.path.exists(path):
        try:
            os.remove(_profile_lock.lock_path_for(path))
        except OSError:
            pass


def _sweep_ephemeral_profiles() -> None:
    """Delete temporary profiles whose owner is gone.

    Ownership is the profile's own lock, which the kernel releases when the
    holder dies — so "lock acquirable" means "nobody owns this", with no pid
    bookkeeping to get wrong. `strict=True` is what makes that inference safe:
    the lock's non-strict mode answers True when it cannot open the lock file
    at all. Folders this process holds are skipped (the lock is reentrant, so
    acquiring would succeed and delete a live profile).
    """
    root = _ephemeral_root()
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        try:
            if not entry.is_dir():
                continue
        except OSError:
            continue
        lock = _profile_lock.get(entry.path)
        if lock.held():
            continue
        if not lock.acquire(0.0, strict=True):
            continue
        lock.release()
        _remove_profile_dir(entry.path)


# Distinguishes "no argument" from "the argument None" in _SignerSession._eval.
# Same role as sites/browser_backend.NOARG; kept local so this module doesn't
# import the backend at module scope (a run that never touches mangafire must
# not pay for it).
_EVAL_NOARG = object()


class _SignerSession:
    """Patchright lifecycle owner. Every method here runs on the `mangafire-pw`
    daemon worker (see _worker_loop), never on a caller thread."""

    def __init__(self) -> None:
        self._pw = None
        self._context = None
        self._page = None
        # Launch mode of the live context. A mode switch (the verification
        # handoff) forces a teardown: Chromium fixes headless at launch time and
        # the profile dir can only be held by ONE context at a time.
        self._headless: Optional[bool] = None
        # Sticky per-process Cloudflare verdict, so a blocked run doesn't re-pay
        # the auto-clear poll on every later call. Deliberately NOT _unavailable:
        # that flag also disables the browser for the in-page API fetch, which is
        # the very thing that works once clearance exists.
        self._cf_blocked: Optional[str] = None
        # Was that verdict reached only because we weren't ALLOWED to prompt?
        # If so it is provisional — see _ensure_cleared's re-open rule.
        self._cf_blocked_background = False
        self._cf_cookie_ts = 0.0
        # Embedder-supplied browser (Android WebView). When set, every browser
        # touchpoint below routes here instead of through Patchright; the
        # Patchright fields above stay None and _cleanup skips them.
        self._backend = None
        # Does the live page carry a bootstrapped reader (window.__aioMfGetMany)?
        # Verified with _alive before reuse; cleared whenever an evaluate fails.
        self._ready = False
        # What the last successful scan found (signer export, API base, clock
        # offset, x-build). Read by get_many to word a token rejection.
        self._reader_info: Dict[str, Any] = {}
        # One-line reason the last bootstrap failed; get_many raises it.
        self._reader_error = ""
        # Sticky "there is no usable browser here" verdict, set once per
        # process. WHY: without it every _api_get retries the whole Chromium
        # launch — a 13-page chapter list on a machine with patchright
        # installed but no browser downloaded pays 13 failed launches and
        # prints the Patchright install banner 13 times. The verdict covers
        # import/launch failure only; a browser that dies mid-run still gets
        # relaunched (see _start's health check).
        self._unavailable: Optional[str] = None
        # Do we currently hold the cross-process claim on the profile dir?
        # Held from the first successful launch until close(), SPANNING the
        # teardown+relaunch dance (_cleanup deliberately does not release it) so
        # a peer cannot steal the profile between a mode switch and its
        # relaunch. See sites/profile_lock.py's header.
        self._profile_held = False
        # The user-data-dir this hold is on: the shared profile, or a temporary
        # one (then _ephemeral is True) — see the TEMPORARY PROFILES block.
        # Fixed for the length of one hold; _start launches on whatever it says.
        self._profile_path: Optional[str] = None
        self._ephemeral = False
        # True when the LIVE context came from the channel-less fallback, i.e.
        # chromium_headless_shell rather than full Chromium. Describes the
        # current context only (reset per launch). Read where a degraded
        # identity must not be treated as authoritative — chiefly the UA cache,
        # which the fallback would otherwise poison for every later process.
        self._identity_degraded = False

    # ----------------------------- browser -----------------------------

    def _mark_unavailable(self, reason: str) -> None:
        """Record the sticky no-browser verdict in both places at once: on the
        session (so _start fails fast) and in the module global (so the caller
        thread's exception can name the cause).

        Collapsed to one short line: Playwright's launch error embeds a
        multi-line ASCII banner, and this string ends up inside an exception
        message and in test output.
        """
        global _LAST_UNAVAILABLE_REASON
        flat = " ".join(str(reason).split())
        if len(flat) > 200:
            flat = flat[:197] + "…"
        self._unavailable = flat
        _LAST_UNAVAILABLE_REASON = flat

    # ------------------------ profile ownership ------------------------

    def _acquire_profile(self, *, allow_ephemeral: bool = True) -> bool:
        """Claim a user-data-dir for this process: the shared profile if a peer
        gives it up in time, else a temporary one (TEMPORARY PROFILES block).

        Idempotent: once held, later calls are free, so the teardown+relaunch
        paths stay inside one continuous hold.

        ``allow_ephemeral=False`` insists on the shared profile and always waits
        the full budget — _move_to_shared_profile's call, which needs the
        shared profile's saved Cloudflare clearance and nothing else will do.

        Returns False only when neither could be had. That is NOT marked via
        _mark_unavailable, because it is the one launch failure that is purely
        transient — the peer exits and the next call succeeds, and a sticky
        verdict would disable the signer for the rest of a run that is about to
        be fine.
        """
        global _LAST_UNAVAILABLE_REASON, _PROFILE_CONTENDED
        if self._profile_held:
            return True
        shared = _profile_dir()
        if allow_ephemeral and not _interactive_allowed():
            budget = _PROFILE_WAIT_BACKGROUND_S
        else:
            budget = _profile_wait_budget()
        lock = _profile_lock.get(shared)
        waited_from = time.monotonic()
        if lock.acquire(budget):
            self._profile_held = True
            self._profile_path = shared
            self._ephemeral = False
            # Reclaim folders a killed or crashed process left behind — on
            # every claim, so it does not depend on contention recurring.
            _sweep_ephemeral_profiles()
            waited = time.monotonic() - waited_from
            if waited >= 1.0:
                print(
                    f"[*] MangaFire: waited {waited:.1f}s for another AIO process "
                    f"to release the browser profile."
                )
            return True
        owner = lock.peek_owner()
        who = f" (pid {owner})" if owner else ""
        _PROFILE_CONTENDED = True
        if allow_ephemeral and self._acquire_ephemeral(who):
            return True
        print(
            f"[!] MangaFire: another AIO process{who} is using the browser profile "
            f"and did not release it within {budget:.0f}s."
        )
        _LAST_UNAVAILABLE_REASON = (
            "the MangaFire browser profile is held by another AIO process; "
            "re-run this one on its own"
        )
        return False

    def _acquire_ephemeral(self, who: str) -> bool:
        """Make, lock and claim a fresh temporary profile. False if the folder
        or its lock cannot be created (an unwritable profile location)."""
        import tempfile

        _sweep_ephemeral_profiles()
        try:
            root = _ephemeral_root()
            os.makedirs(root, exist_ok=True)
            path = tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=root)
        except Exception as e:
            print(f"[!] MangaFire: could not create a temporary browser profile: {e}")
            return False
        lock = _profile_lock.get(path)
        if not lock.acquire(0.0, strict=True):
            _remove_profile_dir(path)
            return False
        # Seed the UA pin so the first launch already presents the shared
        # profile's identity, instead of probing and relaunching once.
        seeded = _bid.cached_stable_user_agent(_profile_dir())
        if seeded:
            _bid.remember_stable_user_agent(path, seeded)
        self._profile_held = True
        self._profile_path = path
        self._ephemeral = True
        print(
            f"[*] MangaFire: the browser profile is in use by another AIO "
            f"process{who}; using a temporary profile for this run."
        )
        return True

    def _release_profile(self) -> None:
        if not self._profile_held:
            return
        path, ephemeral = self._profile_path, self._ephemeral
        self._profile_held = False
        self._profile_path = None
        self._ephemeral = False
        if not path:
            return
        try:
            _profile_lock.get(path).release()
        except Exception:
            pass
        if ephemeral:
            _remove_profile_dir(path)

    def _move_to_shared_profile(self) -> bool:
        """Swap a temporary profile for the shared one, waiting for its holder.

        Called only when the temporary profile is facing a Cloudflare check that
        did not clear on its own — the one thing the shared profile can do and a
        temporary one cannot is present a saved clearance. Leaves the shared
        profile's page loaded on success; on failure leaves NO browser up, which
        callers already handle (the next _start acquires afresh).
        """
        headless = self._headless
        self._cleanup()
        self._release_profile()
        print(
            "[*] MangaFire: the temporary profile hit a Cloudflare check; "
            "switching to the shared profile, which keeps the saved session."
        )
        if not self._acquire_profile(allow_ephemeral=False):
            return False
        if not self._start(headless):
            return False
        try:
            self._goto(_BASE_URL + "/")
        except Exception as e:
            print(f"[!] MangaFire: could not load {_BASE_URL} on the shared profile: {e}")
            return False
        return True

    def _start(self, headless: Optional[bool] = None, *, _ua_relaunch: bool = False) -> bool:
        """Bring up (or reuse) the persistent Patchright context.

        ``headless`` defaults to the AIO_MANGAFIRE_HEADFUL env knob. It is fixed
        at launch time by Chromium and the profile dir can only be held by one
        context, so switching modes for the verification handoff means a full
        teardown + relaunch — hence the mode comparison on the fast path.

        ``_ua_relaunch`` marks the single permitted self-relaunch after the
        probed UA turns out to differ from the pin, so termination is provable
        here rather than resting on cache state.
        """
        # Already decided there's no browser here — don't re-pay the launch.
        if self._unavailable:
            return False
        # Hard opt-out. Set by tests/conftest.py so a unit test can never
        # silently launch Chromium (and reach the network) just by calling a
        # handler method; also useful on a headless box with no browser, where
        # the launch attempt is pure latency. Checked inside _start rather than
        # in sign() on purpose: cached tokens must still serve with it set.
        if (os.environ.get("AIO_MANGAFIRE_NO_SIGNER") or "").strip() == "1":
            self._mark_unavailable("disabled via AIO_MANGAFIRE_NO_SIGNER")
            return False
        # Embedder backend, checked AFTER the kill-switch above so
        # AIO_MANGAFIRE_NO_SIGNER still wins everywhere (tests rely on that
        # precedence) and BEFORE the Patchright launch so Android never tries
        # to start a Chromium it doesn't have.
        if self._backend is None:
            from . import browser_backend as _bb

            self._backend = _bb.custom_backend("mangafire")
        if self._backend is not None:
            return True

        if headless is None:
            headless = (os.environ.get("AIO_MANGAFIRE_HEADFUL") or "").strip() != "1"
        if self._page is not None and self._headless != headless:
            self._cleanup()
        if self._page is not None:
            try:
                if not self._page.is_closed():
                    return True
            except Exception:
                pass
            # A dead page object is not reusable; every later sign would throw.
            self._cleanup()

        # Claim the profile BEFORE any launch. Everything below assumes we are
        # the only process touching this user-data-dir; without that, the
        # channel launch loses to a peer and the channel-less fallback wins
        # anyway on a different binary, downgrading the identity for the rest of
        # the run (see _PROFILE_WAIT_DEFAULT_S).
        if not self._acquire_profile():
            return False
        try:
            from patchright.sync_api import sync_playwright  # type: ignore
        except ImportError:
            try:
                from playwright.sync_api import sync_playwright  # type: ignore
            except ImportError:
                self._mark_unavailable("patchright/playwright not installed")
                print(
                    "[!] MangaFire: patchright/playwright not installed — cannot "
                    "sign API requests. Install with: pip install patchright && "
                    "patchright install chromium"
                )
                # Hand the profile straight back: a process that cannot launch
                # must not keep peers queued behind it for its whole lifetime.
                self._release_profile()
                return False
        try:
            self._pw = sync_playwright().start()
        except Exception as e:
            self._mark_unavailable(f"Playwright start failed: {e}")
            print(f"[!] MangaFire: Playwright start failed: {e}")
            self._release_profile()
            return False

        profile = self._profile_path or _profile_dir()
        ctx_kwargs: Dict[str, Any] = {}
        cf_ua: Optional[str] = None
        try:
            os.makedirs(profile, exist_ok=True)

            def _launch(**extra):
                return self._pw.chromium.launch_persistent_context(
                    profile,
                    headless=headless,
                    args=["--no-sandbox", "--disable-setuid-sandbox"],
                    **extra,
                )

            # Pin the UA. A cf_clearance cookie is bound to the UA that earned
            # it, so a solve captured by the shared zendriver solver outranks
            # matching the local browser — same priority order as
            # sites/comix.py:_resolve_stable_user_agent.
            cf_ua = self._cached_cf_user_agent()
            pinned_ua = cf_ua or _bid.cached_stable_user_agent(profile)
            if pinned_ua:
                ctx_kwargs["user_agent"] = pinned_ua

            # channel= is what aligns headless's client hints with the headed
            # handoff window; the pin alone only moves the UA header and leaves
            # Sec-CH-UA saying HeadlessChrome. BOTH levers are required — see
            # the measured table in sites/browser_identity.py. Degrade rather
            # than die if this Patchright build rejects the channel.
            self._context = None
            # Describes the context we are about to build, so a clean relaunch
            # after a degraded one clears the flag rather than inheriting it.
            self._identity_degraded = False
            for _attempt in range(_CHANNEL_LAUNCH_ATTEMPTS):
                try:
                    self._context = _launch(
                        channel=_bid.BROWSER_CHANNEL, **ctx_kwargs
                    )
                    break
                except Exception as channel_exc:
                    fatal = _channel_unsupported(channel_exc)
                    last = _attempt == _CHANNEL_LAUNCH_ATTEMPTS - 1
                    if not fatal and not last:
                        # Almost always the shared profile being held by another
                        # of the app's processes; it clears in well under a second.
                        time.sleep(_CHANNEL_RETRY_DELAY_S * (_attempt + 1))
                        continue
                    why = (
                        "this build doesn't support the channel"
                        if fatal
                        else f"still failing after {_CHANNEL_LAUNCH_ATTEMPTS} attempts"
                    )
                    print(
                        f"[!] MangaFire: channel={_bid.BROWSER_CHANNEL!r} launch "
                        f"failed — {why}: {type(channel_exc).__name__}: "
                        f"{str(channel_exc).splitlines()[0]}"
                    )
                    # The fallback is a DIFFERENT binary (chromium_headless_shell,
                    # not full Chromium) and leaks HeadlessChrome in three places
                    # at once — the UA product token, userAgentData.brands and
                    # fullVersionList. It is still worth taking, because a
                    # degraded browser beats no browser while a saved clearance
                    # lasts, but everything it touches is treated as
                    # second-class: grep _identity_degraded.
                    print(
                        "[!] MangaFire: falling back to default headless, which "
                        "advertises HeadlessChrome in Sec-CH-UA. Downloads still "
                        "work while the saved Cloudflare clearance lasts; expect "
                        "the check to fire more often once it expires."
                    )
                    self._context = _launch(**ctx_kwargs)
                    self._identity_degraded = True
                    break
            self._headless = headless
            existing = list(getattr(self._context, "pages", None) or [])
            self._page = existing[0] if existing else self._context.new_page()
        except Exception as e:
            # Most common real-world cause: patchright is installed but the
            # browser binary was never downloaded (`patchright install
            # chromium`). Sticky, so we say it once and fail fast after.
            self._mark_unavailable(f"browser launch failed: {e}")
            print(f"[!] MangaFire: Playwright launch failed: {e}")
            self._cleanup()
            self._release_profile()
            return False

        # Reconcile the pin against what this browser REALLY is, via CDP — once
        # an override is applied navigator.userAgent only reads our own pin
        # back, so a stale cached UA would otherwise re-pin itself forever.
        true_ua = _bid.probe_true_user_agent(self._context, self._page)
        stable_ua = _bid.stabilize_user_agent(true_ua)
        if stable_ua:
            # Only a CLEAN launch may write the cache. The fallback binary
            # reports an unreduced build (`147.0.7727.15` where full Chromium
            # says `147.0.0.0`), so letting it persist would (a) pin the one UA
            # shape no real Chrome ever sends — Chrome's UA reduction freezes
            # those fields, see _bid.FALLBACK_UA — and (b) make the cached value
            # OSCILLATE between the two binaries, where every flip costs a full
            # teardown + relaunch below. That oscillation is what printed the
            # channel-failure banner twice per series in the 2026-08-20 report.
            if not self._identity_degraded:
                _bid.remember_stable_user_agent(profile, stable_ua)
            # A CF pin is exempt: that value is bound to a cf_clearance cookie
            # and deliberately outranks matching the local browser.
            if (
                ctx_kwargs.get("user_agent") != stable_ua
                and not cf_ua
                and not _ua_relaunch
                and not self._identity_degraded
            ):
                self._cleanup()
                return self._start(headless, _ua_relaunch=True)
        return True

    # ----------------------------- Cloudflare -----------------------------

    def _cached_cf_user_agent(self) -> Optional[str]:
        """The User-Agent from any cached CF solve for mangafire.to, or None.

        Using THAT exact UA in the Patchright context is what keeps an injected
        cf_clearance valid — Cloudflare treats a cookie/UA mismatch as a bot
        signal. Cache written by sites/crawlee_utils.py:_solve_cf_async via
        get_cf_session; key is the bare netloc.
        """
        try:
            from . import crawlee_utils as _cu

            with _cu._cf_cookie_lock:
                cached = _cu._cf_cookie_cache.get("mangafire.to")
            if cached:
                return cached.get("user_agent") or None
        except Exception:
            pass
        return None

    def _page_html(self) -> str:
        """The live document's HTML, or "" if it genuinely cannot be read.

        RETRIES a mid-navigation read, which is not paranoia: Cloudflare clears
        its challenge by REPLACING the document, and `page.content()` raises
        "Unable to retrieve content because the page is navigating and changing
        the content" for the duration. Swallowing that to "" made
        looks_like_cf_interstitial("", "") answer False — i.e. an UNREADABLE page
        was reported as a REAL one, `_ensure_cleared` returned True, and the
        bootstrap then scanned a half-built document and failed with "no vrf
        signer among 0 module candidates". That was the whole 2026-08-20
        transient; observed directly while validating this file.
        """
        for attempt in range(_PAGE_READ_ATTEMPTS):
            try:
                if self._backend is not None:
                    return self._backend.content() or ""
                return self._page.content() or ""
            except Exception as e:
                if attempt == _PAGE_READ_ATTEMPTS - 1:
                    return ""
                # Only a navigation race is worth waiting out; a closed page or
                # a dead driver will not start working.
                if "navigating" not in str(e).lower():
                    return ""
                time.sleep(_PAGE_READ_RETRY_DELAY_S)
        return ""

    def _page_title(self) -> str:
        try:
            if self._backend is not None:
                return ""
            return self._page.title() or ""
        except Exception:
            return ""

    def _challenged(self) -> bool:
        """True when Cloudflare's interstitial is in front of the live page.

        Cross-file: sites/crawlee_utils.py:looks_like_cf_interstitial — the
        DOM-shaped detector (no status code, no length gate), as opposed to
        is_cf_challenge which judges an HTTP response.
        """
        if os.environ.get(_FORCE_CF_ENV) == "hold" or os.environ.pop(_FORCE_CF_ENV, None):
            return True
        try:
            from .crawlee_utils import looks_like_cf_interstitial
        except Exception:
            return False
        return looks_like_cf_interstitial(self._page_html(), self._page_title())

    def _apply_viewport(self, size: Dict[str, int]) -> None:
        """Best-effort viewport re-emulation; never raises. See
        _INTERACTIVE_VIEWPORT for why a human-facing window needs it."""
        if self._page is None:
            return
        try:
            self._page.set_viewport_size(dict(size))
        except Exception:
            pass

    def _mark_cf_blocked(self, reason: str, *, background: bool = False) -> None:
        """Record a Cloudflare wall in both places: on the session (so later
        calls fail fast instead of re-polling) and in the module global that
        _unavailable_message reads, so the user is told about Cloudflare
        rather than about a missing signer.

        ``background`` marks a verdict that only holds because this call was not
        allowed to interrupt anyone — provisional, not final.
        """
        global _LAST_UNAVAILABLE_REASON
        flat = " ".join(str(reason).split())
        self._cf_blocked = flat
        self._cf_blocked_background = bool(background)
        _LAST_UNAVAILABLE_REASON = flat
        _cf_state.note_check(_BASE_URL)

    def _await_auto_clear(self, timeout_s: float = _CF_AUTO_CLEAR_TIMEOUT_S) -> bool:
        """Poll for Cloudflare's JS challenge to pass on its own.

        Worth the wait now in a way it never was before: with channel= + the UA
        pin the context no longer announces HeadlessChrome in either the UA or
        the client hints, which is the difference between a Managed Challenge
        that can clear itself and one that cannot.
        """
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            try:
                if self._backend is None and self._page.is_closed():
                    return False
            except Exception:
                return False
            time.sleep(1.0)
            if not self._challenged():
                print("[*] MangaFire: Cloudflare check cleared on its own.")
                return True
        return False

    def _inject_cf_cookies(self) -> bool:
        """Copy the shared solver's captured cookies into this context."""
        if self._context is None:
            return False
        try:
            from . import crawlee_utils as _cu

            with _cu._cf_cookie_lock:
                cached = _cu._cf_cookie_cache.get("mangafire.to")
        except Exception:
            return False
        if not cached:
            return False
        raw = cached.get("cookies") or []
        pw_cookies = [
            {
                "name": c["name"],
                "value": c["value"],
                "domain": c.get("domain") or "mangafire.to",
                "path": c.get("path") or "/",
            }
            for c in raw
            if isinstance(c, dict) and c.get("name")
        ]
        if not pw_cookies:
            return False
        try:
            self._context.add_cookies(pw_cookies)
        except Exception as e:
            print(f"[!] MangaFire: could not inject Cloudflare cookies: {e}")
            return False
        self._cf_cookie_ts = float(cached.get("ts", 0) or 0)
        print(
            f"[*] MangaFire: injected {len(pw_cookies)} Cloudflare cookie(s) "
            f"into the browser profile."
        )
        return True

    def _solve_cf_via_zendriver(self) -> bool:
        """Tier 1 of the handoff: let the shared solver open a visible Chrome.

        zendriver's verify_cf clicks the Turnstile checkbox itself, so this is
        usually a glance rather than a task. The context is then RELAUNCHED
        before the cookies are injected, because _start pins the solver's UA
        (via _cached_cf_user_agent) and a clearance presented under a different
        UA is worthless.

        Cross-file: sites/crawlee_utils.py:get_cf_session — which owns the
        interactive gate, so this cannot prompt from a background operation.
        """
        try:
            from .crawlee_utils import get_cf_session
        except Exception:
            return False
        try:
            get_cf_session(_BASE_URL + "/")
        except Exception as e:
            print(f"[!] MangaFire: Cloudflare solve failed: {e}")
            return False
        if not self._cached_cf_user_agent():
            return False
        self._cleanup()
        if not self._start():
            return False
        if not self._inject_cf_cookies():
            return False
        try:
            self._goto(_BASE_URL + "/")
        except Exception:
            return False
        return not self._challenged()

    def _solve_cf_headed(self) -> bool:
        """Tier 2: show the user OUR OWN persistent profile, headed.

        Better than tier 1 in one important way — the clearance is earned by the
        exact profile the rest of the run uses, so nothing is transplanted. It
        is the fallback only because it always costs a human a click, whereas
        zendriver usually clicks for them.

        Restoring the original mode afterwards is safe precisely because of the
        channel= + UA pin: headed and headless present the identical UA and
        client hints (see sites/browser_identity.py), which is what makes a
        headed solve survive the relaunch. Without the channel it would not.
        """
        # An embedder owns its own UI and was asked already
        # (_solve_cf_in_embedder). Tearing down and "relaunching headed"
        # means nothing there, and self._page is None, so the poll below would
        # fall out on an AttributeError and merely LOOK like a decline.
        if self._backend is not None:
            return False
        if sys.platform not in ("win32", "darwin") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        ):
            print(
                "[!] MangaFire: no display available, so the verification "
                "window cannot be shown."
            )
            return False
        try:
            timeout_s = float(
                os.environ.get(_CF_SOLVE_TIMEOUT_ENV) or _CF_DEFAULT_SOLVE_TIMEOUT_S
            )
        except (TypeError, ValueError):
            timeout_s = _CF_DEFAULT_SOLVE_TIMEOUT_S

        was_headless = self._headless
        self._cleanup()
        if not self._start(headless=False):
            print("[!] MangaFire: could not open a visible browser for verification.")
            self._cleanup()
            self._start(headless=was_headless)
            return False
        self._apply_viewport(_INTERACTIVE_VIEWPORT)

        solved = False
        try:
            try:
                self._goto(_BASE_URL + "/")
            except Exception as e:
                print(f"[!] MangaFire: could not load the verification page ({e}).")

            # Every line is [!]-prefixed on purpose: the Electron LogPanel
            # classifies by line shape (UI-source/electron/log-filter.js:
            # classifyLogLevel), and a line starting with 2+ spaces is demoted
            # to "verbose" — which would dim the one instruction that must be
            # read.
            print("[!] " + "=" * 68)
            print("[!] ACTION NEEDED - mangafire.to is behind a Cloudflare check.")
            print("[!] A browser window just opened. Complete the check in it")
            print("[!] (usually one click on the 'Verify you are human' box).")
            print(
                f"[!] The download resumes by itself once it passes (waiting up "
                f"to {int(timeout_s)}s)."
            )
            print("[!] The session is saved to disk, so this should be rare.")
            print("[!] " + "=" * 68)

            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                try:
                    if self._page.is_closed():
                        print(
                            "[!] MangaFire: verification window was closed before "
                            "the check completed."
                        )
                        break
                except Exception:
                    break
                if not self._challenged():
                    time.sleep(1.5)  # let the Set-Cookie land before teardown
                    solved = True
                    break
                time.sleep(1.0)
        except Exception as e:
            print(f"[!] MangaFire: verification window failed: {e}")

        # Put the browser back the way the run wants it, whatever happened —
        # context.close() is also what FLUSHES the freshly-solved cookies to the
        # profile dir, so this is not just tidiness.
        self._cleanup()
        if not self._start(headless=was_headless):
            return False
        if not solved:
            return False
        try:
            self._goto(_BASE_URL + "/")
        except Exception:
            return False
        return not self._challenged()

    def _solve_cf_in_embedder(self) -> bool:
        """Android: the person passes the check in the app's own window, whose
        cookies this page shares. Only a reload is left to do here. Straight to
        the person: this page already waited for the check to clear by itself."""
        try:
            from .crawlee_utils import ask_person_to_pass

            ask_person_to_pass(_BASE_URL + "/")
            self._goto(_BASE_URL + "/")
        except Exception as e:
            print(f"[!] MangaFire: Cloudflare solve failed: {e}")
            return False
        return not self._challenged() or self._await_auto_clear(_CF_SAVED_SESSION_SETTLE_S)

    def _ensure_cleared(self) -> bool:
        """Leave the live page on real mangafire content, or explain why not.

        Callers must not touch the DOM before this returns True. The original
        bug was exactly that: _bootstrap ran its module scan against the
        interstitial and faithfully reported "no vrf signer among 0 module
        candidates", blaming the signer for a network-level block.
        """
        if self._cf_blocked:
            # A verdict reached ONLY because we weren't allowed to prompt is
            # provisional: one process legitimately holds both contexts. A
            # --multi-source download probes with the permission explicitly OFF
            # (match_session.py, grep interactive_solving) and then downloads
            # with it ON, and there is one _SignerSession per process — so a sticky
            # background verdict would poison the download that follows it.
            # Re-open the question only when the answer could actually differ.
            if not self._cf_blocked_background:
                return False
            try:
                from .crawlee_utils import interactive_solve_allowed
            except Exception:
                return False
            if not interactive_solve_allowed():
                return False
            self._cf_blocked = None
            self._cf_blocked_background = False
        if not self._challenged():
            _cf_state.note_passed(_BASE_URL)
            return True

        print("[!] MangaFire: mangafire.to is behind a Cloudflare check.")
        if self._await_auto_clear():
            _cf_state.note_passed(_BASE_URL)
            return True

        # On a temporary profile, the shared one's saved clearance may pass
        # this check with nobody's help — try that before declaring the site
        # blocked or interrupting anyone. Grep TEMPORARY PROFILES.
        # A short settle rather than the full auto-clear wait: a valid saved
        # clearance passes at once or after one JS round, and the long wait was
        # already spent on the temporary profile — a background update check is
        # killed at 60s (see _PROFILE_WAIT_DEFAULT_S).
        if self._ephemeral and self._move_to_shared_profile():
            if not self._challenged() or self._await_auto_clear(_CF_SAVED_SESSION_SETTLE_S):
                _cf_state.note_passed(_BASE_URL)
                print("[*] MangaFire: the shared profile's saved session passed the check.")
                return True

        # A human is the only thing left, so BOTH gates apply: does this process
        # own a solver at all (capability), and may it interrupt someone right
        # now (permission)? The permission is context-scoped, so search,
        # --list-chapters and the library update-check never reach a window.
        # Cross-file: sites/crawlee_utils.py's "TWO SEPARATE QUESTIONS" block.
        try:
            from .crawlee_utils import (
                cf_solver_available,
                interactive_solve_allowed,
                warn_cf_rescue,
            )
        except Exception:
            self._mark_cf_blocked(
                "mangafire.to is behind a Cloudflare check and no solver is available"
            )
            return False

        if not interactive_solve_allowed():
            warn_cf_rescue(
                _BASE_URL,
                "needs a human to solve it, and this is a background operation "
                "(search / probe / update-check). Not opening a browser; re-run "
                "this series as a download to solve it once.",
                kind="background",
            )
            self._mark_cf_blocked(
                "mangafire.to is behind a Cloudflare check that needs a human, and "
                "this is a background operation",
                background=True,
            )
            return False

        why_not = _may_prompt()
        if why_not:
            self._mark_cf_blocked(
                f"mangafire.to is behind a Cloudflare check ({why_not})"
            )
            return False

        os.environ.pop(_FORCE_CF_ENV, None)  # "hold" ends here
        solved = False
        if self._backend is not None:
            solved = self._solve_cf_in_embedder()
        elif cf_solver_available():
            solved = self._solve_cf_via_zendriver()
        if not solved:
            solved = self._solve_cf_headed()
        _record_prompt_outcome(solved)
        if not solved:
            self._mark_cf_blocked(
                "the Cloudflare check on mangafire.to was not completed"
            )
            return False
        _cf_state.note_passed(_BASE_URL)
        print("[*] MangaFire: Cloudflare check passed - thanks. Resuming.")
        return True

    # -------------------- driver-agnostic touchpoints --------------------
    # The operations this reader needs, routed to whichever driver _start
    # established. Everything below here is written against these, so adding a
    # driver means implementing BrowserBackend — not editing _bootstrap/get_many.

    def _eval(self, script: str, arg=_EVAL_NOARG):
        if self._backend is not None:
            return (
                self._backend.evaluate(script)
                if arg is _EVAL_NOARG
                else self._backend.evaluate(script, arg)
            )
        return (
            self._page.evaluate(script)
            if arg is _EVAL_NOARG
            else self._page.evaluate(script, arg)
        )

    def _goto(self, url: str) -> None:
        if self._backend is not None:
            self._backend.goto(url, wait_until="domcontentloaded", timeout_ms=45000)
            return
        self._page.goto(url, wait_until="domcontentloaded", timeout=45000)

    def _alive(self) -> bool:
        """True when the live page still carries a bootstrapped reader. A SPA
        navigation (or a crash-and-reload) wipes window globals, so the fast
        path has to verify rather than assume."""
        try:
            return bool(self._eval("() => typeof window.__aioMfGetMany === 'function'"))
        except Exception:
            return False

    def _bootstrap(self, *, force: bool = False) -> bool:
        """Load a mangafire.to page and install window.__aioMfGetMany.

        ``force`` re-navigates even when the live page looks ready — the
        token-rejection path uses it to get a fresh document and a fresh scan
        (the site may have redeployed under us).

        On failure, self._reader_error holds a one-line reason that names each
        part the scan did or did not find; get_many raises it. Cloudflare and
        no-browser verdicts keep their own wording (_LAST_UNAVAILABLE_REASON).
        """
        self._reader_error = ""
        if not self._start():
            return False
        if not force:
            try:
                if self._ready and self._alive():
                    return True
            except Exception:
                pass
        self._ready = False
        # Navigate + scan is RETRIED as a unit. The in-page wait absorbs a
        # still-parsing document, but it cannot help when the document is
        # REPLACED under the scan (Cloudflare clearing mid-evaluate does exactly
        # that, and the pending promise dies with the old document). A fresh
        # navigation is the only cure for that, and it is cheap — so spend it
        # rather than failing the series on a transient. Cloudflare verdicts are
        # NOT retried here: _ensure_cleared already owns that decision, and
        # re-asking would re-poll a wall we have been told about.
        info: Optional[Dict[str, Any]] = None
        for attempt in range(_BOOTSTRAP_ATTEMPTS):
            last = attempt == _BOOTSTRAP_ATTEMPTS - 1
            try:
                self._goto(_BASE_URL + "/")
            except Exception as e:
                self._reader_error = f"could not load {_BASE_URL}: {e}"
                print(f"[!] MangaFire: {self._reader_error}")
                if last:
                    return False
                time.sleep(_BOOTSTRAP_RETRY_DELAY_S)
                continue
            # Cloudflare first. Probing while the interstitial is up finds
            # nothing and would be reported as a site change — the exact
            # misdiagnosis this guard exists to prevent.
            if not self._ensure_cleared():
                return False
            try:
                info = self._eval(_BOOTSTRAP_JS)
            except Exception as e:
                info = None
                self._reader_error = f"reader bootstrap failed: {e}"
            if isinstance(info, dict) and info.get("ok"):
                break
            if isinstance(info, dict):
                self._reader_error = _describe_bootstrap(info)
            elif not self._reader_error:
                self._reader_error = "reader bootstrap returned nothing usable"
            print(
                f"[!] MangaFire: {self._reader_error}"
                f"{'' if last else ' (retrying)'}"
            )
            if last:
                return False
            time.sleep(_BOOTSTRAP_RETRY_DELAY_S)
        if not isinstance(info, dict) or not info.get("ok"):
            return False

        self._ready = True
        self._reader_error = ""
        self._reader_info = dict(info)
        _discard_legacy_token_cache()
        mode = "plain JSON" if info.get("plain") else "decoder found"
        print(
            f"[*] MangaFire: API reader ready ({info.get('signer')}, "
            f"{info.get('base')}, {mode})"
        )
        return True

    def get_many(
        self,
        specs: Sequence[Tuple[str, Sequence[Tuple[str, Any]]]],
        gap_s: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """Read a batch of API paths, in order, in ONE evaluate.

        Returns one dict per spec: {"status": int, "data"?: Any, "code"?: str,
        "message"?: str, "text"?: str, "error"?: str, "build"?: str}. HTTP
        failures come back as data, not exceptions — api_get_many (the public
        wrapper) decides which of them are retryable.

        Raises MangaFireSigningError when no reader can be brought up, and for
        a token the server still rejects after a fresh bootstrap. A rejected
        token is retried ONCE with a fresh navigation + scan (the site may have
        redeployed mid-run) — UNLESS the device clock is off, which no
        re-bootstrap can fix (tokens are bucketed by the device clock).
        Raises MangaFireReadError when the evaluate itself fails (see
        _run_batch).
        """
        if not self._bootstrap():
            raise MangaFireSigningError(self._unavailable_message())
        payload = [[path, [[k, v] for k, v in pairs]] for path, pairs in specs]
        gap_ms = max(0, int(gap_s * 1000))
        results = self._run_batch(payload, gap_ms)

        rejected = [i for i, r in enumerate(results) if _is_token_rejection(r)]
        if any(_is_cloudflare_block(r) for r in results):
            # Clearance lapsed mid-run. The read is retryable (api_get_many
            # raises on it); make the NEXT call re-navigate, which re-runs
            # _ensure_cleared, instead of reusing this page.
            self._ready = False
        if not rejected:
            return results
        offset = (self._reader_info or {}).get("offsetS")
        if isinstance(offset, (int, float)) and abs(offset) > _CLOCK_SKEW_LIMIT_S:
            raise MangaFireSigningError(_clock_message(offset))
        build_before = (self._reader_info or {}).get("build") or "?"
        print("[*] MangaFire: API token rejected - reloading the site's signer once.")
        if not self._bootstrap(force=True):
            raise MangaFireSigningError(self._unavailable_message())
        retry = self._run_batch([payload[i] for i in rejected], gap_ms)
        for slot, out in zip(rejected, retry):
            results[slot] = out
        if any(_is_token_rejection(r) for r in retry):
            info = self._reader_info or {}
            offset = info.get("offsetS")
            if isinstance(offset, (int, float)) and abs(offset) > _CLOCK_SKEW_LIMIT_S:
                raise MangaFireSigningError(_clock_message(offset))
            raise MangaFireSigningError(
                "MangaFire rejected the API token even after reloading the site's "
                f"signer (build {build_before} -> {info.get('build') or '?'}; "
                f"clock offset {offset if offset is not None else '?'}s) - the "
                "site's signing has likely changed"
            )
        return results

    def _run_batch(self, payload: List[Any], gap_ms: int) -> List[Dict[str, Any]]:
        """One evaluate over the in-page reader. A failed evaluate (page
        crashed, document replaced) marks the reader stale so the next call
        re-bootstraps, and surfaces as a retryable read error."""
        try:
            out = self._eval(_GET_MANY_JS, [payload, gap_ms])
        except Exception as e:
            self._ready = False
            raise MangaFireReadError(f"in-page API read failed: {e}") from e
        if not isinstance(out, list) or len(out) != len(payload):
            self._ready = False
            raise MangaFireReadError("in-page API read returned a malformed batch")
        return [r if isinstance(r, dict) else {"status": 0, "error": "malformed"} for r in out]

    def _unavailable_message(self) -> str:
        why = self._reader_error or _LAST_UNAVAILABLE_REASON or "browser-backed reader unavailable"
        return f"could not read the MangaFire API ({why})"

    def _cleanup(self) -> None:
        """Tear the live context down — WITHOUT giving the profile back.

        Deliberately does not touch the profile lock: every caller here is a
        teardown-then-relaunch (headless/headed mode switch, UA relaunch), and
        releasing between the two halves would let a peer process take the
        profile mid-handoff — in the worst case handing the user a verification
        window for a browser that is about to be replaced. close() owns the
        release.
        """
        # Drop the reference only — the backend instance is owned by
        # sites/browser_backend.py's registry (and closed by its atexit hook),
        # not by this session. Closing it here would tear down a browser other
        # consumers are still using.
        self._backend = None
        for attr, closer in (("_context", "close"), ("_pw", "stop")):
            obj = getattr(self, attr, None)
            if obj is None:
                continue
            try:
                getattr(obj, closer)()
            except Exception:
                pass
            setattr(self, attr, None)
        self._page = None
        self._headless = None

    def close(self) -> None:
        self._cleanup()
        # Release AFTER the context is closed: context.close() is what flushes
        # the cookie jar to the profile dir, so handing the lock over any
        # earlier would let the next process open the profile mid-write.
        self._release_profile()


# ---------------------------------------------------------------------------
# Daemon-thread bridge. See the module header for why Patchright cannot simply
# be called from whichever thread happens to want a token.
# ---------------------------------------------------------------------------
_REQUEST_QUEUE: "queue.Queue" = queue.Queue()
_WORKER_STARTED = False
_WORKER_LOCK = threading.Lock()
_WORKER_THREAD: Optional[threading.Thread] = None
_SESSION: Optional[_SignerSession] = None  # owned by the worker thread
_SHUTDOWN_SENTINEL = object()


def _worker_loop() -> None:
    global _SESSION
    while True:
        item = _REQUEST_QUEUE.get()
        if item is _SHUTDOWN_SENTINEL:
            try:
                if _SESSION is not None:
                    try:
                        _SESSION.close()
                    except Exception:
                        pass
                    _SESSION = None
            finally:
                return
        try:
            fut, fn_name, args, kwargs, interactive = item
        except (TypeError, ValueError):
            continue
        if fut.cancelled():
            continue
        try:
            if _SESSION is None:
                _SESSION = _SignerSession()
            with _caller_permission(interactive):
                result = getattr(_SESSION, fn_name)(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 — propagate to the caller
            try:
                fut.set_exception(exc)
            except _futures.InvalidStateError:
                pass
        else:
            try:
                fut.set_result(result)
            except _futures.InvalidStateError:
                pass


def _ensure_worker() -> None:
    global _WORKER_STARTED
    if _WORKER_STARTED:
        return
    with _WORKER_LOCK:
        if _WORKER_STARTED:
            return
        global _WORKER_THREAD
        _WORKER_THREAD = threading.Thread(
            target=_worker_loop, name="mangafire-pw", daemon=True
        )
        _WORKER_THREAD.start()
        _WORKER_STARTED = True


def _caller_permission(interactive: bool):
    """Re-enter the CALLER's "may a human be asked to solve a challenge"
    permission on the worker thread.

    WHY: the permission is a ContextVar (sites/crawlee_utils.py,
    _INTERACTIVE_SOLVE), and a Python thread starts with an EMPTY context — it
    does not inherit the spawner's (verified on 3.13: set True on the main thread,
    a new thread reads False). The worker is a long-lived thread, so without this
    every check in _SignerSession read the default False: a desktop download
    could never reach the verification window, and nothing here could tell a
    search from a download. Scoped per call, so one caller's grant never leaks
    into the next caller's request.
    """
    try:
        from .crawlee_utils import interactive_solving
    except Exception:
        import contextlib

        return contextlib.nullcontext()
    return interactive_solving(bool(interactive))


def _call(fn_name: str, *args, _timeout_s: float = _SIGN_TIMEOUT_S, **kwargs):
    _ensure_worker()
    fut: _futures.Future = _futures.Future()
    _REQUEST_QUEUE.put((fut, fn_name, args, kwargs, _interactive_allowed()))
    try:
        return fut.result(timeout=_timeout_s)
    except _futures.TimeoutError:
        fut.cancel()
        raise


# ----------------------------- public API -----------------------------

# HTTP statuses a read may recover from by being retried later: rate limiting
# and server-side failure. 0 is the in-page reader's "no HTTP answer at all"
# (network error, signer threw, decode failed).
_RETRYABLE_STATUSES = frozenset({0, 408, 425, 429})

# Per-item allowance on top of the bridge timeout: a batch evaluate reads its
# items sequentially, so a fixed timeout would fail long batches that are
# merely long. Generous on purpose — a hang still ends, a slow page does not
# get killed mid-list.
_PER_ITEM_TIMEOUT_S = 10.0


def _is_retryable(result: Dict[str, Any]) -> bool:
    status = int(result.get("status") or 0)
    if status in _RETRYABLE_STATUSES or status >= 500:
        return True
    # Cloudflare's page instead of the API's JSON: clearance lapsed mid-run.
    # get_many has already marked the page stale, so a retry re-navigates.
    if _is_cloudflare_block(result):
        return True
    # A 200 we could not turn into JSON (decoder threw, body unparseable) is
    # not the caller's "empty answer"; treating it as data would let a
    # chapter list end early. Retry it like a transport failure.
    return 200 <= status < 300 and "data" not in result


def api_get_many(
    specs: Sequence[Tuple[str, Sequence[Tuple[str, Any]]]],
    *,
    gap_s: float = 0.0,
) -> List[Dict[str, Any]]:
    """Read several API paths in ONE browser round-trip, all-or-nothing.

    Each spec is ``(path, pairs)``: `path` is relative to the site's API base
    (e.g. `/titles/dkw/chapters`; the base, `/api/v2` today, is discovered
    from the site's own bundle) and `pairs` an ordered sequence of query
    params. `gap_s` spaces the reads inside the batch (callers pass their
    MANGAFIRE_DELAY_REQUEST throttle).

    Returns one dict per spec: {"status", "data", "code", "message", ...}.
    4xx answers other than rate limiting (404 for an unknown id, say) come
    back as results — the caller knows whether "missing" is an answer.

    Raises:
      MangaFireReadError — any item rate-limited (429), server-failed (5xx),
        unreachable, undecodable, or the bridge timed out. All-or-nothing ON
        PURPOSE: a chapter list with a missing page must fail and be retried,
        never be returned (and persisted) short.
      MangaFireSigningError — no reader could be brought up (no browser,
        Cloudflare, the site's signer not found, token rejected after a fresh
        bootstrap, device clock off).
    """
    specs = [(path, list(pairs)) for path, pairs in specs]
    if not specs:
        return []
    timeout = _BOOTSTRAP_TIMEOUT_S + _PER_ITEM_TIMEOUT_S * len(specs) + gap_s * len(specs)
    try:
        results = _call("get_many", specs, gap_s, _timeout_s=timeout)
    except _futures.TimeoutError as e:
        raise MangaFireReadError(
            f"MangaFire API read timed out after {timeout:.0f}s ({len(specs)} request(s))"
        ) from e
    for (path, _pairs), result in zip(specs, results):
        if _is_retryable(result):
            detail = result.get("error") or result.get("message") or ""
            raise MangaFireReadError(
                f"MangaFire API read of {path} failed with status "
                f"{result.get('status') or 'none'}{': ' + str(detail)[:160] if detail else ''}",
                status=int(result.get("status") or 0),
            )
    return results


def api_get(path: str, pairs: Sequence[Tuple[str, Any]] = ()) -> Dict[str, Any]:
    """Single-read convenience over api_get_many; same contract and errors."""
    return api_get_many([(path, list(pairs))])[0]


def profile_contended() -> bool:
    """True once this process has found the shared browser profile held by
    another AIO process. A failure after that may be the contention's doing
    rather than the site's — sites/mangafire.py:search reports it as busy."""
    return _PROFILE_CONTENDED

# How long interpreter exit waits for a session on a TEMPORARY profile to close
# and delete its folder. Measured 2026-10-17: without the wait the daemon died
# mid-close and left a ~17 MB folder per contended process (a Check All burst
# would leave one per check until the next fallback swept them).
_SHUTDOWN_JOIN_S = 5.0


def _shutdown() -> None:
    """Best-effort at-exit close. The daemon dies with the interpreter either
    way; this gives Chromium a chance to exit cleanly.

    Joins (bounded) ONLY for a temporary profile, whose close() also deletes
    the folder. The shared profile keeps the old no-wait exit: its folder is
    meant to persist, and a slow close must not delay every process exit.
    Reading _SESSION from this thread is a benign race — the worst case is one
    skipped or one unnecessary wait, and _sweep_ephemeral_profiles is the
    backstop for a folder that still survives.
    """
    if not _WORKER_STARTED:
        return
    try:
        _REQUEST_QUEUE.put_nowait(_SHUTDOWN_SENTINEL)
    except queue.Full:
        pass
    session = _SESSION
    if session is not None and getattr(session, "_ephemeral", False) and _WORKER_THREAD:
        _WORKER_THREAD.join(timeout=_SHUTDOWN_JOIN_S)


atexit.register(_shutdown)
