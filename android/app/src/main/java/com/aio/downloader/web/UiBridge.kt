package com.aio.downloader.web

import android.net.Uri
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.webkit.WebView
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import com.chaquo.python.PyObject
import org.json.JSONArray
import org.json.JSONObject
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

/**
 * One UI WebView's side of the transport (plan §16.1; the view is [UiPage]'s,
 * and whatever needs the Activity goes through [UiPage.host], which changes
 * when the Activity is recreated under a living page): the page's
 * `window.aioBridge` (android-transport.js, generated from aio_core/contract.py)
 * posts JSON here, and every answer and event goes back through the reply proxy
 * of the page that is current.
 *
 * PAGE GENERATIONS. Each `hello` (one per page load) mints a new generation and
 * makes this bridge the current one. A reload restarts the page's call ids at
 * 1, so an answer is only delivered when the generation it was produced for is
 * still the current page ([deliver]); the core keeps the same number
 * (transport_inproc.py Outbox) and drops what an older page asked.
 *
 * ROUTING of {t:"invoke", id, channel, args}, after the allow-list check:
 *   aio:ready  answered here from [CoreHost]'s boot result;
 *   aio:core   handed to Python as it arrived (page_invoke), which checks the
 *              method against the renderer's core methods;
 *   others     Android's host channels, [HostChannels] below (the generated
 *              interface: a channel without a handler does not compile).
 * Everything runs on [CoreHost]'s dispatcher, in arrival order; the WebView
 * calls [onPostMessage] on the UI thread, which only parses and posts.
 *
 * HOST CHANNELS: settings, theme and cancel here; files,
 * pickers and links in [HostFiles]; permissions in [HostPermissions]; app
 * update in [HostUpdates]. A handler that needs an Activity or waits on the
 * user hops to the main thread and keeps its [Reply]; the dispatcher never
 * waits for the user.
 */
class UiBridge(private val webView: WebView) : WebViewCompat.WebMessageListener, HostChannels {

    @Volatile
    private var gen = 0
    private var proxy: JavaScriptReplyProxy? = null // UI thread only

    /** Adds the bridge object and the document-start transport script; before the first loadUrl. */
    fun install(transportJs: String) {
        val origins = setOf("https://${Contract.ASSET_HOST}")
        WebViewCompat.addWebMessageListener(webView, Contract.BRIDGE_OBJECT, origins, this)
        WebViewCompat.addDocumentStartJavaScript(webView, transportJs, origins)
    }

    /** The WebView is going away (destroyed, or its renderer died). UI thread. */
    fun close() {
        val g = gen
        proxy = null
        if (current === this) current = null
        if (g != 0) CoreHost.post { CoreHost.core()?.callAttr("page_closed", g) }
    }

    override fun onPostMessage(
        view: WebView, message: WebMessageCompat, sourceOrigin: Uri, isMainFrame: Boolean,
        replyProxy: JavaScriptReplyProxy,
    ) {
        if (!isMainFrame) return
        val raw = message.data ?: return
        val msg = try {
            JSONObject(raw)
        } catch (e: Exception) {
            return
        }
        when (msg.optString("t")) {
            "hello" -> {
                val g = GENERATIONS.incrementAndGet()
                gen = g
                proxy = replyProxy
                current = this
                CoreHost.post {
                    val core = CoreHost.core() ?: return@post
                    core.callAttr("page_opened", g)
                    // Read here, not at hello time: an onStop posted meanwhile already ran.
                    core.callAttr("set_visible", UiPage.host?.isStartedNow == true)
                }
            }
            "invoke" -> invoke(gen, msg, raw)
        }
    }

    private fun invoke(g: Int, msg: JSONObject, raw: String) {
        val reply = PageReply(g, msg.opt("id"))
        val channel = msg.optString("channel")
        val askedAt = SystemClock.elapsedRealtime()
        if (channel !in Contract.INVOKE_CHANNELS) {
            reply.fail("channel not in the contract: $channel")
            return
        }
        // The banner's Retry is needed most when the boot hangs, and the boot
        // holds the dispatcher: queued behind it, Retry would never run.
        if (channel == "core:restart") {
            restartCore(JSONArray(), reply)
            return
        }
        CoreHost.post {
            try {
                when (channel) {
                    "aio:ready" -> {
                        reply.ok(CoreHost.readyReply())
                        // How long the page's held calls waited for the core (plan §16.2's boot banner shows after 1 s).
                        Log.i(TAG, "aio:ready answered after ${SystemClock.elapsedRealtime() - askedAt} ms: ${CoreHost.readyReply()}")
                    }
                    "aio:core" -> withCore(reply) { it.callAttr("page_invoke", g, raw) }
                    else -> {
                        val args = msg.optJSONArray("args") ?: JSONArray()
                        if (!dispatchHostChannel(this, channel, args, reply)) reply.fail("no host channel $channel")
                    }
                }
            } catch (e: Throwable) {
                Log.w(TAG, "$channel failed", e)
                reply.fail(lastLine(e))
            }
        }
    }

    private inline fun withCore(reply: Reply, block: (PyObject) -> Unit) {
        val core = CoreHost.core()
        if (core == null) reply.fail("app core unavailable: ${CoreHost.bootError ?: "not started"}") else block(core)
    }

    /** Completes one page call exactly once, to the page generation that made it. */
    private class PageReply(private val g: Int, private val id: Any?) : Reply {
        private val done = AtomicBoolean(false)

        override fun ok(value: Any?) {
            if (!done.compareAndSet(false, true)) return
            send(JSONObject().put("ok", true).put("value", value ?: JSONObject.NULL))
        }

        override fun fail(message: String) {
            if (!done.compareAndSet(false, true)) return
            send(JSONObject().put("ok", false).put("error", message))
        }

        private fun send(body: JSONObject) {
            deliver(g, body.put("t", "reply").put("id", id ?: JSONObject.NULL).toString())
        }
    }

    // ── HostChannels (dispatcher thread) ──

    override fun getSettings(args: JSONArray, reply: Reply) = withCore(reply) { core ->
        // The core resolves its own defaults (core.settings.get); the host adds
        // the keys only it knows, as main.js get-settings does on desktop.
        val settings = JSONObject(core.callAttr("call", "core.settings.get", "{}").toString())
        settings.put("isPackaged", true)
        // What an empty libraryDir means (AndroidLibrarySettings.jsx shows it).
        CoreHost.library?.let { settings.put("libraryDirDefault", it.defaultRoot) }
        reply.ok(settings)
    }

    override fun saveSettings(args: JSONArray, reply: Reply) = withCore(reply) { core ->
        // Read-only keys the draft carries back (isPackaged, libraryDirDefault,
        // platformDefaults) are dropped by the core's save (settings_schema.py
        // HOST_READ_ONLY_KEYS), as on desktop.
        val patch = args.optJSONObject(0) ?: JSONObject()
        try {
            core.callAttr("call", "core.settings.save", JSONObject().put("patch", patch).toString())
        } catch (e: Throwable) {
            // The contract: a failed write resolves {ok:false, error}, it does not reject.
            reply.ok(JSONObject().put("ok", false).put("error", lastLine(e)))
            return@withCore
        }
        try {
            CoreHost.refreshLibrary() // libraryDir may have changed: /localfile/ follows it
            CoreHost.applyHostSettings() // the app-update switch and delay
        } catch (e: Throwable) {
            Log.e(TAG, "host state not refreshed after a save", e) // the save itself succeeded
        }
        // A new library folder can change whether file access is needed.
        main.post { HostPermissions.push(CoreHost.appContext) }
        reply.ok(JSONObject().put("ok", true))
    }

    override fun getTheme(args: JSONArray, reply: Reply) = reply.ok(UiPage.themeName())

    // The boot banner's Retry (contract restartCore). Any thread; never on the
    // dispatcher's queue (see invoke). A core that is up is left alone; one that
    // failed or is still booting can only come back in a new process
    // (RestartActivity's header). Nothing runs without a core, so nothing is
    // lost but the page, which dies with the process.
    override fun restartCore(args: JSONArray, reply: Reply) {
        if (CoreHost.ready) {
            reply.ok(JSONObject().put("ok", true).put("restarted", false))
            return
        }
        main.post {
            val activity = UiPage.host
            if (activity == null || !activity.isStartedNow) {
                reply.ok(JSONObject().put("ok", false).put("restarted", false).put("error", "the app is not in front"))
                return@post
            }
            Log.w(TAG, "restarting the app process: core ${CoreHost.bootError ?: "still starting"}")
            reply.ok(JSONObject().put("ok", true).put("restarted", true))
            RestartActivity.restart(activity)
        }
    }

    // The Stop button: straight to the engine executor, which tells the core
    // before the run's exit can be reported (transport_inproc `cancel_run`).
    // Already on the dispatcher, so called directly. {ok, known} as runs-host.js.
    override fun cancelDownload(args: JSONArray, reply: Reply) = withCore(reply) { core ->
        val id = args.opt(0)
        if (id !is String) {
            reply.ok(JSONObject().put("ok", true).put("known", false))
        } else {
            reply.ok(JSONObject(core.callAttr("cancel_run", id).toString()))
        }
    }

    // ── files, pickers, links (HostFiles; main thread: they start Activities) ──

    override fun pickFile(args: JSONArray, reply: Reply) {
        val filters = args.optJSONArray(0)
        main.post { HostFiles.pickFile(filters, reply) }
    }

    override fun pickLibraryFolder(args: JSONArray, reply: Reply) {
        main.post { HostFiles.pickLibraryFolder(reply) }
    }

    override fun openFile(args: JSONArray, reply: Reply) {
        val path = args.opt(0) as? String ?: return reply.fail("openFile needs a path")
        main.post { HostFiles.openFile(path, reply) }
    }

    override fun openExternal(args: JSONArray, reply: Reply) {
        val url = args.opt(0)?.toString().orEmpty()
        main.post { reply.ok(HostFiles.openExternal(url)) }
    }

    // ── permissions (HostPermissions) ──

    override fun getPermissions(args: JSONArray, reply: Reply) =
        reply.ok(HostPermissions.state(CoreHost.appContext))

    override fun requestPermission(args: JSONArray, reply: Reply) {
        val name = args.opt(0)?.toString().orEmpty()
        main.post { HostPermissions.request(name, reply) }
    }

    // ── app update (HostUpdates: core/AppUpdater.kt in updater.js's shape) ──

    override fun getAppUpdateStatus(args: JSONArray, reply: Reply) = reply.ok(HostUpdates.status())

    override fun checkAppUpdateNow(args: JSONArray, reply: Reply) =
        reply.ok(HostUpdates.checkNow(CoreHost.appContext))

    override fun applyAppUpdateNow(args: JSONArray, reply: Reply) {
        main.post { reply.ok(HostUpdates.applyNow(UiPage.host ?: CoreHost.appContext)) }
    }

    companion object {
        private const val TAG = "AioWeb"
        private val GENERATIONS = AtomicInteger(0)
        private val main = Handler(Looper.getMainLooper())

        /** The bridge whose page said hello last; UI thread writes, any thread reads. */
        @Volatile
        private var current: UiBridge? = null

        /**
         * One wire line for page generation [g], from any thread. Posted on the UI
         * thread; dropped when another page has taken over meanwhile.
         */
        fun deliver(g: Int, line: String) {
            main.post {
                val bridge = current ?: return@post
                if (bridge.gen != g) return@post
                try {
                    bridge.proxy?.postMessage(line)
                } catch (e: Throwable) {
                    Log.w(TAG, "postMessage failed", e)
                }
            }
        }

        /** An exception's last non-blank line: for a PyException that is "ErrorType: message". */
        fun lastLine(e: Throwable): String =
            e.message?.lineSequence()?.lastOrNull { it.isNotBlank() }?.trim() ?: e.javaClass.simpleName
    }
}
