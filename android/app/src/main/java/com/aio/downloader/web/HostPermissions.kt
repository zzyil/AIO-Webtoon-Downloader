package com.aio.downloader.web

import android.Manifest
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.Settings
import android.util.Log
import androidx.core.app.NotificationManagerCompat
import org.json.JSONArray
import org.json.JSONObject

/**
 * The two permissions the WebView UI asks for (plan §16.8; contract members
 * getPermissions / requestPermission / onPermissionsChanged, renderer
 * `src/hooks/usePermissions.js`):
 *
 *  - STORAGE: all-files access (API 30+), or WRITE_EXTERNAL_STORAGE below API
 *    30. Python reads the library by path, and without it Android shows the app
 *    only the files it created itself in a shared folder: the library scan does
 *    not fail, it lists a short library (P4 S2 measured 1 of 143 series). So
 *    "needed" is a fact about the configured folder, not a guess: it lies
 *    outside the app's own storage. The Library tab's banner and the Settings
 *    card show it; nothing opens the system page by itself any more (S2 did,
 *    once per Activity).
 *  - NOTIFICATIONS (API 33+ runtime permission; earlier, the user's switch in
 *    system settings): without it RunService still runs but shows nothing, so
 *    there is no Stop button outside the app. Asked once by itself, when the
 *    first download starts with the app in front ([askForFirstDownload]); after
 *    that only from Settings. Once Android stops showing its prompt (two
 *    refusals), a request opens the app's notification settings instead.
 *
 * Requests need an Activity: [WebUiActivity] registers the result launchers
 * in onCreate (so a recreated Activity still receives a result) and calls
 * [returned] when the user comes back; the pending replies live here, not in
 * the Activity. A change from anywhere (the user flipped it in system settings
 * while away, the library folder changed) reaches the page through [push],
 * called from WebUiActivity.onStart, after a request and after a settings save.
 *
 * Main thread, except [state] (any thread).
 */
object HostPermissions {
    private const val TAG = "AioWeb"
    private const val PREFS = "aio_web"
    private const val ASKED_NOTIFICATIONS = "askedNotifications"

    private val pending = mutableListOf<Reply>()
    private var lastPushed: String? = null

    /** getPermissions' answer. Any thread. */
    fun state(context: Context): JSONObject = JSONObject()
        .put("storage", JSONObject().put("needed", storageNeeded(context)).put("granted", storageGranted(context)))
        .put("notifications", JSONObject().put("granted", notificationsGranted(context)))

    fun storageGranted(context: Context): Boolean =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) Environment.isExternalStorageManager()
        else context.checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED

    /** The configured library folder lies outside the app's own storage. */
    fun storageNeeded(context: Context): Boolean {
        val configured = CoreHost.library?.configured ?: return false
        return configured.isNotEmpty() && !isAppOwned(context, configured)
    }

    /** Inside this app's internal or app-scoped external storage, where no permission applies. */
    fun isAppOwned(context: Context, path: String): Boolean {
        val own = listOfNotNull(context.filesDir.parentFile, context.getExternalFilesDir(null)?.parentFile)
            .map { it.path.trimEnd('/') + "/" }
        val p = path.trimEnd('/') + "/"
        return own.any { p.startsWith(it) }
    }

    private fun notificationsGranted(context: Context): Boolean =
        NotificationManagerCompat.from(context).areNotificationsEnabled()

    /**
     * The page's requestPermission(name). Main thread. Answers at once when
     * there is nothing to ask, else when the user comes back ([returned]).
     */
    fun request(name: String, reply: Reply) {
        val activity = UiPage.host
        if (activity == null) {
            reply.fail("The app is not in front.")
            return
        }
        val app = activity.applicationContext
        val asked = when (name) {
            "storage" -> !storageGranted(app) && askStorage(activity)
            "notifications" -> !notificationsGranted(app) && askNotifications(activity)
            else -> {
                reply.fail("unknown permission: $name")
                return
            }
        }
        if (asked) pending += reply else reply.ok(state(app))
    }

    private fun askStorage(activity: WebUiActivity): Boolean {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) {
            return activity.askPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE)
        }
        val forApp = Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION, Uri.parse("package:${activity.packageName}"))
        // Some builds have no per-app page; the list page still lets the user find the app.
        return activity.openSystemScreen(forApp) || activity.openSystemScreen(Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION))
    }

    private fun askNotifications(activity: WebUiActivity): Boolean {
        val prefs = activity.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val denied = activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
            // Android shows its prompt until the user refused twice; after that
            // shouldShowRequestPermissionRationale is false again and only the
            // settings page can turn it on. Before the FIRST ask it is false too,
            // which is what the stored flag tells apart.
            val promptLeft = !prefs.getBoolean(ASKED_NOTIFICATIONS, false) ||
                activity.shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)
            if (denied && promptLeft) {
                prefs.edit().putBoolean(ASKED_NOTIFICATIONS, true).apply()
                return activity.askPermission(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
        // Granted permission but notifications switched off, below API 33, or no prompt left.
        val settings = Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
            .putExtra(Settings.EXTRA_APP_PACKAGE, activity.packageName)
        return activity.openSystemScreen(settings)
    }

    /**
     * The first download with the app in front, while notifications were never
     * asked for: ask now, when the reason is on screen. Main thread (RunService).
     */
    fun askForFirstDownload() {
        val activity = UiPage.host ?: return
        if (!activity.isStartedNow || Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (notificationsGranted(activity)) return
        if (activity.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean(ASKED_NOTIFICATIONS, false)) return
        request("notifications", object : Reply {
            override fun ok(value: Any?) = Unit
            override fun fail(message: String) = Unit
        })
    }

    /** The user came back from a prompt or a system page. Main thread. */
    fun returned(context: Context) {
        val app = context.applicationContext
        val now = state(app)
        val waiting = pending.toList()
        pending.clear()
        for (r in waiting) r.ok(now)
        push(app)
    }

    /** Sends the state to the page when it differs from what the page last got. Main thread. */
    fun push(context: Context) {
        val now = state(context.applicationContext).toString()
        if (now == lastPushed) return
        lastPushed = now
        val args = JSONArray().put(JSONObject(now)).toString()
        CoreHost.post {
            try {
                CoreHost.core()?.callAttr("page_event", "permissions-changed", args)
            } catch (e: Throwable) {
                Log.w(TAG, "permissions-changed not sent", e)
            }
        }
    }
}
