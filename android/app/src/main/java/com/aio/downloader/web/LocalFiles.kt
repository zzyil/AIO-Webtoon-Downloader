package com.aio.downloader.web

import android.content.Context
import android.webkit.WebResourceResponse
import androidx.webkit.WebViewAssetLoader
import java.io.ByteArrayInputStream
import java.io.File
import java.io.FileInputStream
import java.io.IOException

/**
 * What the UI WebView may load from https://appassets.androidplatform.net
 * (plan §16.6). Two path handlers for [WebViewAssetLoader]:
 *
 *  - [Contract.UI_PATH]: the renderer build, read-only from the APK's
 *    `assets/ui/` (written there by Gradle's buildWebUi<Variant>). Only that
 *    folder: the APK's other assets (the Python sources) are not served.
 *  - [Contract.LOCALFILE_PATH]: images on this device, for covers. The page
 *    builds the URL with the transport's `fileUrl` (android-transport.js; the
 *    renderer goes through src/lib/fileUrl.js). Served only when the file's
 *    REAL path is inside the library folder or the core's cover cache, and
 *    only image types: a path with ".." or a symlink
 *    cannot reach anything else, and nothing here can return a download, a
 *    settings file or a database.
 *
 * A miss answers 404/403 here instead of returning null, and a catch-all
 * answers every other path on the host: null would let the WebView try the
 * network for a host that does not exist (a DNS lookup and a console error
 * per request; measured with /favicon.ico).
 * Both handlers run on WebView IO threads.
 */
object LocalFiles {
    private val IMAGE_TYPES = mapOf(
        "jpg" to "image/jpeg", "jpeg" to "image/jpeg", "png" to "image/png", "webp" to "image/webp",
        "gif" to "image/gif", "avif" to "image/avif", "bmp" to "image/bmp",
    )
    private val UI_TYPES = IMAGE_TYPES + mapOf(
        "html" to "text/html", "js" to "text/javascript", "mjs" to "text/javascript", "css" to "text/css",
        "json" to "application/json", "map" to "application/json", "svg" to "image/svg+xml",
        "ico" to "image/x-icon", "woff" to "font/woff", "woff2" to "font/woff2", "ttf" to "font/ttf",
        "txt" to "text/plain", "wasm" to "application/wasm",
    )
    private val TEXT_TYPES = setOf("text/html", "text/javascript", "text/css", "application/json", "text/plain", "image/svg+xml")

    fun assetLoader(context: Context): WebViewAssetLoader {
        val app = context.applicationContext
        return WebViewAssetLoader.Builder()
            .setDomain(Contract.ASSET_HOST)
            .addPathHandler(Contract.UI_PATH, UiHandler(app))
            .addPathHandler(Contract.LOCALFILE_PATH, FileHandler())
            // Last, so the two above win: anything else on this host (the
            // WebView's own /favicon.ico request, a mistyped path) ends here.
            .addPathHandler("/", WebViewAssetLoader.PathHandler { status(404, "Not Found") })
            .build()
    }

    private fun ext(name: String): String = name.substringAfterLast('.', "").lowercase()

    private fun status(code: Int, reason: String): WebResourceResponse =
        WebResourceResponse("text/plain", "utf-8", code, reason, emptyMap(), ByteArrayInputStream(ByteArray(0)))

    private class UiHandler(private val app: Context) : WebViewAssetLoader.PathHandler {
        override fun handle(path: String): WebResourceResponse {
            val rel = path.ifEmpty { "index.html" }
            // The asset manager does not normalize; refuse rather than reason about it.
            if (rel.split('/').any { it == ".." }) return status(403, "Forbidden")
            val type = UI_TYPES[ext(rel)] ?: "application/octet-stream"
            return try {
                WebResourceResponse(type, if (type in TEXT_TYPES) "utf-8" else null, app.assets.open("ui/$rel"))
            } catch (e: IOException) {
                status(404, "Not Found")
            }
        }
    }

    private class FileHandler : WebViewAssetLoader.PathHandler {
        override fun handle(path: String): WebResourceResponse {
            val type = IMAGE_TYPES[ext(path)] ?: return status(403, "Forbidden")
            return try {
                // fileUrl dropped the leading "/"; the loader already percent-decoded.
                val file = File("/$path").canonicalFile
                // The type of the REAL file too: a link named x.jpg must not serve what it points at.
                if (!file.isFile || ext(file.name) !in IMAGE_TYPES || !allowed(file)) return status(403, "Forbidden")
                val response = WebResourceResponse(type, null, FileInputStream(file))
                // A cover file is replaced in place when the user edits it (same path, new bytes).
                response.responseHeaders = mapOf("Cache-Control" to "no-cache")
                response
            } catch (e: IOException) {
                status(404, "Not Found")
            } catch (e: SecurityException) {
                status(403, "Forbidden")
            }
        }

        private fun allowed(file: File): Boolean {
            val lib = CoreHost.library
            // Nothing else the page shows is a local file: the cover picker's copy
            // (HostFiles, cache/picked) is only named in the metadata dialog. The
            // search covers are the engine's own Cloudflare-fetched copies
            // (lib/fileUrl.js coverUrl maps their `localfile://` URLs here).
            val roots = listOfNotNull(
                lib?.root?.let(::File),
                lib?.thumbCache?.let(::File),
                lib?.searchCovers?.takeIf { it.isNotEmpty() }?.let(::File),
            )
            val target = file.path
            return roots.any { root ->
                val r = try {
                    root.canonicalPath
                } catch (e: IOException) {
                    return@any false
                }
                target.startsWith(r.trimEnd('/') + "/")
            }
        }
    }
}
