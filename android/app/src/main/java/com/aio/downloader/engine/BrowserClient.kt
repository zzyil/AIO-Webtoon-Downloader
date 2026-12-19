package com.aio.downloader.engine

import com.aio.downloader.browser.BrowserProfile
import org.json.JSONArray
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutionException
import java.util.concurrent.atomic.AtomicInteger

/**
 * The browser inside an engine process: what `aio_android.set_browser_bridge`
 * gets there instead of `WebViewBridge`. Each method sends its call and blocks
 * the Python thread until the answer. The transport is [send] (RemoteBrowser.kt,
 * over binder), so `BrowserClientTest` covers this file without Android.
 *
 * No timeout here. The main process bounds every operation itself and answers
 * each call once; if it dies, this process ends with it (EngineService). A
 * second clock here could only fire first and turn a slow answer into a false
 * error.
 */
class BrowserClient(private val send: (id: Int, profile: String, op: String, args: String) -> Unit) {
    private val ids = AtomicInteger()
    private val waiting = ConcurrentHashMap<Int, CompletableFuture<String>>()

    /** Python calls this, once per profile name. */
    fun forProfile(profile: String): BrowserProfile = Session(profile)

    /** The answer to call [id]; any thread. An id nobody waits for is ignored. */
    fun settle(id: Int, ok: Boolean, text: String) {
        val f = waiting.remove(id) ?: return
        // RuntimeException with the original text: what ProfileBridge throws when
        // it runs in this process, and the sites show str(e) to the user.
        if (ok) f.complete(text) else f.completeExceptionally(RuntimeException(text))
    }

    private fun call(profile: String, op: String, vararg args: Any): String {
        val id = ids.incrementAndGet()
        val f = CompletableFuture<String>()
        waiting[id] = f
        try {
            send(id, profile, op, JSONArray(args.toList()).toString())
            return f.get()
        } catch (e: ExecutionException) {
            throw e.cause ?: e
        } finally {
            waiting.remove(id)
        }
    }

    private inner class Session(private val profile: String) : BrowserProfile {
        override fun goto(url: String, timeoutMs: Int) {
            call(profile, "goto", url, timeoutMs)
        }

        override fun evaluate(script: String, argJson: String) = call(profile, "evaluate", script, argJson)
        override fun content() = call(profile, "content")
        override fun waitForSelector(selector: String, timeoutMs: Int) =
            call(profile, "waitForSelector", selector, timeoutMs) == "true"

        override fun userAgent() = call(profile, "userAgent")
        override fun cookies(url: String) = call(profile, "cookies", url)
        override fun passQuietly(url: String, rejected: String) = call(profile, "passQuietly", url, rejected)
        override fun solveChallenge(url: String, timeoutMs: Int) = call(profile, "solveChallenge", url, timeoutMs)
    }
}

/** The far end of [BrowserClient]'s calls: runs [op] on the real profile; its answer as text. */
fun BrowserProfile.invokeOp(op: String, args: String): String {
    val a = JSONArray(args)
    return when (op) {
        "goto" -> goto(a.getString(0), a.getInt(1)).let { "" }
        "evaluate" -> evaluate(a.getString(0), a.getString(1))
        "content" -> content()
        "waitForSelector" -> waitForSelector(a.getString(0), a.getInt(1)).toString()
        "userAgent" -> userAgent()
        "cookies" -> cookies(a.getString(0))
        "passQuietly" -> passQuietly(a.getString(0), a.getString(1))
        "solveChallenge" -> solveChallenge(a.getString(0), a.getInt(1))
        else -> error("the browser has no operation $op")
    }
}
