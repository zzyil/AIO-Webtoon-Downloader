package com.aio.downloader.engine

import android.app.Service
import android.content.Intent
import android.os.Build
import android.os.IBinder
import android.os.ParcelFileDescriptor
import android.os.Process
import android.os.SystemClock
import android.util.Log
import android.webkit.WebView
import com.aio.downloader.core.ImageCodecBridge
import com.chaquo.python.PyObject
import com.chaquo.python.Python
import org.json.JSONObject
import java.util.concurrent.LinkedBlockingQueue

/**
 * An engine process: Python + aio-dl.py, one job, then the process ends.
 * Plan `sync-temp/plans/android-shared-ui.md` §17.2 (D-P5-1: Stop is a kill, as
 * on desktop). Each subclass below is declared in the manifest with its own
 * `android:process`, so binding one starts a process; [ServiceLauncher] (main
 * process) binds them and [EnginePool] decides when.
 *
 * Life: bound → [IEngine.attach] → Python starts, the engine is imported →
 * `ready` (now a spare) → [IEngine.run] → engine_child.serve() runs the job and
 * ends the process with os._exit. A process is never used for a second job:
 * aio-dl.py keeps per-run state in module globals.
 *
 * It must not outlive its owner: an orphan would keep writing a work folder
 * that a relaunched core resumes too. So it kills itself when the main
 * process's binder dies and when it is unbound. (The main process also sweeps
 * leftovers at its start, [Engines.sweepLeftovers].)
 *
 * No android.webkit here: Android allows one process per WebView data folder,
 * and even a CookieManager call would claim it. The browser stays in the main
 * process; this one drives it through [remoteBrowser].
 *
 * Threads: one, `engine`, owns Python: it starts it, imports and runs the job
 * (the thread that starts Python is Python's main thread). Binder calls only
 * queue work for it.
 */
abstract class EngineService : Service() {
    private val work = LinkedBlockingQueue<() -> Unit>()

    @Volatile
    private var host: IEngineHost? = null // also keeps the proxy alive: a collected proxy's death watch is lost

    private lateinit var child: PyObject // aio_core.hosts.engine_child; engine thread only

    override fun onCreate() {
        super.onCreate()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            runCatching { WebView.disableWebView() }.onFailure { Log.w(TAG, "disableWebView", it) }
        }
        // 8 MB: a desktop main thread's stack. Android's default is 1 MB, and
        // the engine recurses through HTML parsers and Pillow.
        Thread(null, { while (true) work.take()() }, "engine", 8L * 1024 * 1024).start()
    }

    override fun onBind(intent: Intent): IBinder = binder

    /** The main process let go (it does that before every kill): end, whatever is running. */
    override fun onUnbind(intent: Intent): Boolean {
        die("unbound")
        return false
    }

    private fun die(why: String) {
        Log.i(TAG, "engine ${Process.myPid()} ends: $why")
        Process.killProcess(Process.myPid())
    }

    private val binder = object : IEngine.Stub() {
        override fun attach(h: IEngineHost, browser: IBrowser) {
            if (host != null) return
            host = h
            try {
                h.asBinder().linkToDeath({ die("the main process is gone") }, 0)
                h.attached(Process.myPid())
            } catch (e: Exception) { // RemoteException: dead already
                die("the main process is gone ($e)")
                return
            }
            work.put { boot(h, browser) }
        }

        override fun run(
            job: String,
            stdoutFd: ParcelFileDescriptor,
            stderrFd: ParcelFileDescriptor,
            statusFd: ParcelFileDescriptor,
        ) {
            // Python owns the descriptors from here (engine_child closes or keeps them to the end).
            val fds = intArrayOf(stdoutFd.detachFd(), stderrFd.detachFd(), statusFd.detachFd())
            work.put {
                try {
                    child.callAttr("serve", job, fds[0], fds[1], fds[2])
                } catch (e: Throwable) {
                    // serve() ends the process itself; getting here means it could not.
                    Log.e(TAG, "engine job did not run", e)
                }
                die("the job returned") // no exit code in the status pipe: reported as died
            }
        }
    }

    private fun boot(h: IEngineHost, browser: IBrowser) {
        try {
            val t0 = SystemClock.elapsedRealtime()
            PythonStart.ensure(this)
            val t1 = SystemClock.elapsedRealtime()
            child = Python.getInstance().getModule("aio_core.hosts.engine_child")
            val codec = child.callAttr(
                "boot_android", cacheDir.absolutePath, ImageCodecBridge, remoteBrowser(browser, cacheDir),
            ).toString()
            h.ready(
                JSONObject().put("pythonMs", t1 - t0).put("importMs", SystemClock.elapsedRealtime() - t1)
                    .put("codec", codec).toString(),
            )
        } catch (e: Throwable) {
            Log.e(TAG, "engine failed to start", e)
            // The last line of a PyException's message is Python's error.
            val why = e.message?.lineSequence()?.lastOrNull { it.isNotBlank() } ?: e.javaClass.simpleName
            runCatching { h.failed(why) } // the main process kills this one
        }
    }

    private companion object {
        const val TAG = "AioEngine"
    }
}

// One class per manifest entry; [ServiceLauncher.SERVICES] lists them.
class EngineService0 : EngineService()
class EngineService1 : EngineService()
class EngineService2 : EngineService()
class EngineService3 : EngineService()
class EngineService4 : EngineService()
class EngineService5 : EngineService()
