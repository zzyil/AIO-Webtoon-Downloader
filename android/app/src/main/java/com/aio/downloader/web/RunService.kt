package com.aio.downloader.web

import android.app.ForegroundServiceStartNotAllowedException
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.PowerManager
import android.util.Log
import org.json.JSONObject

/**
 * Keeps the app alive while an engine works, and shows what it is doing.
 * Plan `sync-temp/plans/android-shared-ui.md` §16.5.
 *
 * A VIEW, not a decider. The core (Python `aio_core`) owns the queue, and each
 * download runs in an engine process bound to this one; this service only
 * exists so Android does not freeze or kill them meanwhile. What it shows and
 * whether it runs come from one state the core computes, `aio_core/hosts/activity.py`
 * ({active, title, text, done, total, runId, stopping}), pushed through
 * [CoreHost.Port.activity] into [update] whenever it changes. Up exactly while
 * `active`; that includes the gap between one queued download and the next,
 * because a dataSync service stopped there could not be started again from
 * the background (Android 12+).
 *
 * Starting it: [update] calls startForegroundService when the state turns
 * active. The core's boot hold (CoreHost.activityStarted) means nothing runs
 * before an Activity has been in front, so the first start is always from the
 * foreground. Should Android still refuse (the user left the app between a
 * pause and its resume), the downloads go on until the process is frozen, and
 * the next Activity start brings the service back (its state is still active).
 *
 * Stop button: [ACTION_STOP] → the core's `cancel_run` on the dispatcher (the
 * same door as the page's Stop: the core hears the cancel before the exit).
 *
 * The 6 h limit (API 35, `onTimeout`; dataSync time is capped per day): the
 * core pauses the queue with reason "android-timeout", which stops the run and
 * puts it back at the head as a resume job; the service stops at once, inside
 * the few seconds Android allows. The next Activity start lifts that pause
 * (CoreHost.activityStarted → transport_inproc.activity_started).
 *
 * Threads: [update] and every lifecycle method run on the main thread; no
 * Python call happens here (they go through [CoreHost.post]).
 */
class RunService : Service() {

    override fun onBind(intent: Intent?): IBinder? = null

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    override fun onCreate() {
        super.onCreate()
        instance = this
        wakeLock = (getSystemService(Context.POWER_SERVICE) as PowerManager)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "$TAG::run")
            .apply { setReferenceCounted(false); acquire(MAX_LOCK_MS) }
        wifiLock = (applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager)
            .createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "$TAG::run")
            .apply { setReferenceCounted(false); acquire() }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // startForeground first, on EVERY start command: each
        // startForegroundService call carries its own few-second deadline.
        val s = state
        if (intent?.action == ACTION_STOP) {
            val runId = intent.getStringExtra(EXTRA_RUN_ID)
            if (runId != null) CoreHost.cancelRun(runId)
        }
        try {
            startForegroundCompat(build(s))
        } catch (e: Exception) {
            // ForegroundServiceStartNotAllowedException / IllegalStateException
            // (API 31+: e.g. the dataSync daily limit is used up, or a Stop tap on
            // a notification left behind). Uncaught, it would kill the process
            // and every run with it; the next update() asks again.
            Log.w(TAG, "foreground start refused in onStartCommand", e)
            startRequested = false
            refused = true // until the next Activity start retries (retry())
            stopNow()
            return START_NOT_STICKY
        }
        if (!s.active) stopNow()
        return START_NOT_STICKY // a killed process restores its queue HELD (plan §16.2), never by itself
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        Log.w(TAG, "foreground time limit reached (type $fgsType): pausing the queue")
        CoreHost.timeoutPause()
        stopNow()
    }

    override fun onDestroy() {
        if (instance === this) instance = null
        // A state that landed between stopNow() and here could not re-post (the
        // instance is cleared in stopNow); this catches one posted before it.
        // Only while no newer service owns the id.
        if (instance == null) notificationManager(this).cancel(NOTIFICATION_ID)
        runCatching { wakeLock?.takeIf { it.isHeld }?.release() }
        runCatching { wifiLock?.takeIf { it.isHeld }?.release() }
        super.onDestroy()
    }

    /** Leaves at once as far as update() can tell: a state that arrives before
     *  onDestroy starts a new service instead of re-posting the notification
     *  through this one (which no foreground service would then own). */
    private fun stopNow() {
        if (instance === this) instance = null
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun startForegroundCompat(n: Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIFICATION_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIFICATION_ID, n)
        }
    }

    private var lockedForRun: String? = null

    private fun refresh(s: State) {
        if (!s.active) {
            stopNow()
            return
        }
        // Each new download re-arms the wake lock's bound (not reference
        // counted: acquire resets the timeout), so it is per run, not per
        // service lifetime; one long queue can keep a service for days.
        if (s.runId != null && s.runId != lockedForRun) {
            lockedForRun = s.runId
            runCatching { wakeLock?.acquire(MAX_LOCK_MS) }
        }
        notificationManager(this).notify(NOTIFICATION_ID, build(s))
    }

    private fun build(s: State): Notification {
        ensureChannels(this)
        val b = Notification.Builder(this, CHANNEL_RUNS)
            .setContentTitle(s.title)
            .setContentText(s.text.ifEmpty { null })
            .setSmallIcon(android.R.drawable.stat_sys_download)
            .setContentIntent(openApp(this))
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setCategory(Notification.CATEGORY_PROGRESS)
        if (s.total > 0) b.setProgress(s.total, s.done, false)
        if (s.runId != null && !s.stopping) {
            val stop = PendingIntent.getService(
                this, 1,
                Intent(this, RunService::class.java).setAction(ACTION_STOP).putExtra(EXTRA_RUN_ID, s.runId),
                PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
            )
            b.addAction(Notification.Action.Builder(null, "Stop", stop).build())
        }
        return b.build()
    }

    /** One hosts/activity.py state. */
    data class State(
        val active: Boolean, val title: String, val text: String, val done: Int, val total: Int,
        val runId: String?, val stopping: Boolean,
    ) {
        companion object {
            val IDLE = State(false, "Downloads", "", 0, 0, null, false)

            fun parse(json: String): State {
                val o = JSONObject(json)
                return State(
                    active = o.optBoolean("active"),
                    title = o.optString("title").ifEmpty { "Downloads" },
                    text = o.optString("text"),
                    done = o.optInt("done"),
                    total = o.optInt("total"),
                    runId = if (o.isNull("runId")) null else o.optString("runId").ifEmpty { null },
                    stopping = o.optBoolean("stopping"),
                )
            }
        }
    }

    companion object {
        private const val TAG = "AioWeb"
        const val ACTION_STOP = "com.aio.downloader.web.STOP_RUN"
        private const val EXTRA_RUN_ID = "runId"
        private const val CHANNEL_RUNS = "downloads" // also every earlier version's id: one "Downloads" entry in Settings
        private const val CHANNEL_DONE = "downloads-done"
        private const val NOTIFICATION_ID = 1001 // AppUpdater keeps clear of it (grep 1001 there)
        private const val DONE_NOTIFICATION_ID = 1003
        // The wake lock's own bound, not the download's: re-armed for each new run (refresh).
        private const val MAX_LOCK_MS = 6L * 60 * 60 * 1000

        private val main = Handler(Looper.getMainLooper())

        /** Main thread only. */
        private var instance: RunService? = null
        private var startRequested = false
        // Android refused the last start (from the background, or the daily
        // dataSync time used up): progress states do not ask again, each would
        // be refused the same way; the next Activity start does (retry()).
        private var refused = false

        @Volatile
        var state: State = State.IDLE
            private set

        /** A new state from the core, from any thread. */
        fun post(context: Context, json: String) {
            val app = context.applicationContext
            val s = try {
                State.parse(json)
            } catch (e: Exception) {
                Log.w(TAG, "bad activity state: $json", e)
                return
            }
            main.post { update(app, s) }
        }

        /** Main thread. The app came to the front (CoreHost.activityStarted):
         *  a start Android refused earlier may succeed now. */
        fun retry(app: Context) {
            refused = false
            update(app, state)
        }

        /** Main thread. A new state; starts, refreshes or stops the service. */
        fun update(app: Context, s: State = state) {
            val firstRun = s.runId != null && state.runId == null
            state = s
            // The moment the notification is for: ask once, with the app in front.
            if (firstRun) HostPermissions.askForFirstDownload()
            val svc = instance
            when {
                svc != null -> {
                    startRequested = false
                    svc.refresh(s)
                }
                s.active && !startRequested && !refused -> {
                    try {
                        app.startForegroundService(Intent(app, RunService::class.java))
                        startRequested = true // until onCreate: one start, however many states arrive
                    } catch (e: Exception) {
                        // ForegroundServiceStartNotAllowedException (API 31+): see the class doc.
                        val fromBackground = Build.VERSION.SDK_INT >= Build.VERSION_CODES.S &&
                            e is ForegroundServiceStartNotAllowedException
                        Log.w(TAG, if (fromBackground) "foreground start refused from the background" else "service start failed", e)
                        refused = true
                    }
                }
            }
            if (!s.active) {
                startRequested = false
                refused = false // the next active stretch asks once more
            }
            CoreHost.warmRule()
        }

        /** A run ended while the page was not in front: one notice, not ongoing. */
        fun finished(context: Context, json: String) {
            val app = context.applicationContext
            main.post {
                runCatching {
                    val o = JSONObject(json)
                    ensureChannels(app)
                    val n = Notification.Builder(app, CHANNEL_DONE)
                        .setContentTitle(o.optString("title"))
                        .setContentText(o.optString("text"))
                        .setStyle(Notification.BigTextStyle().bigText(o.optString("text")))
                        .setSmallIcon(android.R.drawable.stat_sys_download_done)
                        .setContentIntent(openApp(app))
                        .setAutoCancel(true)
                        .build()
                    notificationManager(app).notify(DONE_NOTIFICATION_ID, n)
                }.onFailure { Log.w(TAG, "finished notice failed", it) }
            }
        }

        private fun notificationManager(c: Context) = c.getSystemService(NotificationManager::class.java)

        private fun ensureChannels(c: Context) {
            val m = notificationManager(c)
            m.createNotificationChannel(
                NotificationChannel(CHANNEL_RUNS, "Downloads", NotificationManager.IMPORTANCE_LOW)
                    .apply { description = "Progress for running downloads" },
            )
            m.createNotificationChannel(
                NotificationChannel(CHANNEL_DONE, "Finished downloads", NotificationManager.IMPORTANCE_DEFAULT)
                    .apply { description = "A download finished or failed while the app was in the background" },
            )
        }

        private fun openApp(c: Context): PendingIntent = PendingIntent.getActivity(
            c, 0,
            Intent(c, WebUiActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT,
        )
    }
}
