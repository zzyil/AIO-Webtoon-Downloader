package com.aio.downloader.browser

/**
 * The pure half of the WebView browser backend: the JavaScript this app injects
 * into pages, and the "is this a bot check?" rule.
 *
 * NO ANDROID IMPORTS, on purpose.
 * The fiddly parts of a browser bridge are string construction and pattern
 * matching, and both are testable with `gradlew :app:testDebugUnitTest` and no
 * device in the loop. Everything that genuinely needs a WebView lives next door
 * in WebViewBridge.kt.
 *
 * Cross-file: sites/browser_backend.py's module header states the evaluate()
 * contract this file implements; sites/crawlee_utils.py owns the desktop copy of
 * the challenge phrase list (grep _CF_CHALLENGE_PHRASES).
 */

/**
 * Wrap a caller's script into something `WebView.evaluateJavascript` can drive,
 * and route the result back through the `AioBridge` JavaScript interface.
 *
 * THE WHOLE REASON THIS EXISTS: Playwright's `page.evaluate` awaits a returned
 * promise before handing the value back. `WebView.evaluateJavascript` does NOT
 * — its callback fires with the SYNCHRONOUS result, so an async function comes
 * back as the string `{}` (a stringified un-awaited Promise). MangaFire's
 * `_BOOTSTRAP_JS` returns a promise and `_GET_MANY_JS` is an async function,
 * so without this wrapper every API read comes back empty and the failure looks
 * like a changed site rather than a broken bridge.
 *
 * @param callbackId  correlates the async settle back to a waiting caller.
 * @param script      a JS **function expression** ("() => …", "async (a) => …"),
 *                    per the browser_backend contract. A non-function value is
 *                    passed through as-is, which keeps a plain expression usable.
 * @param argJson     the single argument as JSON, or "" for "no argument".
 *                    Empty string rather than "null" because `null` is itself a
 *                    legal argument value — the same distinction
 *                    sites/browser_backend.py draws with its NOARG sentinel.
 */
fun buildEvalScript(callbackId: String, script: String, argJson: String): String {
    val arg = if (argJson.isEmpty()) "" else "JSON.parse(${jsQuote(argJson)})"
    // `__settle` decides ok/failure INSIDE the page, because a result that
    // cannot be JSON-serialized has to come back as an error rather than as a
    // silent null — otherwise a caller sees "the reader returned nothing" and
    // goes looking at the site.
    return """
(function () {
  var __id = ${jsQuote(callbackId)};
  var __settle = function (ok, value) {
    var payload;
    if (ok) {
      try {
        payload = JSON.stringify(value);
      } catch (e) {
        ok = false;
        payload = 'result is not JSON-serializable: ' + e;
      }
      // JSON.stringify(undefined) evaluates to undefined, not to a string.
      if (ok && payload === undefined) payload = 'null';
    } else {
      payload = String(value);
    }
    AioBridge.settle(__id, ok, payload);
  };
  try {
    var __fn = ($script);
    var __out = (typeof __fn === 'function') ? __fn($arg) : __fn;
    Promise.resolve(__out).then(
      function (v) { __settle(true, v); },
      function (e) { __settle(false, (e && e.message) || e); }
    );
  } catch (e) {
    __settle(false, (e && e.message) || e);
  }
})();
"""
}

/**
 * Page state the challenge rule needs, as one round-trip.
 *
 * Bounded text slice on purpose: a manga chapter page's innerText can be
 * hundreds of KB, all of it crossing the JNI boundary as a string for a check
 * that only ever looks at a handful of phrases.
 */
const val CHALLENGE_PROBE_JS: String = """
() => {
  const d = document;
  const body = d.body ? (d.body.innerText || '') : '';
  // _cf_chl_opt: the check's own settings. Not any challenge-platform script: pages
  // behind Cloudflare without a check load one too (.../scripts/jsd/main.js).
  const marker = !!window._cf_chl_opt || !!d.querySelector(
    '#challenge-form, #challenge-running, #cf-chl-widget, [id^="cf-chl"], ' +
    'script[src*="challenge-platform"]:not([src*="/jsd/"])'
  );
  return { title: d.title || '', text: body.slice(0, 4000), marker: marker, url: location.href,
           loading: d.readyState === 'loading' };
}
"""

/**
 * Kept in sync with sites/crawlee_utils.py's `_CF_CHALLENGE_PHRASES` — that file
 * is the reference. Lowercase; matching lowercases the haystack.
 */
val CHALLENGE_PHRASES: List<String> = listOf(
    "just a moment",
    "checking your browser",
    "enable javascript and cookies",
    "verifying you are human",
    "cf-browser-verification",
    "cloudflare ray id",
    "cf_chl_opt",
    "challenge-platform",
)

/**
 * Cloudflare's "Sorry, you have been blocked" page: a refusal, with nothing to pass.
 * Ask before [looksLikeChallenge], which its "Ray ID" also satisfies.
 */
fun looksLikeBlock(text: String): Boolean {
    val t = text.lowercase()
    return "you have been blocked" in t && "cloudflare ray id" in t
}

/** An HTTP status that means the site is down. 503 is not one: Cloudflare serves checks with it (as with 403 and 429). */
fun isServerDown(status: Int): Boolean = status in 500..599 && status != 503

/**
 * True when the loaded page is an anti-bot interstitial rather than content.
 *
 * WHY THE LENGTH GATE: WebView gives us no status code at `onPageFinished`, so
 * the desktop's "403/429/503 plus one phrase" branch is unavailable here and a
 * bare phrase match would fire on any series page whose synopsis happens to
 * contain "just a moment". A real interstitial is a handful of words; a real
 * page is not. So a phrase only counts when the page is also SHORT — which is
 * the same shape as the desktop's other branch (200 + `len(text) < 15_000`),
 * tightened because innerText excludes the markup the desktop was measuring.
 *
 * A challenge DOM node is trusted on its own: it is unambiguous, and the widget
 * can finish rendering before the surrounding text does.
 */
fun looksLikeChallenge(title: String, text: String, marker: Boolean): Boolean {
    if (marker) return true
    if (text.length >= CHALLENGE_MAX_BODY_CHARS) return false
    val haystack = (title + "\n" + text).lowercase()
    return CHALLENGE_PHRASES.any { it in haystack }
}

/** What a page that may be behind a check shows. Down: past the check, but the site's own server failed. */
enum class PageState { Loading, Check, Blocked, Down, Passed }

/**
 * [CHALLENGE_PROBE_JS]'s answer as one verdict. Order matters: Cloudflare's page
 * for a server that is down, and its block page, both name a "Ray ID", which
 * [looksLikeChallenge] takes for a check. [httpStatus]: 0 when the page came without an error.
 */
fun pageState(title: String, text: String, marker: Boolean, loading: Boolean, httpStatus: Int): PageState = when {
    marker -> PageState.Check
    isServerDown(httpStatus) -> PageState.Down
    looksLikeBlock(text) -> PageState.Blocked
    looksLikeChallenge(title, text, marker = false) -> PageState.Check
    loading || (title.isBlank() && text.isBlank()) -> PageState.Loading
    else -> PageState.Passed
}

/** The cf_clearance in a raw `a=b; c=d` cookie header, or "". */
fun clearanceIn(cookies: String): String =
    cookies.split(';').map { it.trim() }.firstOrNull { it.startsWith("cf_clearance=") }?.substringAfter('=').orEmpty()

private const val CHALLENGE_MAX_BODY_CHARS = 2_000

/**
 * Quote [raw] as a JavaScript string literal.
 *
 * Hand-rolled rather than `JSONObject.quote`, which on Android leaves U+2028 and
 * U+2029 unescaped (see below).
 *
 * Two escapes beyond the obvious ones, both of which turn a valid payload into a
 * syntax error at injection time if omitted: U+2028/U+2029 are legal inside a
 * JSON string but are literal line terminators in JS SOURCE, and `<` is escaped
 * so no payload can ever spell `</script`.
 */
fun jsQuote(raw: String): String {
    val sb = StringBuilder(raw.length + 16)
    sb.append('"')
    for (ch in raw) {
        when (ch) {
            '\\' -> sb.append("\\\\")
            '"' -> sb.append("\\\"")
            '\n' -> sb.append("\\n")
            '\r' -> sb.append("\\r")
            '\t' -> sb.append("\\t")
            '\b' -> sb.append("\\b")
            '\u000C' -> sb.append("\\f")
            '\u2028' -> sb.append("\\u2028")
            '\u2029' -> sb.append("\\u2029")
            '<' -> sb.append("\\u003C")
            else -> if (ch < ' ') sb.append("\\u%04x".format(ch.code)) else sb.append(ch)
        }
    }
    sb.append('"')
    return sb.toString()
}

/**
 * Host of [url]: scheme, userinfo, port, path and query stripped. A bare
 * authority with no scheme works too. Empty input comes back empty.
 *
 * Only ever used for identity — keying the "already asked this host" set — and
 * for naming the site to the user and the log, so it does not need to be a URL
 * parser, and deliberately is not one.
 */
fun hostOf(url: String): String {
    val afterScheme = url.substringAfter("://", url)
    val authority = afterScheme.substringBefore('/').substringBefore('?')
    return authority.substringAfter('@').substringBefore(':').ifEmpty { url }
}
