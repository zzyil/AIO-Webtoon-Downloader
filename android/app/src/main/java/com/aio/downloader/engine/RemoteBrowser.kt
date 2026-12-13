package com.aio.downloader.engine

import android.content.Context
import android.os.ParcelFileDescriptor
import android.util.Log
import com.aio.downloader.browser.BrowserSession
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException

/**
 * The browser bridge between an engine process and the main process (plan
 * `sync-temp/plans/android-shared-ui.md` §17.4). WebViews exist only in the main
 * process: Android allows one process per WebView data folder, and the solved
 * Cloudflare checks live in its cookie store.
 *
 *   Python (engine) → [BrowserClient] → IBrowser.call ─▶ [BrowserServer] → [BrowserSession] → WebView
 *                          ▲                                   │
 *                          └──────── IBrowserReply.settle ◀────┘
 *
 * A [BrowserServer] belongs to ONE engine process: [ServiceLauncher] makes it
 * with the bind and closes it when that process is gone, whatever ended it. Two
 * jobs therefore never share a page, and a killed job leaves none behind.
 */
class BrowserServer(app: Context, label: String) : IBrowser.Stub() {
    private val cache = app.cacheDir
    private val session = BrowserSession(app, label)

    // A thread per call in flight: a call blocks for as long as its page takes.
    private val calls = Executors.newCachedThreadPool { Thread(it, "browser-$label").apply { isDaemon = true } }

    /** The engine is about to get its job. A download may ask the user more ([BrowserSession.mayAsk]). */
    fun jobStarts(isDownload: Boolean) = session.jobStarts(isDownload)

    override fun call(
        id: Int, profile: String, op: String, args: String?, argsFile: ParcelFileDescriptor?, reply: IBrowserReply,
    ) {
        try {
            calls.execute {
                val answer = runCatching { session.forProfile(profile).invokeOp(op, readText(args, argsFile)) }
                val text = answer.getOrElse { it.message ?: it.javaClass.simpleName }
                // Also fails when the engine died meanwhile; nobody waits then.
                runCatching { sendText(cache, text) { t, f -> reply.settle(id, answer.isSuccess, t, f) } }.onFailure {
                    Log.i(TAG, "browser answer to $op not delivered: $it")
                    // An engine that is alive must not wait forever (the disk was full, say).
                    runCatching { reply.settle(id, false, "the browser's answer could not be sent: $it", null) }
                }
            }
        } catch (e: RejectedExecutionException) { // closed: the engine is gone
            argsFile?.close()
        }
    }

    /**
     * The engine is gone: interrupts its calls, which are all blocking waits (a
     * page load, a script, a person at a bot check), and destroys its WebViews.
     * Returns at once; idempotent.
     */
    fun close() {
        calls.shutdownNow()
        session.close()
    }

    private companion object {
        const val TAG = "AioEngine"
    }
}

/** An engine process's end: a [BrowserClient] over [browser]. [cache] is where long texts pass through. */
fun remoteBrowser(browser: IBrowser, cache: File): BrowserClient {
    lateinit var client: BrowserClient
    val reply = object : IBrowserReply.Stub() {
        override fun settle(id: Int, ok: Boolean, text: String?, textFile: ParcelFileDescriptor?) {
            val read = runCatching { readText(text, textFile) }
            client.settle(id, ok && read.isSuccess, read.getOrElse { "the browser's answer could not be read: $it" })
        }
    }
    client = BrowserClient { id, profile, op, args ->
        sendText(cache, args) { t, f -> browser.call(id, profile, op, t, f, reply) }
    }
    return client
}

/**
 * Longest text (UTF-16 units) sent inside the transaction. All transactions in
 * flight of a process share 1 MB, oneway ones half of it, and one MangaFire
 * chapter list is ~116,000 characters (plan §17.11).
 */
private const val INLINE_CHARS = 32 * 1024

/**
 * Hands [text] to [send] inline, or as a file that is already deleted (only the
 * descriptor keeps it). A file and not a pipe: it is complete before it is
 * sent, so no thread has to feed it while the other side reads, and a sender
 * that dies cannot leave half an answer that looks whole.
 */
private fun sendText(dir: File, text: String, send: (String?, ParcelFileDescriptor?) -> Unit) {
    if (text.length <= INLINE_CHARS) return send(text, null)
    val file = File.createTempFile("browser", ".tmp", dir)
    val fd = try {
        file.writeText(text)
        ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY)
    } finally {
        file.delete()
    }
    fd.use { send(null, it) } // the transaction carries a duplicate
}

private fun readText(text: String?, file: ParcelFileDescriptor?): String =
    if (file == null) text.orEmpty()
    else ParcelFileDescriptor.AutoCloseInputStream(file).use { it.readBytes().toString(Charsets.UTF_8) }
