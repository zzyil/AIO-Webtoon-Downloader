package com.aio.downloader.web

import android.content.ActivityNotFoundException
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Environment
import android.provider.DocumentsContract
import android.provider.OpenableColumns
import android.util.Log
import androidx.core.content.FileProvider
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.util.concurrent.Executors

/**
 * The page's file and link channels on Android (plan §16.6, §16.8): the
 * library folder picker, the file picker, opening a library file in another
 * app, opening a web link in the browser. [UiBridge] calls in on its
 * dispatcher; anything that needs an Activity hops to the main thread and
 * uses [UiPage.host]. A picker keeps its [Reply] here until the user returns
 * ([folderPicked] / [documentPicked], from [WebUiActivity]'s launchers, which
 * are registered in onCreate so a recreated Activity still gets the result).
 * A second pick while one is open answers the first with null (cancelled).
 */
object HostFiles {
    private const val TAG = "AioWeb"
    private const val PICKED_DIR = "picked"

    /** Copies a picked document off the main thread and off the dispatcher. */
    private val copyWork = Executors.newSingleThreadExecutor { Thread(it, "aio-host-files") }

    private var folderReply: Reply? = null // main thread
    private var documentReply: Reply? = null // main thread

    // ── library folder (contract pickLibraryFolder) ──

    /** Main thread. */
    fun pickLibraryFolder(reply: Reply) {
        val activity = UiPage.host ?: return reply.fail("The app is not in front.")
        folderReply?.ok(null)
        folderReply = reply
        if (!activity.pickFolder()) {
            folderReply = null
            reply.ok(JSONObject().put("ok", false).put("error", "This device has no folder picker."))
        }
    }

    /** The picker returned (null = cancelled). Main thread. */
    fun folderPicked(context: Context, uri: Uri?) {
        val reply = folderReply ?: return
        folderReply = null
        if (uri == null) return reply.ok(null)
        val path = treePath(uri)
            ?: return reply.ok(
                JSONObject().put("ok", false).put(
                    "error",
                    "Choose a folder on this device's own storage or SD card; the app reads the library " +
                        "by its path, which cloud and app folders do not have.",
                ),
            )
        val app = context.applicationContext
        // A shared folder without all-files access: Android would show a probe
        // only this app's own files there, so a series count would be wrong.
        // Say so instead of probing; the grant comes first.
        if (!HostPermissions.isAppOwned(app, path) && !HostPermissions.storageGranted(app)) {
            return reply.ok(JSONObject().put("ok", true).put("path", path).put("needsAccess", true))
        }
        CoreHost.post {
            val core = CoreHost.core() ?: return@post reply.fail("app core unavailable")
            val verdict = JSONObject(core.callAttr("probe_library", path).toString())
            if (verdict.optBoolean("ok")) verdict.put("needsAccess", false)
            reply.ok(verdict)
        }
    }

    /**
     * A tree URI from the system picker → the folder's filesystem path, or null
     * when it has none. The external-storage provider's document ids are
     * "<volume>:<relative path>": "primary" is the device's own shared storage,
     * anything else a removable volume mounted at /storage/<uuid>. The
     * Downloads provider hands out "raw:<absolute path>" for real folders.
     * Every other provider (cloud drives, "msf:" media ids) has no path, and
     * Python reads the library by path (the manifest's MANAGE_EXTERNAL_STORAGE
     * comment says why SAF URIs cannot serve it).
     */
    fun treePath(uri: Uri): String? {
        val id = try {
            DocumentsContract.getTreeDocumentId(uri)
        } catch (e: IllegalArgumentException) {
            return null
        }
        return when (uri.authority) {
            "com.android.externalstorage.documents" -> {
                val volume = id.substringBefore(':', "")
                val rel = id.substringAfter(':', "").trim('/')
                if (volume.isEmpty()) return null
                val base = if (volume == "primary") Environment.getExternalStorageDirectory().path else "/storage/$volume"
                if (rel.isEmpty()) base else "$base/$rel"
            }
            "com.android.providers.downloads.documents" ->
                id.takeIf { it.startsWith("raw:/") }?.removePrefix("raw:")
            else -> null
        }
    }

    // ── one file (contract pickFile) ──

    /**
     * Main thread. filters: [{name, extensions}] as desktop's dialog takes them;
     * Android filters by MIME type, so image-only extensions become the image wildcard type and
     * anything else every type.
     */
    fun pickFile(filters: JSONArray?, reply: Reply) {
        val activity = UiPage.host ?: return reply.fail("The app is not in front.")
        documentReply?.ok(null)
        documentReply = reply
        if (!activity.pickDocument(mimeTypes(filters))) {
            documentReply = null
            reply.ok(null)
        }
    }

    private val IMAGE_EXTS = setOf("jpg", "jpeg", "png", "webp", "gif", "bmp", "avif")

    private fun mimeTypes(filters: JSONArray?): Array<String> {
        val exts = mutableSetOf<String>()
        for (i in 0 until (filters?.length() ?: 0)) {
            val list = filters?.optJSONObject(i)?.optJSONArray("extensions") ?: continue
            for (j in 0 until list.length()) exts += list.optString(j).lowercase()
        }
        return if (exts.isNotEmpty() && exts.all { it in IMAGE_EXTS }) arrayOf("image/*") else arrayOf("*/*")
    }

    /**
     * The picker returned. Main thread. The pick is a content:// document; the
     * core opens files by path (ops.py checks os.path.isfile on a cover), so it
     * is copied into `cache/picked/`, which holds only the latest pick.
     */
    fun documentPicked(context: Context, uri: Uri?) {
        val reply = documentReply ?: return
        documentReply = null
        if (uri == null) return reply.ok(null)
        val app = context.applicationContext
        copyWork.execute {
            try {
                val dir = File(app.cacheDir, PICKED_DIR)
                dir.listFiles()?.forEach { it.delete() }
                dir.mkdirs()
                val out = File(dir, safeName(displayName(app, uri)))
                (app.contentResolver.openInputStream(uri) ?: throw IllegalStateException("the file cannot be read"))
                    .use { input -> out.outputStream().use { input.copyTo(it) } }
                reply.ok(out.absolutePath)
            } catch (e: Exception) {
                Log.w(TAG, "picked file not copied", e)
                reply.fail("The chosen file could not be read: ${e.message ?: e.javaClass.simpleName}")
            }
        }
    }

    private fun displayName(context: Context, uri: Uri): String {
        context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use { c ->
            if (c.moveToFirst()) c.getString(0)?.let { if (it.isNotBlank()) return it }
        }
        return uri.lastPathSegment?.substringAfterLast('/') ?: "picked"
    }

    /**
     * A display name as one safe file name (no separators, no dot-only names),
     * at most [MAX_NAME_BYTES] UTF-8 bytes with its extension kept: file systems
     * cap a name at 255 BYTES, and 120 CJK characters are 360 of them (the copy
     * then failed as "could not be read"). The extension is what the cover
     * reader goes by.
     */
    private fun safeName(name: String): String {
        val cleaned = name.replace(Regex("[/\\\\\\u0000]"), "_").trim()
        if (cleaned.isEmpty() || cleaned.all { it == '.' }) return "picked"
        val dot = cleaned.lastIndexOf('.')
        val ext = if (dot > 0 && cleaned.length - dot <= 10) cleaned.substring(dot) else ""
        val base = cleaned.substring(0, cleaned.length - ext.length)
        val room = MAX_NAME_BYTES - ext.toByteArray(Charsets.UTF_8).size
        val sb = StringBuilder()
        var used = 0
        var i = 0
        while (i < base.length) {
            val cp = base.codePointAt(i)
            val n = String(Character.toChars(cp)).toByteArray(Charsets.UTF_8).size
            if (used + n > room) break
            sb.appendCodePoint(cp)
            used += n
            i += Character.charCount(cp)
        }
        return (sb.toString().ifEmpty { "picked" }) + ext
    }

    private const val MAX_NAME_BYTES = 200

    // ── open a library file (contract openFile) ──

    /**
     * Main thread. {ok} or {ok:false, error}. Only files inside the library
     * folder: this is the last step before a file is handed to ANOTHER app,
     * and res/xml/file_paths.xml cannot be narrowed per request (its comment
     * explains the root-path). A chapter FOLDER (image-only series) opens its
     * first page: Android has no "view a folder"
     * intent, and page 1 is how the user checks the chapter downloaded.
     */
    fun openFile(path: String, reply: Reply) {
        val activity = UiPage.host ?: return reply.fail("The app is not in front.")
        val root = CoreHost.library?.root ?: return reply.ok(failure("The library folder is not known yet."))
        val asked = File(path)
        val target = if (asked.isDirectory) firstPage(asked) else asked
        if (target == null) return reply.ok(failure("${asked.name.replace('_', ' ')} has no image pages in it."))
        if (!target.isFile) return reply.ok(failure("That file is no longer on disk."))
        val inside = try {
            target.canonicalPath.startsWith(File(root).canonicalPath.trimEnd('/') + "/")
        } catch (e: Exception) {
            false
        }
        if (!inside) return reply.ok(failure("That file is outside the library folder, so it can't be opened from here."))
        val uri = try {
            FileProvider.getUriForFile(activity, "${activity.packageName}.files", target)
        } catch (e: IllegalArgumentException) {
            return reply.ok(failure("${target.parent} is not somewhere this app can hand files to other apps."))
        }
        val view = Intent(Intent.ACTION_VIEW)
            .setDataAndType(uri, mimeOf(target.extension))
            .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        try {
            activity.startActivity(Intent.createChooser(view, if (asked.isDirectory) "Open first page" else "Open with"))
            reply.ok(JSONObject().put("ok", true))
        } catch (e: ActivityNotFoundException) {
            reply.ok(failure("No app on this device can open a .${target.extension} file."))
        }
    }

    private fun failure(message: String) = JSONObject().put("ok", false).put("error", message)

    private fun mimeOf(ext: String): String = when (ext.lowercase()) {
        // The registered CBZ type; many readers only list application/zip or a
        // wildcard, which is why the chooser is always offered.
        "cbz" -> "application/vnd.comicbook+zip"
        "epub" -> "application/epub+zip"
        "pdf" -> "application/pdf"
        "jpg", "jpeg" -> "image/jpeg"
        "png" -> "image/png"
        "webp" -> "image/webp"
        "gif" -> "image/gif"
        "avif" -> "image/avif"
        else -> "*/*"
    }

    /** A chapter folder's first image, natural order ("2.jpg" before "10.jpg"). */
    private fun firstPage(dir: File): File? =
        dir.listFiles { f -> f.isFile && f.extension.lowercase() in IMAGE_EXTS }
            ?.minWithOrNull(compareBy<File, String>(NaturalOrder) { it.name })

    private object NaturalOrder : Comparator<String> {
        private val chunk = Regex("\\d+|\\D+")
        override fun compare(a: String, b: String): Int {
            val x = chunk.findAll(a.lowercase()).map { it.value }.toList()
            val y = chunk.findAll(b.lowercase()).map { it.value }.toList()
            for (i in 0 until minOf(x.size, y.size)) {
                val p = x[i]
                val q = y[i]
                val c = if (p[0].isDigit() && q[0].isDigit()) {
                    p.trimStart('0').length.compareTo(q.trimStart('0').length).takeIf { it != 0 }
                        ?: p.trimStart('0').compareTo(q.trimStart('0'))
                } else {
                    p.compareTo(q)
                }
                if (c != 0) return c
            }
            return x.size.compareTo(y.size)
        }
    }

    // ── web links (contract openExternal; UiPage's navigation guard) ──

    /** Main thread. Only http(s), only to another app (the browser): {ok} or {ok:false, error}. */
    fun openExternal(url: String, context: Context? = UiPage.host): JSONObject {
        val uri = Uri.parse(url)
        if (uri.scheme != "http" && uri.scheme != "https" || uri.host.isNullOrEmpty()) {
            return failure("Only web links open in the browser.")
        }
        val ctx = context ?: return failure("The app is not in front.")
        return try {
            ctx.startActivity(Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE))
            JSONObject().put("ok", true)
        } catch (e: ActivityNotFoundException) {
            failure("No browser is installed.")
        }
    }
}
