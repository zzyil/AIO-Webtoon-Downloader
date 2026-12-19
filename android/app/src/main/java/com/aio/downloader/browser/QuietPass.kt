package com.aio.downloader.browser

import android.content.Context
import android.util.Log
import android.webkit.CookieManager
import android.webkit.WebSettings
import org.json.JSONObject
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Semaphore
import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock

/**
 * Gets a job past a host's Cloudflare check without anybody's help: with the
 * pass the WebView already has, or by loading the site in a page nobody sees
 * and letting the check clear by itself (measured on a tablet 2026-12-16: about
 * ten seconds in front and in the background, sixteen with the screen off; all
 * with web/RunService.kt up, without which a background app has no network).
 *
 * Who calls this: [ProfileBridge.passQuietly], for `sites/crawlee_utils.py`
 * `get_cf_session` (any kind of job). It never asks a person; that is
 * [ChallengeSolver], which Python calls only for a download.
 *
 * Process-wide on purpose, unlike [BrowserSession]: every job is a process of
 * its own, but they share this cookie store, so one clear per host serves them
 * all. Two jobs (or sixteen search workers) on one host wait for one page, and
 * a host whose check did not clear is not tried again for [RETRY_AFTER_MS], or a
 * sweep over twenty series of one site would wait twenty times.
 *
 * Limits: the WebView's own identity, no faked visibility, no clicks.
 */
internal object QuietPass {
    private const val TAG = WebViewBridge.TAG

    /** Pages at once. Each is a full page load on the app's one renderer. */
    private val slots = Semaphore(3, true)
    private val locks = ConcurrentHashMap<String, ReentrantLock>()

    /** host → when its check last stayed up for the whole wait. */
    private val stayedUp = ConcurrentHashMap<String, Long>()

    /** One call in all, waiting for others included. Fits an update check's 60 s (aio_core LIST_TIMEOUT_MS). */
    private const val TOTAL_MS = 45_000L

    /** One page. Measured: 8 to 14 s with the screen on, 15 to 16 s with it off, and one that took over 20. */
    private const val CLEAR_MS = 32_000L

    /** With less than this left, a page is not worth starting. */
    private const val MIN_CLEAR_MS = 10_000L

    /** Short: a check that clears most times can stay up once (1 of 6 on manhuaus.com, 2026-12-16). */
    private const val RETRY_AFTER_MS = 2 * 60_000L

    /**
     * JSON `{outcome, cookies, userAgent}`. outcome: "passed", "check" (it
     * stays up; a person is needed) or "blocked" (a refusal, nothing to pass).
     *
     * [rejected]: the cf_clearance the caller was just refused with, "" for none.
     * Throws when the site could not be loaded, or no page was free in time.
     */
    fun get(app: Context, url: String, rejected: String): String {
        val host = hostOf(url)
        val deadline = now() + TOTAL_MS
        val lock = locks.getOrPut(host) { ReentrantLock() }
        if (!lock.tryLock(TOTAL_MS, TimeUnit.MILLISECONDS)) throw busy(host)
        try {
            // Asked under the lock: whoever held it may just have got the pass.
            val saved = cookies(url)
            val pass = clearanceIn(saved)
            if (pass.isNotEmpty() && pass != rejected) {
                return answer("passed", saved, WebSettings.getDefaultUserAgent(app))
            }
            stayedUp[host]?.let { if (now() - it < RETRY_AFTER_MS) return answer("check") }
            val spare = deadline - MIN_CLEAR_MS - now()
            if (!slots.tryAcquire(spare.coerceAtLeast(0), TimeUnit.MILLISECONDS)) throw busy(host)
            try {
                return load(app, url, host, (deadline - now()).coerceIn(MIN_CLEAR_MS, CLEAR_MS))
            } finally {
                slots.release()
            }
        } finally {
            lock.unlock()
        }
    }

    /** A person got through ([ChallengeSolver]): the next refusal may try quietly again. */
    fun forget(host: String) {
        stayedUp.remove(host)
    }

    private fun load(app: Context, url: String, host: String, clearMs: Long): String {
        // A session of its own: a job's pages keep their state (WebViewBridge.kt).
        val session = BrowserSession(app, "quiet")
        val startedAt = now()
        try {
            val page = session.forProfile(host)
            val before = clearanceIn(cookies(url)) // "", or the one just refused
            val state = page.loadAndWatch(url, clearMs) {
                clearanceIn(cookies(url)).let { it.isNotEmpty() && it != before }
            }
            Log.i(TAG, "quiet: $host is $state after ${now() - startedAt} ms")
            return when (state) {
                PageState.Passed, PageState.Down -> {
                    stayedUp.remove(host)
                    // On disk now: a process death before Chromium's own write would lose it.
                    runCatching { CookieManager.getInstance().flush() }
                    answer("passed", cookies(url), page.userAgent())
                }
                PageState.Blocked -> answer("blocked")
                PageState.Check -> {
                    stayedUp[host] = now()
                    answer("check")
                }
                PageState.Loading -> throw RuntimeException("$host showed nothing within ${clearMs / 1000}s")
            }
        } finally {
            session.close()
        }
    }

    private fun cookies(url: String) = runCatching { CookieManager.getInstance().getCookie(url) ?: "" }.getOrDefault("")

    private fun answer(outcome: String, cookies: String = "", userAgent: String = "") =
        JSONObject().put("outcome", outcome).put("cookies", cookies).put("userAgent", userAgent).toString()

    private fun busy(host: String) = RuntimeException("other sites' checks are still being cleared; $host had to wait too long")

    private fun now() = System.currentTimeMillis()
}
