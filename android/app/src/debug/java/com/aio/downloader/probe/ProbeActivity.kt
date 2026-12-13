package com.aio.downloader.probe

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Log
import android.view.ViewGroup
import android.view.WindowManager
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.TextView
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewAssetLoader
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.aio.downloader.engine.PythonStart
import com.chaquo.python.Kwarg
import com.chaquo.python.PyException
import com.chaquo.python.Python
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * DEBUG-ONLY device harness (plan `sync-temp/plans/android-shared-ui.md`
 * §16.12 and §17.10): it runs a check inside the REAL app process (same
 * Chaquopy interpreter, same WebView provider, same renderer sharing), next to
 * the live core. The engine-process checks are Python scripts run through mode
 * `py`, which reach the Kotlin objects (CoreHost.Port, Engines, WebViewBridge)
 * through Chaquopy; their sources are the local-only `tools/_s*_device.py`.
 * Lives in `src/debug`, so release builds never contain it.
 *
 * Driven by adb (`am start -n com.aio.downloader/.probe.ProbeActivity ...`);
 * every result is a file under `files/probe/out/` that the PC pulls, plus one
 * `AioProbe` logcat line per milestone (logcat's main buffer is too small to be
 * the record). Modes (`--es mode`):
 *
 *   py       `--es script <abs .py>` `--es args <json>`: makes sure Python is up
 *            (PythonStart, as the app core does), then `runpy.run_path(script)`
 *            on a worker thread with the JSON in env PROBE_ARGS, the output
 *            folder in PROBE_OUT and boot timings in PROBE_BOOT. It configures
 *            nothing: the process is as the core left it. The script writes
 *            its own results. A traceback goes to `<out>/<script>.err`.
 *   web      `--ei loads N` `--es out <name>`: N loads of the renderer build
 *            pushed to `files/probe/ui/`, each in a NEW WebView, served by
 *            WebViewAssetLoader at https://appassets.androidplatform.net/ui/ with
 *            a document-start script + web message listener (R2). `--ez keep
 *            true` keeps the last WebView alive for `crash`.
 *   collate  `--es in <abs json>` `--es out <name>`: {groups:[{options,strings}]}
 *            ranked by the app's own host.collate (web/HostLibrary.kt rankGroup,
 *            android.icu; R6) AND by the WebView's V8 Intl.Collator with
 *            library-host.js's rankGroup algorithm.
 *   crash    `--es kind crash|kill` `--es url <site>`: opens a second "bridge-like"
 *            WebView on `url`, waits for it to load, then sends the kept UI
 *            WebView to chrome://crash (renderer crash) or chrome://kill (what a
 *            low-memory kill looks like) and records which WebViews got
 *            onRenderProcessGone (R9). Every WebView here handles it, so the
 *            probe itself survives.
 */
class ProbeActivity : Activity() {

    private val main = Handler(Looper.getMainLooper())
    private lateinit var status: TextView
    private lateinit var root: FrameLayout
    private var keptUi: WebView? = null
    private val events = JSONArray()

    private val outDir: File by lazy { File(filesDir, "probe/out").apply { mkdirs() } }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        root = FrameLayout(this)
        status = TextView(this).apply { textSize = 18f; setPadding(32, 32, 32, 32) }
        root.addView(status)
        setContentView(root)
        handle(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handle(intent)
    }

    private fun log(msg: String) {
        Log.i(TAG, msg)
        main.post { status.text = msg }
    }

    private fun handle(intent: Intent) {
        when (intent.getStringExtra("mode")) {
            "py" -> runPy(intent)
            "web" -> runWeb(intent.getIntExtra("loads", 10), intent.getStringExtra("out") ?: "web.jsonl",
                intent.getBooleanExtra("keep", false))
            "collate" -> runCollate(intent.getStringExtra("in")!!, intent.getStringExtra("out") ?: "collate.json")
            "crash" -> runCrash(intent.getStringExtra("kind") ?: "crash", intent.getStringExtra("url") ?: "https://mangafire.to/")
            else -> log("probe idle: no mode")
        }
    }

    // ── py ────────────────────────────────────────────────────────────────
    private fun runPy(intent: Intent) {
        val script = intent.getStringExtra("script")!!
        val args = intent.getStringExtra("args") ?: "{}"
        val name = File(script).nameWithoutExtension
        Thread({
            val boot = JSONObject()
            try {
                val t0 = SystemClock.elapsedRealtime()
                val wasStarted = Python.isStarted()
                PythonStart.ensure(applicationContext) // one lock with the app core's own start
                boot.put("pythonWasStarted", wasStarted).put("pythonStartMs", SystemClock.elapsedRealtime() - t0)
                val py = Python.getInstance()
                val environ = py.getModule("os").get("environ")!!
                environ.callAttr("__setitem__", "PROBE_ARGS", args)
                environ.callAttr("__setitem__", "PROBE_BOOT", boot.toString())
                environ.callAttr("__setitem__", "PROBE_OUT", outDir.absolutePath)
                log("py start $name boot=$boot")
                py.getModule("runpy").callAttr("run_path", script, Kwarg("run_name", "__main__"))
                log("PROBE py done $name ok")
            } catch (e: PyException) {
                File(outDir, "$name.err").writeText(e.toString() + "\n" + e.stackTraceToString())
                log("PROBE py done $name ERR ${e.message?.take(200)}")
            } catch (e: Throwable) {
                File(outDir, "$name.err").writeText(e.stackTraceToString())
                log("PROBE py done $name ERR ${e.message?.take(200)}")
            }
        }, "probe-py").start()
    }

    // ── web ───────────────────────────────────────────────────────────────
    private val assetLoader by lazy {
        WebViewAssetLoader.Builder()
            .addPathHandler("/ui/", WebViewAssetLoader.InternalStoragePathHandler(this, File(filesDir, "probe/ui")))
            .build()
    }

    /** Recorded before ANY page script: when it ran, and how much of the document existed. */
    private val docStartJs = """
        (function(){
          window.__probe = {t: performance.now(), scripts: document.scripts.length,
            html: !!document.documentElement, ready: document.readyState, errors: [],
            bridge: typeof probeBridge};
          window.addEventListener('error', function(e){ window.__probe.errors.push(String(e.message)); });
          window.addEventListener('unhandledrejection', function(e){ window.__probe.errors.push('rej:' + String(e.reason)); });
          try { probeBridge.postMessage('hello'); } catch (e) { window.__probe.postErr = String(e); }
        })();
    """.trimIndent()

    private val collectJs = """
        (function(){
          var nav = performance.getEntriesByType('navigation')[0] || {};
          var js = performance.getEntriesByType('resource').filter(function(r){ return /\.js(\?|$)/.test(r.name); })
            .map(function(r){ return {name: r.name.split('/').pop(), start: r.startTime, end: r.responseEnd}; });
          var paint = performance.getEntriesByType('paint').map(function(p){ return [p.name, p.startTime]; });
          return JSON.stringify({probe: window.__probe || null, js: js, paint: paint,
            domInteractive: nav.domInteractive, dcl: nav.domContentLoadedEventEnd, load: nav.loadEventEnd,
            rootChildren: (document.getElementById('root') || {childElementCount: -1}).childElementCount});
        })();
    """.trimIndent()

    @SuppressLint("SetJavaScriptEnabled")
    private fun newUiWebView(onHello: () -> Unit): WebView {
        val view = WebView(this)
        view.settings.javaScriptEnabled = true
        view.settings.domStorageEnabled = true
        view.webViewClient = object : WebViewClient() {
            override fun shouldInterceptRequest(v: WebView, req: WebResourceRequest): WebResourceResponse? =
                assetLoader.shouldInterceptRequest(req.url)
            override fun onRenderProcessGone(v: WebView, detail: RenderProcessGoneDetail): Boolean =
                gone("ui", v, detail)
        }
        val origins = setOf("https://appassets.androidplatform.net")
        if (WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) {
            WebViewCompat.addWebMessageListener(view, "probeBridge", origins,
                object : WebViewCompat.WebMessageListener {
                    override fun onPostMessage(v: WebView, m: WebMessageCompat, o: Uri, main: Boolean, r: JavaScriptReplyProxy) {
                        if (m.data == "hello") onHello()
                    }
                })
        }
        if (WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)) {
            WebViewCompat.addDocumentStartJavaScript(view, docStartJs, origins)
        }
        return view
    }

    private fun runWeb(loads: Int, outName: String, keep: Boolean) {
        val out = File(outDir, outName).apply { writeText("") }
        val features = JSONObject()
            .put("docStart", WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT))
            .put("msgListener", WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER))
            .put("provider", WebViewCompat.getCurrentWebViewPackage(this)?.versionName)
        out.appendText(JSONObject().put("features", features).toString() + "\n")
        WebView.setWebContentsDebuggingEnabled(true)
        fun one(i: Int) {
            if (i >= loads) { log("PROBE web done $outName"); return }
            keptUi?.let { root.removeView(it); it.destroy() }
            var helloMs = -1L
            val t0 = SystemClock.elapsedRealtime()
            val view = newUiWebView { helloMs = SystemClock.elapsedRealtime() - t0 }
            keptUi = view
            root.addView(view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
            var done = false
            view.webViewClient = object : WebViewClient() {
                override fun shouldInterceptRequest(v: WebView, req: WebResourceRequest): WebResourceResponse? =
                    assetLoader.shouldInterceptRequest(req.url)
                override fun onRenderProcessGone(v: WebView, detail: RenderProcessGoneDetail): Boolean = gone("ui", v, detail)
                override fun onPageFinished(v: WebView, url: String) {
                    if (done) return
                    done = true
                    val finishedMs = SystemClock.elapsedRealtime() - t0
                    main.postDelayed({
                        v.evaluateJavascript(collectJs) { raw ->
                            val rec = JSONObject().put("i", i).put("helloMs", helloMs).put("finishedMs", finishedMs)
                                .put("page", runCatching { JSONObject(JSONArray("[$raw]").getString(0)) }.getOrElse { JSONObject().put("raw", raw) })
                            out.appendText(rec.toString() + "\n")
                            log("web load $i/$loads hello=${helloMs}ms finished=${finishedMs}ms")
                            main.postDelayed({ if (i + 1 >= loads && !keep) { root.removeView(v); v.destroy(); keptUi = null }; one(i + 1) }, 200)
                        }
                    }, 1500)
                }
            }
            view.loadUrl("https://appassets.androidplatform.net/ui/index.html")
        }
        one(0)
    }

    // ── collate ───────────────────────────────────────────────────────────
    // The SHIPPED ranker (web/HostLibrary.kt), so this mode measures what the app runs.
    private fun icuRanks(options: JSONObject, strings: List<String>): List<Int> =
        com.aio.downloader.web.HostLibrary.rankGroup(options, strings)

    @SuppressLint("SetJavaScriptEnabled")
    private fun runCollate(inPath: String, outName: String) {
        val input = JSONObject(File(inPath).readText())
        val groups = input.getJSONArray("groups")
        val result = JSONObject()
            .put("locale", java.util.Locale.getDefault().toLanguageTag())
            .put("icu", android.icu.util.VersionInfo.ICU_VERSION.toString())
            .put("unicode", android.icu.lang.UCharacter.getUnicodeVersion().toString())
        val icu = JSONArray()
        for (g in 0 until groups.length()) {
            val grp = groups.getJSONObject(g)
            val arr = grp.getJSONArray("strings")
            icu.put(JSONArray(icuRanks(grp.optJSONObject("options") ?: JSONObject(), List(arr.length()) { arr.getString(it) })))
        }
        result.put("android", icu)
        // The WebView's V8 Intl.Collator, same algorithm as library-host.js rankGroup.
        val view = WebView(this)
        view.settings.javaScriptEnabled = true
        view.webViewClient = object : WebViewClient() {
            override fun onRenderProcessGone(v: WebView, detail: RenderProcessGoneDetail): Boolean = gone("collate", v, detail)
            override fun onPageFinished(v: WebView, url: String) {
                val js = """
                    (function(groups){
                      function rankGroup(options, strings){
                        var compare = new Intl.Collator(undefined, options || {}).compare;
                        var uniq = Array.from(new Set(strings)).sort(compare); var rank = new Map(); var r = -1;
                        for (var i = 0; i < uniq.length; i++){ if (i === 0 || compare(uniq[i-1], uniq[i]) !== 0) r++; rank.set(uniq[i], r); }
                        return strings.map(function(s){ return rank.get(s); });
                      }
                      return JSON.stringify({locale: new Intl.Collator().resolvedOptions().locale,
                        icu: (typeof process !== 'undefined') ? null : navigator.userAgent,
                        ranks: groups.map(function(g){ return rankGroup(g.options, g.strings); })});
                    })($groups);
                """.trimIndent()
                v.evaluateJavascript(js) { raw ->
                    result.put("webview", runCatching { JSONObject(JSONArray("[$raw]").getString(0)) }.getOrElse { JSONObject().put("raw", raw) })
                    File(outDir, outName).writeText(result.toString())
                    v.destroy()
                    log("PROBE collate done $outName")
                }
            }
        }
        view.loadDataWithBaseURL("https://probe.invalid/", "<html><body>c</body></html>", "text/html", "utf-8", null)
    }

    // ── crash ─────────────────────────────────────────────────────────────
    private fun gone(which: String, v: WebView, detail: RenderProcessGoneDetail): Boolean {
        val ev = JSONObject().put("view", which).put("didCrash", detail.didCrash())
            .put("priorityAtExit", detail.rendererPriorityAtExit()).put("t", SystemClock.elapsedRealtime())
        events.put(ev)
        log("PROBE gone $ev")
        (v.parent as? ViewGroup)?.removeView(v)
        v.destroy()
        if (v === keptUi) keptUi = null
        File(outDir, "gone.json").writeText(events.toString())
        return true
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun runCrash(kind: String, url: String) {
        val ui = keptUi ?: run { log("PROBE crash ERR no kept UI WebView (run web with keep=true first)"); return }
        val bridge = WebView(applicationContext)
        bridge.settings.javaScriptEnabled = true
        bridge.settings.domStorageEnabled = true
        bridge.webViewClient = object : WebViewClient() {
            var fired = false
            override fun onRenderProcessGone(v: WebView, detail: RenderProcessGoneDetail): Boolean = gone("bridge", v, detail)
            override fun onPageFinished(v: WebView, u: String) {
                if (fired) return
                fired = true
                log("bridge loaded $u; sending ui to chrome://$kind")
                main.postDelayed({ ui.loadUrl("chrome://$kind") }, 1000)
                main.postDelayed({
                    File(outDir, "crash-$kind.json").writeText(JSONObject().put("events", events)
                        .put("uiAlive", keptUi != null).put("processAlive", true).toString())
                    log("PROBE crash done $kind events=${events.length()}")
                }, 6000)
            }
        }
        bridge.loadUrl(url)
    }

    companion object { private const val TAG = "AioProbe" }
}
