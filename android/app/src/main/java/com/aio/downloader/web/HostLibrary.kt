package com.aio.downloader.web

import android.graphics.Bitmap
import android.graphics.Color
import android.graphics.pdf.PdfRenderer
import android.icu.text.Collator
import android.icu.text.RuleBasedCollator
import android.os.ParcelFileDescriptor
import android.os.Process
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import kotlin.math.max
import kotlin.math.roundToInt

/**
 * The two things the core's library scan asks the host for (contract
 * HOST_METHODS with served_by="host"). Android twin of
 * `UI-source/electron/core/library-host.js`; same params, same results.
 *
 *  - host.collate: dense ranks under the platform collator. The core sorts by
 *    them (aio_core/library/scan.py), and the order decides a series' primary
 *    folder, so it must equal the desktop's `Intl.Collator(undefined, options)`.
 *    S0 R6 measured android.icu rank-identical to Electron's V8 on 3,559 strings
 *    with exactly the option mapping below (plan §16.12).
 *  - host.pdfThumb: page 1 of a PDF as a 180 px wide JPEG (desktop: mupdf).
 *
 * Called by [CoreHost.Port.hostRequest] on its worker threads, never on main.
 */
object HostLibrary : HostMethods {
    private const val THUMB_WIDTH = 180
    private const val JPEG_QUALITY = 75

    /** Intl.Collator option keys this mapping understands; another one must fail, not be ignored. */
    private val KNOWN_OPTIONS = setOf("numeric", "sensitivity")

    override fun collate(params: JSONObject, reply: Reply) {
        val groups = params.getJSONArray("groups")
        val out = JSONArray()
        for (g in 0 until groups.length()) {
            val group = groups.getJSONObject(g)
            val arr = group.optJSONArray("strings") ?: JSONArray()
            val strings = List(arr.length()) { arr.get(it).toString() }
            out.put(JSONArray(rankGroup(group.optJSONObject("options") ?: JSONObject(), strings)))
        }
        reply.ok(out)
    }

    /**
     * library-host.js rankGroup: sort the distinct strings with the collator,
     * then number them, giving collator-equal neighbours the same rank.
     */
    fun rankGroup(options: JSONObject, strings: List<String>): List<Int> {
        val unknown = options.keys().asSequence().filter { it !in KNOWN_OPTIONS }.toList()
        require(unknown.isEmpty()) { "host.collate: unsupported collator option(s) $unknown" }
        val c = Collator.getInstance() as RuleBasedCollator
        c.numericCollation = options.optBoolean("numeric", false)
        // Intl "sensitivity" → ICU strength (ECMA-402 §10.3; "variant" is the default for sorting).
        when (val s = options.optString("sensitivity", "variant")) {
            "base" -> c.strength = Collator.PRIMARY
            "accent" -> c.strength = Collator.SECONDARY
            "case" -> {
                c.strength = Collator.PRIMARY
                c.isCaseLevel = true
            }
            "variant" -> c.strength = Collator.TERTIARY
            else -> throw IllegalArgumentException("host.collate: unknown sensitivity $s")
        }
        val uniq = strings.distinct().sortedWith { a, b -> c.compare(a, b) }
        val rank = HashMap<String, Int>(uniq.size * 2)
        var r = -1
        for (k in uniq.indices) {
            if (k == 0 || c.compare(uniq[k - 1], uniq[k]) != 0) r++
            rank[uniq[k]] = r
        }
        return strings.map { rank.getValue(it) }
    }

    override fun pdfThumb(params: JSONObject, reply: Reply) {
        val pdf = File(params.getString("pdfPath"))
        val out = File(params.getString("outPath"))
        if (out.exists()) {
            reply.ok(JSONObject().put("ok", true).put("existed", true))
            return
        }
        // PdfRenderer owns the descriptor once constructed and closes it with
        // itself; only a constructor failure (not a PDF, password) leaves it to us.
        val fd = ParcelFileDescriptor.open(pdf, ParcelFileDescriptor.MODE_READ_ONLY)
        val renderer = try {
            PdfRenderer(fd)
        } catch (e: Throwable) {
            fd.close()
            throw e
        }
        renderer.use {
            if (it.pageCount < 1) throw IllegalStateException("the PDF has no pages")
            it.openPage(0).use { page ->
                val height = max(1, (page.height * (THUMB_WIDTH.toFloat() / page.width)).roundToInt())
                val bitmap = Bitmap.createBitmap(THUMB_WIDTH, height, Bitmap.Config.ARGB_8888)
                try {
                    // A PDF page has no background of its own; JPEG has no alpha.
                    bitmap.eraseColor(Color.WHITE)
                    page.render(bitmap, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY)
                    // Temp name then rename, so a scan never shows a half-written cover.
                    val tmp = File(out.path + ".${Process.myPid()}.tmp")
                    out.parentFile?.mkdirs()
                    try {
                        FileOutputStream(tmp).use { os ->
                            check(bitmap.compress(Bitmap.CompressFormat.JPEG, JPEG_QUALITY, os)) { "JPEG encode failed" }
                        }
                        check(tmp.renameTo(out)) { "could not write ${out.path}" }
                    } finally {
                        tmp.delete() // a no-op after the rename; removes a half-written file otherwise
                    }
                } finally {
                    bitmap.recycle()
                }
            }
        }
        reply.ok(JSONObject().put("ok", true))
    }
}
