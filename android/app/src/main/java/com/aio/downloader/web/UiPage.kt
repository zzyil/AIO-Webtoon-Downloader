package com.aio.downloader.web

import android.annotation.SuppressLint
import android.content.Context
import android.content.MutableContextWrapper
import android.content.res.Configuration
import android.graphics.Color
import android.util.Log
import android.view.ViewGroup
import android.webkit.ConsoleMessage
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import androidx.webkit.WebViewAssetLoader
import com.aio.downloader.BuildConfig
import org.json.JSONArray

/**
 * The UI WebView and its page, which OUTLIVE the Activity that shows them
 * (plan `sync-temp/plans/android-shared-ui.md` §16.1, §16.9).
 *
 * WHY NOT ONE WEBVIEW PER ACTIVITY: an Activity is recreated for configuration
 * changes the manifest cannot claim. Measured on the test tablet (2026-12-10):
 * every dark-mode flip carries a vendor configuration bit (0x100000) besides
 * uiMode, so the Activity is relaunched whatever `configChanges` says. A
 * WebView owned by the Activity would reload the page each time: the tab, the
 * half-typed form and the scroll position gone because the sun set. So the
 * view is created once, detached from a dying Activity and re-attached to the
 * next one; the page never notices.
 *
 * The view's context is a [MutableContextWrapper]: it points at the Activity
 * that currently shows it (a `<select>` popup or a text-selection toolbar needs
 * a window) and at the application context in between, so a destroyed Activity
 * is not kept alive.
 *
 * WHEN THE PAGE DOES END: the Activity finished for real (the user left; the
 * renderer process is not kept for an app nobody is looking at), or the
 * renderer died. Every WebView of an app shares ONE renderer process (S0 R9),
 * so a crash or a low-memory kill can come at any time; the handler must
 * return true (false kills the app), the dead view is dropped, and a new page
 * is built when an Activity is in front. The new page reads its snapshots from
 * the core, which never noticed.
 *
 * Main thread only. Used by [WebUiActivity]; [UiBridge] reads [host].
 */
@SuppressLint("StaticFieldLeak") // the wrapper holds an Activity only while that Activity shows the view
object UiPage {
    private const val TAG = "AioWeb"

    /** The page's console; `adb logcat -s AioWebConsole:E` is the "0 JS errors" check. */
    private const val CONSOLE_TAG = "AioWebConsole"
    private const val UI_URL = "https://${Contract.ASSET_HOST}${Contract.UI_PATH}index.html"

    private var wrapper: MutableContextWrapper? = null
    private var webView: WebView? = null
    private var bridge: UiBridge? = null
    private var assetLoader: WebViewAssetLoader? = null
    private var container: FrameLayout? = null
    @Volatile
    private var sentNight: Boolean? = null // written on main; themeName() reads it on the dispatcher

    /** The Activity showing the page, or null between two Activities. Written on main; read anywhere. */
    @Volatile
    var host: WebUiActivity? = null
        private set

    /** Show the page in [into], building it if there is none (first start, or its renderer died). */
    fun attach(activity: WebUiActivity, into: FrameLayout) {
        host = activity
        container = into
        val view = webView ?: create(activity)
        wrapper?.baseContext = activity
        (view.parent as? ViewGroup)?.removeView(view)
        into.addView(view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        themeMayHaveChanged(activity.resources.configuration)
    }

    /** [activity] is being destroyed. [keepPage]: another Activity follows (a configuration change). */
    fun detach(activity: WebUiActivity, keepPage: Boolean) {
        if (host !== activity) return // a newer Activity already took the page
        host = null
        container = null
        val view = webView ?: return
        (view.parent as? ViewGroup)?.removeView(view)
        wrapper?.baseContext = activity.applicationContext
        if (!keepPage) destroy()
    }

    /** Tells the page when dark mode flipped since it was last told (or first read it). */
    fun themeMayHaveChanged(config: Configuration) {
        val night = isNight(config)
        val before = sentNight
        sentNight = night
        if (before == null || before == night) return
        val args = JSONArray().put(themeName(night)).toString()
        CoreHost.post { CoreHost.core()?.callAttr("page_event", "theme-changed", args) }
    }

    /** "dark" | "light", the values main.js's get-theme gives. Any thread. */
    fun themeName(): String {
        val night = sentNight ?: isNight((host ?: return "light").resources.configuration)
        return themeName(night)
    }

    private fun themeName(night: Boolean) = if (night) "dark" else "light"

    private fun isNight(config: Configuration): Boolean =
        (config.uiMode and Configuration.UI_MODE_NIGHT_MASK) == Configuration.UI_MODE_NIGHT_YES

    @SuppressLint("SetJavaScriptEnabled")
    private fun create(activity: WebUiActivity): WebView {
        val app = activity.applicationContext
        val loader = assetLoader ?: LocalFiles.assetLoader(app).also { assetLoader = it }
        if (BuildConfig.DEBUG) WebView.setWebContentsDebuggingEnabled(true) // adb + CDP drive the page (plan §16.12)
        val ctx = MutableContextWrapper(activity)
        val view = WebView(ctx)
        view.setBackgroundColor(Color.TRANSPARENT) // the window background shows until the page paints
        view.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            // Everything local comes through the asset loader's two contained handlers.
            allowFileAccess = false
            allowContentAccess = false
            // window.open and target=_blank then navigate this view, which the
            // client's shouldOverrideUrlLoading sends to the browser.
            setSupportMultipleWindows(false)
        }
        view.webViewClient = Client(loader, view.settings.userAgentString)
        view.webChromeClient = object : WebChromeClient() {
            override fun onConsoleMessage(m: ConsoleMessage): Boolean {
                val line = "${m.message()} (${m.sourceId()?.substringAfterLast('/')}:${m.lineNumber()})"
                when (m.messageLevel()) {
                    ConsoleMessage.MessageLevel.ERROR -> Log.e(CONSOLE_TAG, line)
                    ConsoleMessage.MessageLevel.WARNING -> Log.w(CONSOLE_TAG, line)
                    else -> if (BuildConfig.DEBUG) Log.d(CONSOLE_TAG, line)
                }
                return true
            }
        }
        val b = UiBridge(view)
        b.install(app.assets.open(Contract.TRANSPORT_ASSET).bufferedReader().use { it.readText() })
        wrapper = ctx
        webView = view
        bridge = b
        sentNight = isNight(activity.resources.configuration)
        view.loadUrl(UI_URL)
        return view
    }

    private fun destroy() {
        bridge?.close()
        bridge = null
        webView?.let {
            (it.parent as? ViewGroup)?.removeView(it)
            it.destroy()
        }
        webView = null
        wrapper = null
        sentNight = null
    }

    private class Client(private val loader: WebViewAssetLoader, private val userAgent: String?) : WebViewClient() {
        // The app's own host → the asset loader; covers that need their site's
        // Referer → CoverFetch; everything else → the network as sent.
        override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
            val url = request.url
            if (url.host == Contract.ASSET_HOST) return loader.shouldInterceptRequest(url)
            val referer = CoverFetch.refererFor(url) ?: return null
            return CoverFetch.fetch(request, referer, userAgent)
        }

        // The page is a single document; any other navigation (a link, a
        // window.open) leaves for the browser, only for http(s) (HostFiles.openExternal).
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val url = request.url
            if (url.host == Contract.ASSET_HOST) return false
            val result = HostFiles.openExternal(url.toString(), host)
            if (!result.optBoolean("ok")) Log.w(TAG, "link not opened: $url (${result.optString("error")})")
            return true
        }

        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
            Log.w(TAG, "renderer gone (crashed=${detail.didCrash()}); rebuilding the page")
            if (view === webView) {
                destroy()
                // Only for an Activity that is in front: rebuilding for a hidden one
                // would just repeat a low-memory kill. Its onStart calls attach again.
                val activity = host
                val into = container
                if (activity != null && into != null && activity.isStartedNow) attach(activity, into)
            } else {
                (view.parent as? ViewGroup)?.removeView(view)
                view.destroy()
            }
            return true
        }
    }

    /**
     * The system Back, asked of the page: `window.__aioBack()` closes the
     * newest dialog or sub-page, else steps back a tab
     * (UI-source/src/lib/backStack.js goBack). [done] gets true when the page
     * used it; false when there is nothing to go back to, no page, or the page
     * did not answer (still loading, a script error), so Back can never be
     * swallowed by a page that cannot act on it. Main thread.
     */
    fun back(done: (Boolean) -> Unit) {
        val view = webView ?: return done(false)
        view.evaluateJavascript("(function(){try{return !!(window.__aioBack&&window.__aioBack())}catch(e){return false}})()") {
            done(it == "true")
        }
    }

    /** Whether a page exists (an Activity coming back to front rebuilds a dead one). */
    fun hasPage(): Boolean = webView != null
}
