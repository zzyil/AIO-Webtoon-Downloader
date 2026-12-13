package com.aio.downloader.web

import android.content.Context
import android.util.Log
import com.aio.downloader.core.AppUpdater
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.launch
import org.json.JSONArray
import org.json.JSONObject
import java.time.Instant
import java.util.concurrent.atomic.AtomicBoolean

/**
 * App self-update for the page (plan §16.8): [AppUpdater] (feed, maturity
 * delay, Wi-Fi gate, verified download, install notification) driven by the
 * shared settings, and its status mapped onto electron/updater.js's shape so the
 * Settings tab's App Updates card renders it (SettingsTab.jsx renderAppUpdates,
 * which words the Android differences by the `appUpdatePrompt` capability).
 *
 * Settings: `appAutoUpdate` as the core resolves it (absent means ON, D-5) and
 * `appUpdateDelayDays` (0..60, default 5 like updater.js), read by [CoreHost]
 * on its dispatcher at boot and after every save and handed in here, so this
 * file never calls Python.
 *
 * Status shape: updater.js's {supported, reason, enabled, state, currentVersion,
 * latestVersion, percent, eligibleAt, error}, states lower-case and hyphenated
 * as there ("up-to-date", "no-feed"), plus Android's own: state "awaiting-wifi"
 * and `needsInstallPermission`. Every change goes to the page as
 * app-update-status (the outbox keeps only the newest while the page is hidden).
 */
object HostUpdates {
    private const val TAG = "AioWeb"
    private const val DEFAULT_DELAY_DAYS = 5 // updater.js DEFAULT_DELAY_DAYS

    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.Default)
    private val started = AtomicBoolean(false)

    /** From [CoreHost] (dispatcher) with the core's resolved settings, at boot and after each save. */
    fun applySettings(context: Context, settings: JSONObject) {
        val app = context.applicationContext
        val enabled = settings.optBoolean("appAutoUpdate", true)
        val delay = settings.optInt("appUpdateDelayDays", DEFAULT_DELAY_DAYS)
        AppUpdater.applySettings(app, enabled, delay)
        if (!started.compareAndSet(false, true)) return
        AppUpdater.start(app)
        scope.launch {
            AppUpdater.status.collect { push(statusJson(it)) }
        }
    }

    private fun push(status: JSONObject) {
        val args = JSONArray().put(status).toString()
        CoreHost.post {
            try {
                CoreHost.core()?.callAttr("page_event", "app-update-status", args)
            } catch (e: Throwable) {
                Log.w(TAG, "app-update-status not sent", e)
            }
        }
    }

    fun status(): JSONObject = statusJson(AppUpdater.status.value)

    /** Settings "Check now": updater.js checkNow's answer. */
    fun checkNow(context: Context): JSONObject {
        val s = AppUpdater.status.value
        if (!s.supported) return JSONObject().put("ok", false).put("reason", s.reason)
        if (!s.enabled) return JSONObject().put("ok", false).put("reason", "Enable automatic updates first.")
        AppUpdater.checkNow(context)
        return JSONObject().put("ok", true)
    }

    /**
     * The card's one action button: the next step only the user can take.
     * A downloaded update → the system install prompt (or, when installs from
     * this app are not allowed yet, the setting that allows them); an update
     * waiting for Wi-Fi → download it now. Main thread (starts an Activity).
     */
    fun applyNow(context: Context): JSONObject {
        val s = AppUpdater.status.value
        return when (s.state) {
            AppUpdater.State.DOWNLOADED -> when {
                AppUpdater.installNow(context) -> JSONObject().put("ok", true)
                AppUpdater.status.value.needsInstallPermission -> {
                    AppUpdater.openInstallPermissionSettings(context)
                    JSONObject().put("ok", false)
                        .put("reason", "Allow this app to install updates, then tap Install again.")
                }
                else -> JSONObject().put("ok", false).put("reason", "The downloaded update could not be opened.")
            }
            AppUpdater.State.AWAITING_WIFI -> {
                AppUpdater.downloadNow(context)
                JSONObject().put("ok", true)
            }
            else -> JSONObject().put("ok", false).put("reason", "No downloaded update to apply.")
        }
    }

    private fun statusJson(s: AppUpdater.UpdateStatus): JSONObject = JSONObject()
        .put("supported", s.supported)
        .put("reason", s.reason ?: JSONObject.NULL)
        .put("enabled", s.enabled)
        .put("state", s.state.name.lowercase().replace('_', '-'))
        .put("currentVersion", s.currentVersion)
        .put("latestVersion", s.latestVersion ?: JSONObject.NULL)
        .put("percent", s.percent ?: JSONObject.NULL)
        .put("eligibleAt", s.eligibleAtMillis?.let { Instant.ofEpochMilli(it).toString() } ?: JSONObject.NULL)
        .put("error", s.error ?: JSONObject.NULL)
        .put("needsInstallPermission", s.needsInstallPermission)
}
