package com.aio.downloader.web

import android.content.Context
import android.os.Handler
import android.os.HandlerThread
import android.os.Looper
import android.os.Process
import android.os.SystemClock
import android.util.Log
import com.aio.downloader.core.ImageCodecBridge
import com.aio.downloader.engine.Engines
import com.aio.downloader.engine.PythonStart
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/**
 * The app core (Python `aio_core`) inside this process, and the one thread that
 * talks to it. Plan: `sync-temp/plans/android-shared-ui.md` §16.1-16.2. The
 * Python half is `aio_core/transport_inproc.py` (read its header first: it
 * draws who calls whom).
 *
 * THREADS
 *  - `aio-ui-bridge` (the dispatcher): every Kotlin → Python call is posted
 *    here, [boot] first. One thread, FIFO, so anything posted after [start]
 *    runs after the core answered its handshake, and calls reach the core in
 *    the order the page made them. The main thread NEVER calls Python: a core
 *    call can wait on the GIL or a disk.
 *  - `aio-host-collate`, `aio-host-pdf`: the core's requests to Kotlin
 *    ([HostLibrary]). Separate from the dispatcher so a slow PDF render stalls
 *    neither the page's calls nor a library scan's collation.
 *  - Python's own threads call [Port]. Its page/host/service methods only hand
 *    work to another thread: they run under the core's send lock (see the
 *    Python header). The engine methods and [Port.prepareImages] are called
 *    with no lock held.
 *
 * DOWNLOADS AND ENGINE OPS do not run in this process: each job gets an engine
 * process of its own ([Engines], `aio_core/hosts/proc_engine.py`). [RunService]
 * keeps this process alive meanwhile and is driven by [Port.activity].
 *
 * LIFETIME: started from [com.aio.downloader.AioApplication] and never stopped;
 * it lives as long as the process (Python cannot be started twice in one, so
 * there is no restart: a failed boot is reported to the page as
 * `aio:ready {ok:false}`).
 *
 * Used by: [UiBridge] (the page's calls), [WebUiActivity] (visibility, the boot
 * hold), [UiPage] (theme events), [LocalFiles] (which folders the page may read).
 */
object CoreHost {
    private const val TAG = "AioWeb"

    private val thread = HandlerThread("aio-ui-bridge").apply { start() }
    private val dispatcher = Handler(thread.looper)
    private val main = Handler(Looper.getMainLooper())
    private val collateWork = Executors.newSingleThreadExecutor { Thread(it, "aio-host-collate") }
    private val pdfWork = Executors.newSingleThreadExecutor { Thread(it, "aio-host-pdf") }

    private val started = AtomicBoolean(false)
    private var startedAtMs = 0L // when start() was called, after process start (the boot log's split)

    /** The Python Connection. Set once boot's `start` returned; dispatcher and host-work threads read it. */
    @Volatile
    private var conn: PyObject? = null

    /** True once the handshake succeeded; [bootError] says why when it did not. */
    @Volatile
    var ready = false
        private set

    @Volatile
    var bootError: String? = null
        private set

    /** Where the library and the cover cache are; read by [LocalFiles] on WebView IO threads. */
    data class LibraryState(
        val root: String,
        val configured: String,
        val defaultRoot: String,
        val thumbCache: String,
        /** The engine's cached search covers (transport_inproc.library_state). */
        val searchCovers: String,
    )

    @Volatile
    var library: LibraryState? = null
        private set

    /** The application context, from [start]; any thread. */
    @Volatile
    private var app0: Context? = null

    /** Idempotent. Returns at once; the boot runs on the dispatcher. */
    fun start(context: Context) {
        if (!started.compareAndSet(false, true)) return
        val app = context.applicationContext
        app0 = app
        startedAtMs = SystemClock.elapsedRealtime() - Process.getStartElapsedRealtime()
        dispatcher.post { boot(app) }
    }

    /** For [Port]'s service calls: [start] ran before Python could call anything. */
    private val app: Context get() = checkNotNull(app0)

    /** The application context; valid once [start] ran (the page's channels run after it). */
    val appContext: Context get() = app

    private fun boot(app: Context) {
        val t0 = SystemClock.elapsedRealtime()
        try {
            // Before Python (a leftover may hold its start lock) and before the
            // core adopts the saved queue (it may still write a run's folder).
            Engines.init(app)
            PythonStart.ensure(app)
            val t1 = SystemClock.elapsedRealtime()
            val files = app.filesDir
            // The default library is app-scoped external storage (no permission,
            // visible over USB); internal storage only when the device has no
            // external volume mounted.
            val external = app.getExternalFilesDir(null) ?: files
            val config = JSONObject()
                .put("dataDir", File(files, "core").absolutePath)
                .put("workDir", File(files, "work").absolutePath)
                .put("defaultLibraryDir", File(external, "manga").absolutePath)
                .put("cacheDir", app.cacheDir.absolutePath)
            val c = Python.getInstance().getModule("aio_core.transport_inproc")
                .callAttr("start", config.toString(), Port)
            conn = c
            val hello = c.callAttr("boot", Contract.CONTRACT_HASH, Contract.PROTOCOL).toString()
            refreshLibrary()
            ready = true
            applyHostSettings()
            // An Activity that started before this point could not know the library
            // folder yet, so whether file access is needed: tell the page now.
            main.post {
                HostPermissions.push(app)
                warmRule()
            }
            val now = SystemClock.elapsedRealtime()
            Log.i(
                TAG,
                "core ready ${now - Process.getStartElapsedRealtime()} ms after process start: " +
                    "asked at $startedAtMs ms, waited ${t0 - Process.getStartElapsedRealtime() - startedAtMs} ms " +
                    "for its thread, python ${t1 - t0} ms, core ${now - t1} ms; $hello",
            )
        } catch (e: Throwable) {
            // A PyException's message is the Python traceback's last line; the
            // full trace is in logcat for whoever reads the report.
            bootError = e.message?.lineSequence()?.lastOrNull { it.isNotBlank() } ?: e.javaClass.simpleName
            Log.e(TAG, "core failed to start", e)
        }
    }

    /** Runs [block] on the dispatcher, after the boot and everything posted before it. */
    fun post(block: () -> Unit) {
        dispatcher.post {
            try {
                block()
            } catch (e: Throwable) {
                Log.e(TAG, "dispatcher job failed", e)
            }
        }
    }

    /** The core, or null when the boot failed. Dispatcher thread only (inside [post]). */
    fun core(): PyObject? = if (ready) conn else null

    /** The `aio:ready` answer the adapter waits for (aio-api.gen.js whenReady). */
    fun readyReply(): JSONObject =
        if (ready) JSONObject().put("ok", true)
        else JSONObject().put("ok", false).put("error", bootError ?: "the app core did not start")

    /** Re-reads the library folders from the core. Dispatcher thread (boot, after a settings save). */
    fun refreshLibrary() {
        val s = JSONObject((conn ?: return).callAttr("library_state").toString())
        library = LibraryState(
            root = s.getString("root"),
            configured = s.getString("configured"),
            defaultRoot = s.getString("defaultRoot"),
            thumbCache = s.getString("thumbCache"),
            searchCovers = s.optString("searchCovers"),
        )
    }

    /**
     * Hands the settings the HOST acts on to their owners: the app-update switch
     * and delay ([HostUpdates]). Dispatcher thread (boot, after a settings save).
     * A failure is logged: the updater keeps its last values.
     */
    fun applyHostSettings() {
        val c = conn ?: return
        try {
            HostUpdates.applySettings(app, JSONObject(c.callAttr("call", "core.settings.get", "{}").toString()))
        } catch (e: Throwable) {
            Log.e(TAG, "app-update settings not applied", e)
        }
    }

    /**
     * The Activity became visible (transport_inproc `activity_started`). The
     * FIRST time in a process this ends the core's boot hold (plan §16.2):
     * until a user has the app in front, a restored queue must not start a
     * download (Android 12+ refuses a foreground service started from the
     * background). Every time, it lifts a pause the 6 h limit caused and shows
     * the page; a service start Android refused earlier is retried.
     */
    fun activityStarted() {
        inFront = true
        RunService.retry(app0 ?: return) // applies warmRule too
        post {
            val c = core() ?: return@post
            Log.i(TAG, "activity started: ${c.callAttr("activity_started")}")
        }
    }

    /** The notification's Stop for one run (the page's goes through UiBridge.cancelDownload). */
    fun cancelRun(runId: String) = post {
        Log.i(TAG, "stop $runId: ${core()?.callAttr("cancel_run", runId)}")
    }

    /** RunService.onTimeout: Android's daily foreground-service time ran out. */
    fun timeoutPause() = post {
        Log.i(TAG, "timeout pause: ${core()?.callAttr("timeout_pause")}")
    }

    /** The Activity stopped: the page's events wait, and the core writes its debounced records (Android may end a stopped process without warning). */
    fun activityStopped() {
        inFront = false
        warmRule()
        post { core()?.callAttr("activity_stopped") }
    }

    private var inFront = false // main thread

    /**
     * Keeps a started engine in reserve (so the next job starts in milliseconds,
     * not seconds) while the app is in front or work is going on, and at no other
     * time: it costs as much memory as a small app. Main thread; called when
     * either half changes ([RunService.update] owns the other). Not before the
     * core is up: an engine starting beside the boot would only slow it.
     */
    fun warmRule() {
        if (ready) Engines.setWarm(inFront || RunService.state.active)
    }

    /**
     * What Python holds of this host. Called from Python threads under the core's
     * send lock: NOTHING here may call back into Python on the calling thread.
     */
    object Port {
        /** One reply or event line for page generation [gen]. */
        fun toPage(gen: Int, line: String) {
            UiBridge.deliver(gen, line)
        }

        /** A new hosts/activity.py state: the foreground service follows it. */
        fun activity(stateJson: String) {
            RunService.post(app, stateJson)
        }

        /** A run ended while the page was not in front: {title, text}. */
        fun runFinished(noticeJson: String) {
            RunService.finished(app, noticeJson)
        }

        /**
         * Once, before the core first opens a picture in this process (a picked cover
         * in a metadata edit, or a library cover from a CBZ): gives Pillow the
         * platform's codec for the formats its build lacks. That is AVIF (Android
         * 12+); WebP only if the build fell back to Chaquopy's own Pillow
         * (android/wheels/README.md). A failure is logged and the work goes on; only
         * such a picture then fails, with Pillow's own error.
         */
        fun prepareImages() {
            try {
                val caps = Python.getInstance().getModule("aio_android")
                    .callAttr("set_image_codec_bridge", ImageCodecBridge)
                Log.i(TAG, "image codec: $caps")
            } catch (e: Throwable) {
                Log.e(TAG, "image codec not installed", e)
            }
        }

        /**
         * aio_core/hosts/android_spawner.py: run one engine job in a process of
         * its own. Blocks the calling job thread (no lock held) until an engine
         * has the job.
         */
        fun engineStart(jobId: String, jobJson: String, outFd: Int, errFd: Int, statusFd: Int): String =
            Engines.start(jobId, jobJson, outFd, errFd, statusFd)

        /** The job was stopped before engineStart returned; returns at once. */
        fun engineAbort(jobId: String) = Engines.abort(jobId)

        /** Ends that process; returns at once. */
        fun engineKill(handle: Int) = Engines.kill(handle)

        /** A core → host request (Contract.HOST_METHODS_SERVED_BY_HOST); answered through `host_reply`. */
        fun hostRequest(id: Long, method: String, paramsJson: String) {
            val work = if (method == "host.pdfThumb") pdfWork else collateWork
            work.execute {
                val done = AtomicBoolean(false)
                val reply = object : Reply {
                    override fun ok(value: Any?) {
                        if (done.compareAndSet(false, true)) answer(id, true, jsonText(value))
                    }

                    override fun fail(message: String) {
                        if (done.compareAndSet(false, true)) answer(id, false, message)
                    }
                }
                try {
                    if (!dispatchHostMethod(HostLibrary, method, JSONObject(paramsJson), reply)) {
                        reply.fail("host has no method $method")
                    }
                } catch (e: Throwable) {
                    Log.w(TAG, "$method failed", e)
                    reply.fail(e.message ?: e.javaClass.simpleName)
                }
            }
        }

        private fun answer(id: Long, ok: Boolean, payload: String) {
            try {
                conn?.callAttr("host_reply", id, ok, payload)
            } catch (e: Throwable) {
                Log.e(TAG, "host_reply $id failed", e)
            }
        }
    }

    /** A [Reply] value as JSON text. */
    fun jsonText(value: Any?): String = when (value) {
        null, JSONObject.NULL -> "null"
        is JSONObject, is JSONArray, is Number, is Boolean -> value.toString()
        is String -> JSONObject.quote(value)
        else -> throw IllegalArgumentException("not a JSON value: ${value.javaClass.name}")
    }
}
