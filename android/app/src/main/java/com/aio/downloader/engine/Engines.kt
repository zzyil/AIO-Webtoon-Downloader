package com.aio.downloader.engine

import android.app.ActivityManager
import android.content.Context
import android.os.Process
import android.os.SystemClock
import android.util.Log
import org.json.JSONObject

/**
 * The main process's engine processes: one [EnginePool] over [ServiceLauncher].
 * What Python sees of it is [start], [abort] and [kill], through `CoreHost.Port`
 * (`aio_core/hosts/android_spawner.py` states the contract).
 *
 * When a spare is kept is CoreHost's rule (grep warmRule).
 */
object Engines {
    private const val TAG = "AioEngine"
    private const val SWEEP_WAIT_MS = 2_000L

    @Volatile
    private var pool: EnginePool? = null

    /** Once, main process, before Python starts (CoreHost.boot). Not on the main thread: it may wait. */
    fun init(context: Context) {
        if (pool != null) return
        val app = context.applicationContext
        // A failed sweep must not cost the app its core: the engines' own death watch remains.
        runCatching { sweepLeftovers(app) }.onFailure { Log.e(TAG, "leftover sweep failed", it) }
        pool = EnginePool(ServiceLauncher(app), ServiceLauncher.SERVICES.size, log = { Log.i(TAG, it) })
    }

    /** {"handle", "pid"} or {"error"}; never throws (a Java exception's text is poor as a user message). */
    fun start(jobId: String, jobJson: String, outFd: Int, errFd: Int, statusFd: Int): String = try {
        val s = checkNotNull(pool) { "the engine pool is not set up" }.start(jobId, jobJson, outFd, errFd, statusFd)
        JSONObject().put("handle", s.handle).put("pid", s.pid).toString()
    } catch (e: Throwable) {
        // An IllegalStateException is the pool's own verdict (a Stop's included); anything else is a bug.
        if (e is IllegalStateException) Log.i(TAG, "no engine for job $jobId: ${e.message}")
        else Log.e(TAG, "no engine for job $jobId", e)
        JSONObject().put("error", e.message ?: e.javaClass.simpleName).toString()
    }

    fun abort(jobId: String) {
        pool?.abort(jobId)
    }

    fun kill(handle: Int) {
        pool?.kill(handle)
    }

    /** Keep one engine started ahead of the next job, or end the idle one. No effect before [init]. */
    fun setWarm(on: Boolean) {
        pool?.setWarm(on)
    }

    /**
     * Ends engine processes of an earlier main process. They end themselves when
     * it dies ([EngineService]); this is for one that did not, because two
     * engines writing one run's work folder would corrupt it.
     */
    private fun sweepLeftovers(app: Context) {
        val name = Regex(Regex.escape(app.packageName) + ":engine\\d+")
        val am = app.getSystemService(ActivityManager::class.java)
        fun left() = am.runningAppProcesses.orEmpty().filter { it.uid == Process.myUid() && name.matches(it.processName) }
        val found = left()
        if (found.isEmpty()) return
        Log.w(TAG, "ending leftover engines: ${found.map { "${it.processName}/${it.pid}" }}")
        found.forEach { Process.killProcess(it.pid) }
        val end = SystemClock.elapsedRealtime() + SWEEP_WAIT_MS
        while (left().isNotEmpty() && SystemClock.elapsedRealtime() < end) Thread.sleep(20)
    }
}
