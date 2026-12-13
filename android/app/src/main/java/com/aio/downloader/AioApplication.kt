package com.aio.downloader

import android.app.Application
import android.os.Build
import com.aio.downloader.web.CoreHost
import java.io.File

/**
 * Starts the app core as soon as the process exists (plan
 * `sync-temp/plans/android-shared-ui.md` §16.2), so it boots while the first
 * page loads (S0 R3: ready about a second after process start). The call
 * returns at once; the work is on [CoreHost]'s own thread.
 *
 * This also runs when Android starts the process WITHOUT a user (a
 * notification action, the system installer reading a downloaded update
 * through the FileProvider). That is why the core
 * adopts its saved queue HELD: nothing starts until an Activity is in front
 * ([CoreHost.activityStarted]).
 */
class AioApplication : Application() {
    override fun onCreate() {
        super.onCreate()
        // Only the main process runs a core: web/RestartActivity lives in
        // ":restart" and must not boot a second Python next to the one it kills;
        // an ":engineN" process (engine/EngineService.kt) starts its own Python.
        if (!isMainProcess()) return
        CoreHost.start(this)
    }

    private fun isMainProcess(): Boolean {
        val name = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
            getProcessName()
        } else {
            runCatching { File("/proc/self/cmdline").readText().trimEnd('\u0000') }.getOrNull()
        }
        return name == null || name == packageName
    }
}
