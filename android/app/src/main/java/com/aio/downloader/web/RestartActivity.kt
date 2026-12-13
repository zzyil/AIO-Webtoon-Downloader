package com.aio.downloader.web

import android.app.Activity
import android.content.Context
import android.content.Intent
import android.os.Bundle
import android.os.Process
import android.util.Log

/**
 * Restarts the app process: the boot banner's Retry on Android (contract
 * `restartCore`, [UiBridge.restartCore]; renderer src/components/CoreStatusBanner.jsx).
 *
 * WHY A PROCESS RESTART: Python cannot be started twice in one process
 * ([CoreHost] LIFETIME), so a core that failed to boot can only come back in a
 * new one.
 *
 * WHY A SEPARATE ACTIVITY IN ITS OWN PROCESS (`:restart` in the manifest; the
 * pattern of Jake Wharton's ProcessPhoenix): the main process cannot reliably
 * kill itself AND start its launcher, since whichever comes first races the
 * other. This activity, in front and in another process, kills the main
 * process by pid, then starts the launcher (allowed: an activity in front
 * starts it, so no background-launch rule applies), then exits. Its process
 * must not boot a core: [com.aio.downloader.AioApplication] skips CoreHost in
 * any process but the main one.
 *
 * Only called when the core is NOT up, so no download or engine op is running
 * (only the core starts them) and nothing is lost but the page.
 */
class RestartActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val pid = intent.getIntExtra(EXTRA_PID, -1)
        if (pid > 0 && pid != Process.myPid()) Process.killProcess(pid)
        val launch = packageManager.getLaunchIntentForPackage(packageName)
        if (launch != null) {
            startActivity(launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK))
        } else {
            Log.e("AioWeb", "restart: no launcher intent")
        }
        finish()
        Runtime.getRuntime().exit(0)
    }

    companion object {
        private const val EXTRA_PID = "aio.restart.pid"

        /** From the main process, with an Activity in front ([UiPage.host]). Main thread. */
        fun restart(from: Context) {
            from.startActivity(
                Intent(from, RestartActivity::class.java)
                    .putExtra(EXTRA_PID, Process.myPid())
                    .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK),
            )
        }
    }
}
