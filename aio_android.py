"""The two adapters between Kotlin objects and the engine's embedder seams.

Owns: _WebViewBackend (Kotlin's browser as a sites/browser_backend.py
BrowserBackend) and _BridgeImageCodec (Android's platform codec as a
image_codec.py backend), and the two functions that install them. The
Android environment, argv and process lifetime live in aio_core/hosts/.
Desktop code must not import this module.

Who installs what, via Chaquopy:
- an engine process (one per job): both, before aio-dl.py is imported (grep
  boot_android in aio_core/hosts/engine_child.py);
- the main process: the image codec only, for metadata edits and covers
  made from archives (grep prepareImages in android/.../web/CoreHost.kt).

Depends on: sites.browser_backend and image_codec, both lazily.
Tests: tests/test_android_browser_backend.py, tests/test_image_codec.py.

---------------------------------------------------------------------------
THE JNI BOUNDARY

Chaquopy marshals str/int/bool/float painlessly. Keyword arguments, dicts and
lists of dicts do NOT survive the trip to a Kotlin object, and a java.util.List
does not arrive as a Python iterable (a Java ARRAY does convert). So the Kotlin
side is deliberately POSITIONAL and PRIMITIVES-ONLY, anything structured crosses
as a JSON string, and the classes below adapt that to the richer protocols:

    forProfile(profile: String) -> BrowserProfile         // one browser session
      .goto(url: String, timeoutMs: Int)
      .evaluate(script: String, argJson: String) -> String   // "" == no arg; returns JSON
      .content() -> String
      .waitForSelector(selector: String, timeoutMs: Int) -> Boolean
      .userAgent() -> String
      .cookies(url: String) -> String                        // raw "a=b; c=d" header
      .passQuietly(url: String, rejected: String) -> String   // JSON {outcome, cookies, userAgent}
      .solveChallenge(url: String, timeoutMs: Int) -> String  // JSON {cookies, userAgent}

    decodeToPng(data: ByteArray) -> ByteArray
    encodeWebp(png: ByteArray, quality: Int, lossless: Boolean) -> ByteArray
    formats() -> String                                      // "WEBP,AVIF"

Names and positions are a contract nothing checks at compile time: a rename on
one side fails only at run time. The Kotlin halves are browser/BrowserProfile.kt
and core/ImageCodecBridge.kt.

Why `forProfile`: the profile names the sites ask for ("mangafire", "fetch",
"cf") are separate SESSIONS. MangaFire's API reader keeps
`window.__aioMfGetMany` in a live page for the whole run, so an unrelated
fetch_html_playwright navigation sharing that WebView would wipe it, depending
on which sites a run happened to touch. Cookies are shared across profiles all
the same (CookieManager is process-global), which is what makes one solved
challenge count everywhere.
---------------------------------------------------------------------------
"""

from __future__ import annotations

import functools
import json
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Browser backend
# ---------------------------------------------------------------------------


# Local "no argument supplied" sentinel for _WebViewBackend.evaluate. Distinct
# from sites.browser_backend.NOARG only because that module is imported lazily;
# both are honoured. See evaluate's docstring.
_NOARG = object()


def _parse_cookie_header(raw: str, url: str) -> List[Dict[str, str]]:
    """Turn CookieManager's flat "a=b; c=d" string into the backend's
    [{name, value, domain, path}] shape.

    Android's CookieManager.getCookie gives us NO domain, path, or HttpOnly
    metadata — only the pairs that would be sent to that URL. That is
    sufficient here because the sole consumer, sites/crawlee_utils.get_cf_session,
    only ever does `session.cookies.set(name, value, domain=...)`. Domain is
    synthesized from the URL, which is exactly the scope the browser applied.
    """
    host = urlparse(url).netloc or ""
    cookies: List[Dict[str, str]] = []
    for part in (raw or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, _, value = part.partition("=")
        name = name.strip()
        if not name:
            continue
        cookies.append(
            {"name": name, "value": value.strip(), "domain": host, "path": "/"}
        )
    return cookies


def _plain_errors(method: Callable) -> Callable:
    """Turn a Java exception into a RuntimeError with its message alone.

    Chaquopy's str() of a Java exception carries the whole Java stack trace,
    and the sites put str(e) into the text the user reads ("could not load
    https://mangafire.to: ..."). Anything else passes through untouched.
    """

    @functools.wraps(method)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            return method(*args, **kwargs)
        except Exception as e:
            get_message = getattr(e, "getMessage", None)  # java.lang.Throwable
            if get_message is None:
                raise
            message = get_message()
        raise RuntimeError(str(message or "the browser call failed"))

    return call


class _WebViewBackend:
    """BrowserBackend over an Android WebView, reached through the Kotlin
    bridge described in the module header.

    No lock of its own: sites/mangafire_vrf.py serializes every call onto one
    worker thread, and the WebView side marshals each call onto the main looper
    anyway (a WebView is main-thread-only).
    """

    def __init__(self, bridge: Any, profile: str = "default") -> None:
        self._bridge = bridge
        self._profile = profile

    # -- navigation / evaluation ------------------------------------------

    @_plain_errors
    def goto(
        self, url: str, *, wait_until: str = "domcontentloaded", timeout_ms: int = 45_000
    ) -> None:
        # wait_until is dropped on purpose: WebView reports onPageFinished, with
        # no networkidle equivalent. The Kotlin side resolves goto() there, which
        # is closest to "domcontentloaded" — the only value any caller passes.
        self._bridge.goto(url, int(timeout_ms))

    @_plain_errors
    def evaluate(self, script: str, arg: Any = _NOARG) -> Any:
        """See sites/browser_backend.py's module header for the contract. The
        promise-awaiting and function-invocation wrapper live on the KOTLIN
        side, because only it can hold the evaluateJavascript callback.

        Encoding note: `argJson` is "" for "no argument" rather than "null",
        since `null` is itself a legal argument value.

        TWO sentinels are accepted. The default has to be a local one because
        browser_backend is imported lazily (a run that never touches a browser
        must not pay for the import), so it cannot be spelled in the signature —
        but callers holding the real `bb.NOARG` must work too. Plain None
        cannot stand in for either: it would serialize to "null" and invoke a
        no-arg script as `fn(null)`.
        """
        from sites import browser_backend as bb

        no_arg = arg is _NOARG or arg is bb.NOARG
        arg_json = "" if no_arg else json.dumps(arg)
        raw = self._bridge.evaluate(script, arg_json)
        if raw is None or raw == "":
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            # A non-JSON return means the page handed back something
            # unserializable. Surface the string rather than raising — the
            # MangaFire reader bootstrap checks isinstance(dict) and reports its
            # own error.
            return raw

    @_plain_errors
    def content(self) -> str:
        return self._bridge.content() or ""

    def wait_for_selector(self, selector: str, *, timeout_ms: int = 10_000) -> bool:
        try:
            return bool(self._bridge.waitForSelector(selector, int(timeout_ms)))
        except Exception:
            return False

    # -- identity -----------------------------------------------------------

    def user_agent(self) -> str:
        try:
            return self._bridge.userAgent() or ""
        except Exception:
            return ""

    def cookies(self, url: str) -> List[Dict[str, str]]:
        try:
            return _parse_cookie_header(self._bridge.cookies(url), url)
        except Exception:
            return []

    # -- anti-bot -----------------------------------------------------------

    @property
    def supports_challenge_solving(self) -> bool:
        # True, and this is the one place Android beats desktop: the challenge
        # is shown to a human who taps it, in a real Chromium with a real UA,
        # instead of zendriver driving a headless browser at it.
        return True

    @_plain_errors
    def solve_challenge(
        self, url: str, *, timeout_s: float = 45.0, interactive: bool = True
    ) -> Dict[str, Any]:
        return self._pass(self._bridge.solveChallenge(url, int(timeout_s * 1000)), url)

    @_plain_errors
    def pass_quietly(self, url: str, *, rejected: str = "") -> Dict[str, Any]:
        return self._pass(self._bridge.passQuietly(url, rejected), url)

    @staticmethod
    def _pass(raw: Optional[str], url: str) -> Dict[str, Any]:
        """The bridge's JSON as {outcome, cookies, user_agent}; outcome "" from solveChallenge."""
        try:
            data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            data = {}
        cookies = data.get("cookies")
        if isinstance(cookies, str):
            cookies = _parse_cookie_header(cookies, url)
        elif not isinstance(cookies, list):
            cookies = []
        return {
            "outcome": str(data.get("outcome") or ""),
            "cookies": cookies,
            "user_agent": str(data.get("userAgent") or data.get("user_agent") or ""),
        }

    # -- lifecycle ----------------------------------------------------------

    def close(self) -> None:
        # The WebView lives in the app's main process, which drops an engine's
        # sessions when that engine ends (grep BrowserSession in
        # engine/RemoteBrowser.kt). Nothing to do here.
        pass

    @property
    def unavailable_reason(self) -> Optional[str]:
        return None if self._bridge is not None else "no WebView bridge installed"


def set_browser_bridge(bridge: Any) -> None:
    """Install the Kotlin WebView bridge (or None to remove it).

    `bridge` is a FACTORY, not a session: each profile gets its own WebView via
    `bridge.forProfile(name)`. See the module header for why that split is load
    bearing rather than cosmetic.

    Installing this is what turns MangaFire and Cloudflare-challenged sites from
    hard failures into working downloads — every consumer
    (sites/mangafire_vrf.py, sites/playwright_utils.py, sites/crawlee_utils.py)
    already checks `browser_backend.custom_backend()` and diverts when one is
    present.
    """
    from sites import browser_backend as bb

    if bridge is None:
        bb.set_backend_factory(None)
        return
    bb.set_backend_factory(
        lambda profile: _WebViewBackend(bridge.forProfile(profile), profile)
    )


# ---------------------------------------------------------------------------
# Image codec bridge
#
# Chaquopy's own Pillow 11.0.0 wheel ships no `_webp.so`: with it,
# `im.save(format="WebP")` raises KeyError('WEBP') and `Image.open` on a WebP
# raises UnidentifiedImageError. The app bundles a Pillow built with WebP
# (android/wheels/README.md), so for WebP this bridge is the fallback when that
# wheel does not match. Android's PLATFORM has a WebP codec;
# image_codec.py wires it in by registering opener/saver shims in PIL's
# OWN dispatch tables, only for a format Pillow lacks, so the engine's
# Image.open / im.save sites need no Android branch. Read that module's header
# before changing anything here.
#
# The image payload crosses as a `ByteArray`. Base64 would also be safe and is
# deliberately NOT used: a 33% size tax and an extra copy each way on a payload
# that can be tens of megabytes.
# ---------------------------------------------------------------------------


class _BridgeImageCodec:
    """image_codec.ImageCodecBackend over the Kotlin ImageCodecBridge.

    Adapts two shapes at the boundary: Kotlin returns a `ByteArray`, which
    arrives as a `bytearray` where PIL's writers want `bytes`, and a
    comma-joined String where Python wants a set.

    Re-entrant, which is required (see image_codec.py's THREADING note):
    aio-dl.py encodes pages from a ThreadPoolExecutor, and unlike the WebView
    bridge there is no main-thread hop here — BitmapFactory and Bitmap.compress
    are ordinary thread-safe calls.
    """

    def __init__(self, bridge: Any) -> None:
        self._bridge = bridge

    def decode_to_png(self, data: bytes) -> bytes:
        return bytes(self._bridge.decodeToPng(data) or b"")

    def encode_webp(self, png: bytes, quality: int, lossless: bool) -> bytes:
        return bytes(self._bridge.encodeWebp(png, int(quality), bool(lossless)) or b"")

    def formats(self) -> set:
        # Comma-joined rather than a collection: a Kotlin List does not arrive
        # as a Python iterable, and a one-line split is cheaper than JSON for a
        # value with no structure.
        raw = self._bridge.formats() or ""
        return {part.strip().upper() for part in str(raw).split(",") if part.strip()}


def set_image_codec_bridge(bridge: Any) -> str:
    """Install the Kotlin image-codec bridge (or None to remove it), then
    register the PIL shims it makes possible.

    Returns the JSON capability snapshot, so the caller can log in one line
    what the install actually bought — on a device that is the difference
    between "WebP works now" and "the bridge is installed but Pillow already
    had a codec, so nothing changed".

    NEVER RAISES: boot_android calls it unguarded, and an engine without a
    WebP codec is worth far more than no engine.
    """
    try:
        import image_codec

        image_codec.set_backend(None if bridge is None else _BridgeImageCodec(bridge))
        image_codec.install_pillow_shims()
    except Exception as exc:  # noqa: BLE001 - reported, never raised
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})
    return image_capabilities()


def image_capabilities() -> str:
    """What this process can do with images, as JSON.

    The hosts log it (it is what set_image_codec_bridge returns); a UI that wants
    to gate a control on a codec should read the `effective_*` keys:

        pillow_webp_decode      Pillow's OWN codec is present (features.check).
        pillow_webp_encode      Pillow's OWN saver is registered — i.e. NOT ours.
        bridge_formats          what the host codec declares it can decode.
        bridge_installed        formats actually shimmed into PIL.
        effective_webp          WebP works by SOME route, read AND write. One
                                key is honest here because the shim installs the
                                WebP opener and saver together.
        effective_avif_decode   AVIF can be READ by some route.
        effective_avif_encode   AVIF can be WRITTEN. Split from decode because
                                they really differ: `Bitmap.CompressFormat` has
                                no AVIF, so the bridge registers an AVIF opener
                                and no saver, and an AVIF write raises
                                KeyError('AVIF').

    Never raises.
    """
    try:
        import image_codec

        return json.dumps(image_codec.capabilities())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})
