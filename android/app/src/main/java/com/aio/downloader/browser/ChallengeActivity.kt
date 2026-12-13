package com.aio.downloader.browser

import android.annotation.SuppressLint
import android.content.res.ColorStateList
import android.content.res.Configuration
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.graphics.drawable.RippleDrawable
import android.os.Bundle
import android.text.TextUtils
import android.util.Log
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.webkit.CookieManager
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.core.graphics.ColorUtils
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.lifecycle.lifecycleScope
import com.aio.downloader.R
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.filterNotNull
import kotlinx.coroutines.flow.takeWhile
import kotlinx.coroutines.launch
import kotlinx.coroutines.suspendCancellableCoroutine
import org.json.JSONObject
import kotlin.coroutines.resume

/**
 * The bot-check window: the site's check in a real browser, shown to the person
 * holding the device, who taps it. Plain Views, no layout files.
 *
 * It shows whatever [ChallengeSolver.pending] holds and closes when that is
 * null again, however the check ended: solved, declined, timed out, or its
 * job stopped. [ChallengeSolver] opens it and waits for the answer.
 *
 * ITS OWN WEBVIEW, not the one that hit the check ([ProfileBridge]'s): that one
 * belongs to a running job and must not depend on a window the user can close.
 * Nothing needs handing back either. CookieManager is process-global, so a
 * clearance earned here counts in every WebView of the app, and all of them
 * report the same user agent, which a clearance is bound to.
 */
class ChallengeActivity : ComponentActivity() {

    /** The request on screen: a closed window fails that one, never a later one. */
    private var shown: ChallengeSolver.Request? = null

    /** The live page, or null. Only [closePage] destroys it, and clears this, so it happens once. */
    private var page: WebView? = null
    private var watching: Job? = null
    private var phase = Phase.Loading

    /** The last load failed; [watch] starts the next one and clears this. */
    private var loadFailed = false

    private lateinit var root: LinearLayout
    private lateinit var heading: TextView
    private lateinit var host: TextView
    private lateinit var callout: LinearLayout
    private lateinit var calloutTitle: TextView
    private lateinit var calloutBody: TextView
    private lateinit var pageHolder: FrameLayout
    private lateinit var cancel: Button
    private lateinit var through: Button
    private lateinit var lines: List<View>

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        buildViews()
        setContentView(root)
        applyColors()
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() = decline()
        })

        // Runs while the window is covered too (no repeatOnLifecycle): a check
        // that ended must not leave a dead window behind. It stops at the first
        // null, so a window that is closing never takes on the next request,
        // which its onDestroy would then fail.
        lifecycleScope.launch {
            ChallengeSolver.pending.takeWhile { it != null }.filterNotNull().collect { show(it) }
            finish()
        }
    }

    override fun onDestroy() {
        super.onDestroy()
        closePage()
        // Swiped away or killed: answer now, or the waiting job sits out its
        // whole timeout. A rebuild for a configuration change is not a close:
        // the new instance shows the same pending check.
        if (!isChangingConfigurations) shown?.let { ChallengeSolver.fail(it.id, "verification window closed") }
    }

    /** Dark mode flips without a recreation (the manifest's configChanges), which would reload the page mid-check. */
    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        enableEdgeToEdge() // the system bar icons' shade
        applyColors()
    }

    private fun decline() {
        shown?.let { ChallengeSolver.fail(it.id, "verification cancelled") }
    }

    // ── the page ──────────────────────────────────────────────────────────

    /** Show [request] on a fresh page, in place of whatever was there. */
    private fun show(request: ChallengeSolver.Request) {
        closePage()
        shown = request
        host.text = hostOf(request.url)
        loadFailed = false
        enter(Phase.Loading)
        val view = newPage(request)
        page = view
        pageHolder.addView(view, FrameLayout.LayoutParams(MATCH, MATCH))
        view.loadUrl(request.url)
        watching = lifecycleScope.launch { watch(view, request) }
    }

    private fun closePage() {
        watching?.cancel()
        watching = null
        val view = page ?: return
        page = null
        pageHolder.removeView(view)
        view.destroy()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun newPage(request: ChallengeSolver.Request) = WebView(this).apply {
        settings.javaScriptEnabled = true
        settings.domStorageEnabled = true
        // No user-agent override, as in the offscreen bridge: a clearance is
        // bound to the string that earned it.
        CookieManager.getInstance().setAcceptCookie(true)
        CookieManager.getInstance().setAcceptThirdPartyCookies(this, true)
        // Without a client, links open in an external browser, whose cookies
        // this app cannot read.
        webViewClient = object : WebViewClient() {
            // Only network failures come here: a check is served with HTTP 403
            // or 503, which is onReceivedHttpError, and is a page to show.
            override fun onReceivedError(view: WebView, failed: WebResourceRequest, error: WebResourceError) {
                if (view === page && failed.isForMainFrame) {
                    Log.i(WebViewBridge.TAG, "challenge: page did not load (${error.description})")
                    loadFailed = true
                }
            }

            // The site's own server failed, behind a check or without one. Cloudflare's
            // page for that names a "Ray ID", which looksLikeChallenge takes for a
            // check, so the wait would run to its end.
            override fun onReceivedHttpError(view: WebView, failed: WebResourceRequest, response: WebResourceResponse) {
                if (view === page && failed.isForMainFrame && isServerDown(response.statusCode)) {
                    ChallengeSolver.fail(request.id, "the site's own server is not answering (HTTP ${response.statusCode})")
                }
            }

            // The renderer is shared by the app's WebViews (WebViewBridge.kt's
            // header). true keeps the process; failing ends the wait at once.
            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                Log.w(WebViewBridge.TAG, "challenge: renderer gone (crashed=${detail.didCrash()})")
                if (view === page) closePage() // any other view was destroyed already
                ChallengeSolver.fail(request.id, "the verification page stopped (its renderer was killed)")
                return true
            }
        }
    }

    /**
     * Watch the page until the check clears.
     *
     * Success needs a check to have been SEEN, or [GRACE_MS] to have passed: at
     * first a loading page looks exactly like one with no check on it, and
     * settling there would hand back a session without a clearance. A page that
     * did not load is neither: it is loaded again until it does.
     */
    private suspend fun watch(view: WebView, request: ChallengeSolver.Request) {
        var startedAt = System.currentTimeMillis()
        var sawChallenge = false
        while (true) { // until cancelled (closePage), at any of the suspensions below
            delay(POLL_MS)
            if (loadFailed) {
                enter(Phase.Failed)
                delay(RETRY_MS)
                loadFailed = false
                view.loadUrl(request.url) // not reload(): the error page may be what it reloads
                continue
            }
            val probe = view.probeChallenge() ?: continue
            val pageTitle = probe.optString("title")
            val text = probe.optString("text")
            val current = probe.optString("url")
            if (current.isEmpty() || current == "about:blank") continue
            if (current.startsWith(ERROR_PAGE)) {
                // Still up while a retry loads, and it would read as a page without a check.
                startedAt = System.currentTimeMillis()
                continue
            }
            if (phase == Phase.Failed) enter(Phase.Loading)

            if (looksLikeBlock(text)) {
                ChallengeSolver.fail(request.id, "the site has blocked this connection; wait, or use another source")
                return
            }
            if (looksLikeChallenge(pageTitle, text, probe.optBoolean("marker"))) {
                sawChallenge = true
                enter(Phase.Waiting)
                continue
            }
            val hasContent = pageTitle.isNotBlank() || text.isNotBlank()
            if (hasContent && (sawChallenge || System.currentTimeMillis() - startedAt > GRACE_MS)) {
                enter(Phase.Passed)
                // A window that vanishes on the tap reads as a crash.
                delay(PASS_DWELL_MS)
                ChallengeSolver.complete(request.id, view.settings.userAgentString.orEmpty())
                return
            }
        }
    }

    /** One [CHALLENGE_PROBE_JS] round trip. Null when the page could not answer. */
    private suspend fun WebView.probeChallenge(): JSONObject? = suspendCancellableCoroutine { cont ->
        // The callback gets the JSON encoding of the value. The probe is
        // synchronous, so it needs no promise wrapper (see buildEvalScript).
        evaluateJavascript("($CHALLENGE_PROBE_JS)()") { json ->
            cont.resume(runCatching { JSONObject(json) }.getOrNull())
        }
    }

    // ── the window around it ──────────────────────────────────────────────

    private enum class Phase(val title: String, val body: String, val tone: Int) {
        Loading(
            "Opening the site",
            "Waiting to see whether this site wants a check. If it does, it will appear below.",
            R.color.aio_info,
        ),
        Waiting(
            "Complete the check below",
            "This site is asking for proof you're human. Tap it, and the download picks up on its own — " +
                "nothing else to do here.",
            R.color.aio_warning,
        ),
        Failed(
            "The site didn't load",
            "Trying again every few seconds. If it keeps failing, check the connection, or cancel.",
            R.color.aio_warning,
        ),
        Passed("You're through", "Clearance saved. Returning to the download.", R.color.aio_success),
    }

    private fun enter(next: Phase) {
        if (next == phase && calloutTitle.text.isNotEmpty()) return // the probe repeats; the screen reader must not
        phase = next
        calloutTitle.text = next.title
        calloutBody.text = next.body
        applyTone()
    }

    private fun buildViews() {
        heading = text(18f, bold = true).apply { text = "Site verification" }
        ViewCompat.setAccessibilityHeading(heading, true)
        host = text(13f).apply {
            typeface = Typeface.MONOSPACE
            isSingleLine = true
            ellipsize = TextUtils.TruncateAt.MIDDLE
            setPadding(dp(8), dp(3), dp(8), dp(3))
        }
        calloutTitle = text(15f, bold = true)
        calloutBody = text(14f)
        callout = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(14), dp(12), dp(14), dp(12))
            accessibilityLiveRegion = View.ACCESSIBILITY_LIVE_REGION_POLITE
            addView(calloutTitle)
            addView(calloutBody, LinearLayout.LayoutParams(MATCH, WRAP).apply { topMargin = dp(2) })
        }
        pageHolder = FrameLayout(this)
        cancel = button("Cancel") { decline() }
        // Detection is a heuristic over page text; the person looking at the
        // page is the better judge.
        through = button("I'm through") {
            val view = page ?: return@button
            shown?.let { ChallengeSolver.complete(it.id, view.settings.userAgentString.orEmpty()) }
        }
        lines = List(2) { View(this) }

        root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            addView(row().apply {
                setPadding(dp(16), dp(12), dp(16), dp(12))
                addView(heading)
                addView(host, LinearLayout.LayoutParams(WRAP, WRAP).apply { marginStart = dp(10) })
            }, MATCH, WRAP)
            addView(lines[0], MATCH, dp(1))
            addView(callout, LinearLayout.LayoutParams(MATCH, WRAP).apply { setMargins(dp(16), dp(16), dp(16), dp(16)) })
            addView(pageHolder, LinearLayout.LayoutParams(MATCH, 0, 1f))
            addView(lines[1], MATCH, dp(1))
            addView(row().apply {
                setPadding(dp(16), dp(12), dp(16), dp(12))
                addView(cancel)
                addView(View(context), LinearLayout.LayoutParams(0, 0, 1f))
                addView(through)
            }, MATCH, WRAP)
        }
        // Edge-to-edge is enforced from Android 15: keep clear of the system
        // bars, the cutout and the keyboard (as web/WebUiActivity.kt does).
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or
                    WindowInsetsCompat.Type.ime(),
            )
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
    }

    /** Every colour on screen, from res/values(-night)/colors.xml. */
    private fun applyColors() {
        val foreground = getColor(R.color.aio_foreground)
        val border = getColor(R.color.aio_border)
        root.setBackgroundColor(getColor(R.color.aio_window_background))
        lines.forEach { it.setBackgroundColor(border) }
        heading.setTextColor(foreground)
        host.setTextColor(getColor(R.color.aio_muted_foreground))
        host.background = rounded(fill = 0, stroke = border, radius = 6)
        calloutTitle.setTextColor(foreground)
        calloutBody.setTextColor(getColor(R.color.aio_muted_foreground))
        cancel.setTextColor(foreground)
        cancel.background = pressable(fill = 0, stroke = border, ripple = foreground)
        through.setTextColor(getColor(R.color.aio_primary_foreground))
        through.background = pressable(getColor(R.color.aio_primary), 0, getColor(R.color.aio_primary_foreground))
        applyTone()
    }

    private fun applyTone() {
        val tone = getColor(phase.tone)
        callout.background = rounded(
            fill = ColorUtils.setAlphaComponent(tone, 0x14),
            stroke = ColorUtils.setAlphaComponent(tone, 0x59),
            radius = 8,
        )
    }

    private fun text(sizeSp: Float, bold: Boolean = false) = TextView(this).apply {
        textSize = sizeSp
        if (bold) typeface = Typeface.create("sans-serif-medium", Typeface.NORMAL)
    }

    private fun row() = LinearLayout(this).apply { gravity = Gravity.CENTER_VERTICAL }

    private fun button(label: String, onClick: () -> Unit) = Button(this).apply {
        text = label
        textSize = 14f
        isAllCaps = false
        stateListAnimator = null // the platform button's raised shadow
        minHeight = dp(48)
        minimumHeight = dp(48)
        setPadding(dp(20), 0, dp(20), 0)
        setOnClickListener { onClick() }
    }

    private fun rounded(fill: Int, stroke: Int, radius: Int) = GradientDrawable().apply {
        setColor(fill)
        cornerRadius = dp(radius).toFloat()
        if (stroke != 0) setStroke(dp(1), stroke)
    }

    private fun pressable(fill: Int, stroke: Int, ripple: Int) = RippleDrawable(
        ColorStateList.valueOf(ColorUtils.setAlphaComponent(ripple, 0x33)),
        rounded(fill, stroke, radius = 8),
        rounded(fill = 0xFFFFFFFF.toInt(), stroke = 0, radius = 8), // the ripple's mask
    )

    private fun dp(value: Int): Int = Math.round(value * resources.displayMetrics.density)

    private companion object {
        const val MATCH = ViewGroup.LayoutParams.MATCH_PARENT
        const val WRAP = ViewGroup.LayoutParams.WRAP_CONTENT

        const val POLL_MS = 700L
        const val PASS_DWELL_MS = 550L
        const val RETRY_MS = 4_000L

        /** document.URL of the WebView's own "Webpage not available" page. */
        const val ERROR_PAGE = "chrome-error:"

        /**
         * How long a page that shows no check is watched before it counts as
         * passed: Cloudflare may serve its check only after a first paint.
         */
        const val GRACE_MS = 10_000L
    }
}
