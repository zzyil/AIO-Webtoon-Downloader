package com.aio.downloader.browser

/**
 * One browser session as Python drives it (`aio_android._WebViewBackend`, whose
 * module header lists these signatures): positional, primitives only, anything
 * structured as a JSON string. `tests/test_android_browser_backend.py` pins the
 * Python side of the names.
 *
 * Two implementations, so that the engine cannot tell where the page lives:
 * [ProfileBridge] is the WebView itself (main process); `engine/BrowserClient.kt`
 * is an engine process's stand-in, whose calls travel to a ProfileBridge. A
 * method added here also needs its line in that file's `invokeOp`.
 */
interface BrowserProfile {
    /** Navigates and waits for the load. A bot check is a loaded page. */
    fun goto(url: String, timeoutMs: Int)

    /** A JS function expression; argJson "" = no argument. Returns the resolved value as JSON. */
    fun evaluate(script: String, argJson: String): String
    fun content(): String
    fun waitForSelector(selector: String, timeoutMs: Int): Boolean
    fun userAgent(): String

    /** Raw `a=b; c=d` header text. */
    fun cookies(url: String): String

    /**
     * Past [url]'s check without asking anybody (QuietPass.kt). [rejected]: the
     * cf_clearance just refused, or "". JSON `{outcome, cookies, userAgent}`.
     */
    fun passQuietly(url: String, rejected: String): String

    /** Asks the person. JSON `{cookies, userAgent}`. */
    fun solveChallenge(url: String, timeoutMs: Int): String
}
