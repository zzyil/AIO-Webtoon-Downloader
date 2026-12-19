package com.aio.downloader.web

import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.res.Configuration
import android.os.Bundle
import android.util.Log
import android.view.Gravity
import android.view.ViewGroup
import android.widget.FrameLayout
import android.widget.TextView
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.enableEdgeToEdge
import androidx.activity.result.contract.ActivityResultContracts
import androidx.core.view.ViewCompat
import androidx.core.view.WindowInsetsCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import com.aio.downloader.core.AppUpdater

/**
 * The app's launcher: the desktop's React renderer in a WebView, talking to the
 * in-process core (plan `sync-temp/plans/android-shared-ui.md` §16).
 *
 * The Activity is only the window: insets, visibility (which drives the core's
 * event queue and ends its boot hold, [CoreHost.activityStarted]) and the
 * system screens the page's channels need (pickers, permission prompts,
 * system settings pages: the launchers below, whose results go to
 * [HostFiles] / [HostPermissions]). The WebView and its page belong to [UiPage] and
 * survive this Activity being recreated; the transport is [UiBridge]; what the
 * page may load is [LocalFiles]; the core is [CoreHost].
 *
 * configChanges in the manifest avoid a recreation for the common changes
 * (rotation, keyboard, plain dark mode); [UiPage] covers the ones it cannot.
 */
class WebUiActivity : ComponentActivity() {

    private lateinit var root: FrameLayout
    private var supported = false

    // Registered at construction (before onCreate, as the result API requires),
    // so an Activity recreated while a system screen was open still receives
    // its result. The replies wait in HostFiles / HostPermissions, not here.
    private val folderLauncher = registerForActivityResult(ActivityResultContracts.OpenDocumentTree()) {
        HostFiles.folderPicked(this, it)
    }
    private val documentLauncher = registerForActivityResult(ActivityResultContracts.OpenDocument()) {
        HostFiles.documentPicked(this, it)
    }
    private val permissionLauncher = registerForActivityResult(ActivityResultContracts.RequestPermission()) {
        HostPermissions.returned(this)
    }
    private val systemScreenLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) {
        HostPermissions.returned(this)
    }

    /** Whether the Activity is between onStart and onStop; read by [UiBridge] on the dispatcher. */
    @Volatile
    var isStartedNow = false
        private set

    override fun onCreate(savedInstanceState: Bundle?) {
        enableEdgeToEdge()
        super.onCreate(savedInstanceState)
        CoreHost.start(this) // normally already running (AioApplication); idempotent
        root = FrameLayout(this)
        // Edge-to-edge is enforced from Android 15: keep the page clear of the
        // system bars, the cutout and the keyboard.
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(
                WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout() or
                    WindowInsetsCompat.Type.ime(),
            )
            v.setPadding(bars.left, bars.top, bars.right, bars.bottom)
            WindowInsetsCompat.CONSUMED
        }
        setContentView(root)

        val missing = REQUIRED_FEATURES.filterNot { WebViewFeature.isFeatureSupported(it) }
        if (missing.isNotEmpty()) {
            // Never a blank screen: say what is wrong and what fixes it.
            val provider = WebViewCompat.getCurrentWebViewPackage(this)?.versionName ?: "unknown"
            showMessage(
                "This app needs a newer Android System WebView.\n\n" +
                    "Installed: $provider (missing: ${missing.joinToString()}).\n" +
                    "Update \"Android System WebView\" in the Play Store, then reopen the app.",
            )
            return
        }
        supported = true
        UiPage.attach(this, root)
        // Back belongs to the page first (its dialogs, sub-pages and tab trail:
        // UI-source/src/lib/backStack.js); only when it has nothing to go back
        // to does the app go to the background. moveTaskToBack, not finish():
        // finishing would end the page (UiPage.detach) and rebuild it on the
        // next launch, losing the tab, the form and the scroll position.
        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                UiPage.back { handled -> if (!handled) moveTaskToBack(true) }
            }
        })
    }

    override fun onStart() {
        super.onStart()
        isStartedNow = true
        // Not on the "update WebView" screen: starting ends the core's boot
        // hold, and a restored queue must not download with no UI to manage it.
        if (supported) CoreHost.activityStarted()
        // No page: its renderer died while we were away. Another host: a second
        // instance of this Activity (an outside start while a dialog Activity
        // was on top defeats singleTop) borrowed the view; take it back.
        if (supported && (!UiPage.hasPage() || UiPage.host !== this)) UiPage.attach(this, root)
        // The user may have changed a permission in system settings while away
        // (notifications, and "install unknown apps" for the update hint).
        HostPermissions.push(this)
        AppUpdater.refreshInstallPermission(this)
    }

    override fun onStop() {
        isStartedNow = false
        // Only the instance that shows the page hides it: a second instance
        // stopping AFTER the first came back must not mark the page hidden.
        val showing = UiPage.host
        if (supported && (showing == null || showing === this)) CoreHost.activityStopped()
        super.onStop()
    }

    override fun onDestroy() {
        // Kept only when another Activity instance follows at once.
        UiPage.detach(this, keepPage = isChangingConfigurations)
        super.onDestroy()
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        UiPage.themeMayHaveChanged(newConfig)
    }

    private fun showMessage(text: String) {
        root.removeAllViews()
        root.addView(
            TextView(this).apply {
                this.text = text
                textSize = 16f
                gravity = Gravity.CENTER
                setPadding(48, 48, 48, 48)
            },
            FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT),
        )
    }

    // ── system screens for the page's channels (main thread) ──
    // Each returns false when the device has nothing that handles the request.

    fun pickFolder(): Boolean = launch { folderLauncher.launch(null) }

    fun pickDocument(mimeTypes: Array<String>): Boolean = launch { documentLauncher.launch(mimeTypes) }

    fun askPermission(permission: String): Boolean = launch { permissionLauncher.launch(permission) }

    fun openSystemScreen(intent: Intent): Boolean = launch { systemScreenLauncher.launch(intent) }

    private inline fun launch(block: () -> Unit): Boolean = try {
        block()
        true
    } catch (e: ActivityNotFoundException) {
        Log.w("AioWeb", "no activity for a system screen", e)
        false
    }

    private companion object {
        val REQUIRED_FEATURES = listOf(WebViewFeature.WEB_MESSAGE_LISTENER, WebViewFeature.DOCUMENT_START_SCRIPT)
    }
}
