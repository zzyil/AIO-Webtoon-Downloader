package com.aio.downloader.engine

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.ParcelFileDescriptor
import android.os.Process
import android.util.Log
import org.json.JSONObject

/**
 * [EnginePool]'s engines as Android processes: binds one [EngineService] per
 * slot, and ends it.
 *
 * A bound service gets about the main process's own priority, so an engine is
 * as hard to reclaim as the app while the app is in front or RunService is up.
 *
 * KILL = UNBIND, THEN KILL. BIND_AUTO_CREATE restarts a service whose process
 * died while it was still bound (measured: ~1.8 s later, plan
 * `sync-temp/plans/android-shared-ui.md` §17.11). An engine that ends by itself
 * is unbound on its death notice, before that restart.
 *
 * Each engine gets a browser of its own ([BrowserServer]), closed with it.
 */
class ServiceLauncher(private val app: Context) : EnginePool.Launcher {

    override fun launch(slot: Int, events: EnginePool.Events): EnginePool.Engine =
        Bound(SERVICES[slot], events).apply { bind() }

    private inner class Bound(
        private val service: Class<out EngineService>,
        private val events: EnginePool.Events,
    ) : ServiceConnection, EnginePool.Engine {
        // Guarded by `this`. No call out of this class is made while holding it
        // except to Android (the pool's lock is taken by `events`, and the pool
        // calls us holding it).
        private var engine: IEngine? = null
        private var bound = false
        private var ended = false // kill() was called
        private var reported = false

        private val browser = BrowserServer(app, service.simpleName) // no WebView before the job asks for one

        @Volatile
        override var pid = 0
            private set

        fun bind() {
            synchronized(this) { bound = true } // also when refused: Android wants the unbind then too
            val ok = try {
                app.bindService(Intent(app, service), this, Context.BIND_AUTO_CREATE)
            } catch (e: SecurityException) {
                unbind()
                throw e
            }
            if (!ok) {
                unbind()
                error("bindService refused ${service.simpleName}")
            }
        }

        override fun onServiceConnected(name: ComponentName, binder: IBinder) {
            val e = IEngine.Stub.asInterface(binder)
            synchronized(this) {
                if (ended || engine != null) return // killed before it came up, or a restart we did not want
                engine = e
            }
            try {
                binder.linkToDeath({ died() }, 0)
                e.attach(host, browser)
            } catch (x: Exception) { // RemoteException: it died already
                Log.w(TAG, "${service.simpleName} died at the bind", x)
                died()
            }
        }

        override fun onServiceDisconnected(name: ComponentName) = died()

        override fun onBindingDied(name: ComponentName) = died()

        private val host = object : IEngineHost.Stub() {
            override fun attached(pid: Int) {
                this@Bound.pid = pid
                if (synchronized(this@Bound) { ended }) Process.killProcess(pid)
            }

            override fun ready(info: String) = events.ready(info)
            override fun failed(error: String) = events.failed(error)
        }

        override fun run(job: String, outFd: Int, errFd: Int, statusFd: Int) {
            val e = checkNotNull(synchronized(this) { engine }) { "not connected" }
            browser.jobStarts(isDownload = JSONObject(job).optString("kind") == "run")
            // Duplicates: the binder call sends its own copies, and the caller
            // (android_spawner.py) closes the originals.
            ParcelFileDescriptor.fromFd(outFd).use { out ->
                ParcelFileDescriptor.fromFd(errFd).use { err ->
                    ParcelFileDescriptor.fromFd(statusFd).use { status -> e.run(job, out, err, status) }
                }
            }
        }

        override fun kill() {
            val connected = synchronized(this) {
                if (ended) return
                ended = true
                engine != null
            }
            unbind()
            val p = pid
            // pid unknown while connected: attached() is on its way and kills it
            // (the unbind makes it end itself anyway).
            if (p != 0) Process.killProcess(p)
            // Never connected: no death notice will come. Its process, if Android
            // still creates one, has no Python and ends at the unbind.
            if (!connected) main.post { died() }
        }

        private fun died() {
            synchronized(this) {
                if (reported) return
                reported = true
                ended = true
            }
            unbind() // first: while bound, Android would start it again
            browser.close()
            events.died()
        }

        private fun unbind() {
            synchronized(this) {
                if (!bound) return
                bound = false
            }
            runCatching { app.unbindService(this) }.onFailure { Log.w(TAG, "unbind ${service.simpleName}", it) }
        }
    }

    companion object {
        private const val TAG = "AioEngine"
        private val main = Handler(Looper.getMainLooper())

        /** Slot → service class; the manifest gives each its `:engineN` process. */
        val SERVICES: List<Class<out EngineService>> = listOf(
            EngineService0::class.java, EngineService1::class.java, EngineService2::class.java,
            EngineService3::class.java, EngineService4::class.java, EngineService5::class.java,
        )
    }
}
