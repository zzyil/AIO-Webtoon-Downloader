package com.aio.downloader.engine

import com.aio.downloader.browser.BrowserProfile
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.util.concurrent.Callable
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

/**
 * An engine process's browser calls, both ends ([BrowserClient], [invokeOp]),
 * joined by threads instead of binder. What binder and the WebViews add
 * (RemoteBrowser.kt, BrowserSession) needs a device.
 */
class BrowserClientTest {

    /** Answers with what it was called with, so a lost, swapped or re-encoded argument shows. */
    private class Echo(private val profile: String) : BrowserProfile {
        override fun goto(url: String, timeoutMs: Int) {
            if (url == "bad") throw RuntimeException("WebView[$profile]: could not load bad")
            if (url == "silent") throw IllegalStateException()
        }

        override fun evaluate(script: String, argJson: String) = "$profile|$script|$argJson"
        override fun content() = "<html>$profile</html>"
        override fun waitForSelector(selector: String, timeoutMs: Int) = selector == "#there" && timeoutMs == 1234
        override fun userAgent() = "UA $profile"
        override fun cookies(url: String) = "a=b; from=$url"
        override fun passQuietly(url: String, rejected: String) = """{"outcome":"$url|$rejected"}"""
        override fun solveChallenge(url: String, timeoutMs: Int) = """{"cookies":"$url","userAgent":"$timeoutMs"}"""
    }

    private val pool = Executors.newCachedThreadPool()

    private fun client(answer: (String) -> Unit = {}): BrowserClient {
        lateinit var c: BrowserClient
        c = BrowserClient { id, profile, op, args ->
            pool.execute {
                val r = runCatching { Echo(profile).invokeOp(op, args) }
                answer(op)
                c.settle(id, r.isSuccess, r.getOrElse { it.message ?: it.javaClass.simpleName })
            }
        }
        return c
    }

    @Test
    fun `every operation arrives with its arguments and brings its answer back`() {
        val p = client().forProfile("mangafire")
        p.goto("https://x/", 45_000)
        // Quotes, line ends, a JS line separator, an emoji, and "" (no argument), which is not "null".
        val script = "(a) => \"q'\\n\u2028\uD83D\uDE00\"\n// end"
        assertEquals("mangafire|$script|", p.evaluate(script, ""))
        assertEquals("mangafire|f|null", p.evaluate("f", "null"))
        assertEquals("<html>mangafire</html>", p.content())
        assertTrue(p.waitForSelector("#there", 1234))
        assertFalse(p.waitForSelector("#gone", 1234))
        assertEquals("UA mangafire", p.userAgent())
        assertEquals("a=b; from=https://x/?q=1", p.cookies("https://x/?q=1"))
        assertEquals("""{"outcome":"https://x|old"}""", p.passQuietly("https://x", "old"))
        assertEquals("""{"cookies":"https://x","userAgent":"9"}""", p.solveChallenge("https://x", 9))
    }

    @Test
    fun `an error comes back with its own text`() {
        val p = client().forProfile("cf")
        for ((url, text) in listOf("bad" to "WebView[cf]: could not load bad", "silent" to "IllegalStateException")) {
            try {
                p.goto(url, 1)
                fail("no error for $url")
            } catch (e: RuntimeException) {
                assertEquals(text, e.message)
            }
        }
        assertEquals("UA cf", p.userAgent()) // and the next call works
    }

    @Test
    fun `a call that cannot be sent fails instead of waiting`() {
        val p = BrowserClient { _, _, _, _ -> throw RuntimeException("DeadObject") }.forProfile("x")
        try {
            p.content()
            fail("no error")
        } catch (e: RuntimeException) {
            assertEquals("DeadObject", e.message)
        }
    }

    @Test
    fun `answers that overtake each other reach their own callers`() {
        val slow = CountDownLatch(1)
        val c = client { op -> if (op == "content") slow.await(10, TimeUnit.SECONDS) }
        val first = pool.submit(Callable { c.forProfile("a").content() })
        val many = (0 until 200).map { i -> pool.submit(Callable { c.forProfile("p$i").evaluate("s$i", "$i") }) }
        many.forEachIndexed { i, f -> assertEquals("p$i|s$i|$i", f.get(10, TimeUnit.SECONDS)) }
        assertFalse(first.isDone)
        slow.countDown()
        assertEquals("<html>a</html>", first.get(10, TimeUnit.SECONDS))
        c.settle(1, true, "late") // answered twice, or never asked: ignored
        c.settle(99_999, false, "unknown")
    }
}
