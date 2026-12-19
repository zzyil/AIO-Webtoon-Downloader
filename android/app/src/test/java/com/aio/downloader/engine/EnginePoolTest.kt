package com.aio.downloader.engine

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.util.concurrent.Callable
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.TimeUnit
import kotlin.random.Random

/**
 * [EnginePool] over scripted engines: which process a job gets, when the spare
 * is started and dropped, and every way a start can fail. The processes
 * themselves ([ServiceLauncher], [EngineService]) need a device.
 */
class EnginePoolTest {
    private val events = Executors.newSingleThreadExecutor() // Android's callback thread
    private val callers = Executors.newCachedThreadPool()

    /** What a launched engine does: "ready", "fail", "die", "hang". */
    private inner class FakeLauncher(var behaviour: (Int) -> String = { "ready" }) : EnginePool.Launcher {
        val engines = mutableListOf<FakeEngine>()
        var refuse = false

        @Synchronized
        override fun launch(slot: Int, events: EnginePool.Events): EnginePool.Engine {
            if (refuse) throw IllegalStateException("refused")
            assertTrue("slot $slot launched while its last process lives", engines.none { it.slot == slot && !it.gone })
            val e = FakeEngine(slot, engines.size + 100, events)
            engines.add(e)
            val b = behaviour(engines.size)
            this@EnginePoolTest.events.execute {
                when (b) {
                    "ready" -> events.ready("{}")
                    "fail" -> events.failed("no python")
                    "die" -> e.die()
                }
            }
            return e
        }

        @Synchronized
        fun all() = engines.toList()
    }

    private inner class FakeEngine(val slot: Int, override val pid: Int, val ev: EnginePool.Events) : EnginePool.Engine {
        val jobs = mutableListOf<String>()

        @Volatile
        var gone = false
        var refusesJob = false
        var kills = 0

        override fun run(job: String, outFd: Int, errFd: Int, statusFd: Int) {
            if (refusesJob || gone) throw IllegalStateException("dead object")
            jobs.add(job)
        }

        override fun kill() {
            if (kills++ == 0) events.execute { die() }
        }

        fun die() {
            if (!gone) {
                gone = true
                ev.died()
            }
        }
    }

    private fun <T> bg(block: () -> T): Future<T> = callers.submit(Callable { block() })
    private fun <T> Future<T>.soon(): T = get(10, TimeUnit.SECONDS)
    private fun settle() = events.submit {}.get(10, TimeUnit.SECONDS)
    private fun EnginePool.run(job: String) = start(job, job, 1, 2, 3)

    @Test
    fun `a cold job gets a fresh process and no spare is kept unless warm`() {
        val l = FakeLauncher()
        val pool = EnginePool(l, 4)
        val s = pool.run("a")
        assertEquals(listOf("a"), l.all().single().jobs)
        assertEquals(l.all().single().pid, s.pid)
        assertEquals(1 to 0, pool.counts())
    }

    @Test
    fun `warm keeps one spare, a job takes it, the next one starts`() {
        val l = FakeLauncher()
        val pool = EnginePool(l, 4)
        pool.setWarm(true)
        pool.setWarm(true)
        settle()
        assertEquals(1, l.all().size)
        val s = pool.run("a")
        assertEquals(l.all()[0].pid, s.pid)
        assertEquals(2, l.all().size)
        assertEquals(2 to 1, pool.counts())
    }

    @Test
    fun `a job waits for a spare that is still starting instead of starting another`() {
        val l = FakeLauncher { "hang" }
        val pool = EnginePool(l, 4)
        pool.setWarm(true)
        val f = bg { pool.run("a") }
        while (pool.counts() != 1 to 0) Thread.sleep(2) // claimed
        pool.setWarm(false) // must not end the claimed one
        l.all()[0].ev.ready("{}")
        f.soon()
        assertEquals(listOf("a"), l.all().single().jobs)
        assertEquals(0, l.all()[0].kills)
    }

    @Test
    fun `warm off ends the spare and nobody can claim it while it dies`() {
        val l = FakeLauncher()
        val pool = EnginePool(l, 4)
        pool.setWarm(true)
        settle()
        val hold = events.submit { Thread.sleep(200) } // its death notice is late
        pool.setWarm(false)
        val f = bg { pool.run("a") }
        hold.soon()
        f.soon()
        settle()
        assertTrue(l.all()[0].gone)
        assertEquals(emptyList<String>(), l.all()[0].jobs)
        assertEquals(listOf("a"), l.all()[1].jobs)
    }

    @Test
    fun `a spare that died or will not take the job is replaced within the same start`() {
        val l = FakeLauncher()
        val pool = EnginePool(l, 4)
        pool.setWarm(true)
        settle()
        l.all()[0].refusesJob = true
        val s = pool.run("a")
        assertEquals(l.all()[1].pid, s.pid)
        settle()
        assertTrue(l.all()[0].gone)
    }

    @Test
    fun `a failing spare is not restarted in a loop`() {
        for (b in listOf("fail", "die")) {
            val l = FakeLauncher { b }
            val pool = EnginePool(l, 4)
            pool.setWarm(true)
            repeat(5) { settle() }
            assertEquals(1, l.all().size)
            assertEquals(0 to 0, pool.counts())
        }
    }

    @Test
    fun `a start gives up with the engine's own error and frees its slots`() {
        val l = FakeLauncher { "fail" }
        val pool = EnginePool(l, 2)
        try {
            pool.run("a")
            fail("must throw")
        } catch (e: IllegalStateException) {
            assertEquals("no python", e.message)
        }
        repeat(3) { settle() }
        assertEquals(3, l.all().size)
        assertEquals(0 to 0, pool.counts())
        l.behaviour = { "ready" }
        pool.run("b")
    }

    @Test
    fun `one that dies while starting, hangs, or is refused`() {
        val dying = FakeLauncher { if (it == 1) "die" else "ready" }
        EnginePool(dying, 2).run("a")
        assertEquals(2, dying.all().size)

        val hanging = FakeLauncher { if (it == 1) "hang" else "ready" }
        EnginePool(hanging, 2, readyTimeoutMs = 100).run("a")
        settle()
        assertTrue(hanging.all()[0].gone)

        val refused = FakeLauncher().apply { refuse = true }
        val pool = EnginePool(refused, 2)
        try {
            pool.run("a")
            fail("must throw")
        } catch (e: IllegalStateException) {
            assertTrue(e.message!!, e.message!!.contains("refused"))
        }
        refused.refuse = false
        pool.run("b")
    }

    @Test
    fun `a full pool waits for a slot, then says it is busy`() {
        val l = FakeLauncher()
        val pool = EnginePool(l, 1, readyTimeoutMs = 300)
        val s = pool.run("a")
        try {
            pool.run("b")
            fail("must throw")
        } catch (e: IllegalStateException) {
            assertEquals("every engine slot is busy", e.message)
        }
        val f = bg { pool.run("c") }
        Thread.sleep(30)
        pool.kill(s.handle)
        f.soon()
    }

    @Test
    fun `kill ends only its own job, once, and a finished handle is ignored`() {
        val l = FakeLauncher()
        val pool = EnginePool(l, 4)
        val a = pool.run("a")
        val b = pool.run("b")
        assertNotEquals(a.handle, b.handle)
        pool.kill(a.handle)
        settle()
        pool.kill(a.handle)
        pool.kill(999)
        assertEquals(1, l.all()[0].kills)
        assertEquals(0, l.all()[1].kills)
        l.all()[1].die() // ended by itself
        pool.kill(b.handle)
        assertEquals(0, l.all()[1].kills)
        assertEquals(0 to 0, pool.counts())
    }

    private fun stopped(f: Future<EnginePool.Started>) {
        try {
            f.soon()
            fail("must throw")
        } catch (e: java.util.concurrent.ExecutionException) {
            assertEquals("stopped before it started", e.cause!!.message)
        }
    }

    @Test
    fun `an abort ends a waiting start at once and the engine becomes the spare or dies`() {
        for (warm in listOf(true, false)) {
            val l = FakeLauncher { "hang" }
            val pool = EnginePool(l, 1)
            pool.setWarm(warm)
            val f = bg { pool.run("a") }
            while (pool.counts() != 1 to 0) Thread.sleep(2)
            val full = bg { pool.run("b") } // waits for a slot
            pool.abort("b")
            stopped(full)
            pool.abort("a")
            stopped(f)
            settle()
            assertEquals(if (warm) 1 to 1 else 0 to 0, pool.counts())
            assertEquals(emptyList<String>(), l.all().single().jobs)
        }
        val l = FakeLauncher()
        val pool = EnginePool(l, 1)
        pool.abort("early") // the abort overtook the start
        stopped(bg { pool.run("early") })
        assertEquals(0, l.all().size)
        pool.run("later")
    }

    @Test
    fun `random starts, stops, deaths and warm changes keep one job per process`() {
        val rnd = Random(7)
        val l = FakeLauncher { if (it % 7 == 0) "fail" else if (it % 11 == 0) "die" else "ready" }
        val pool = EnginePool(l, 6)
        val work = (0 until 3).map { w ->
            val seed = rnd.nextInt()
            bg {
                val r = Random(seed)
                repeat(150) { n ->
                    if (r.nextInt(5) == 0) pool.setWarm(r.nextBoolean())
                    val s = pool.run("$w-$n")
                    if (r.nextBoolean()) Thread.sleep(r.nextLong(3))
                    if (r.nextInt(4) == 0) l.all().first { it.pid == s.pid }.die() else pool.kill(s.handle)
                }
            }
        }
        work.forEach { it.get(60, TimeUnit.SECONDS) }
        pool.setWarm(false)
        settle()
        assertEquals(0 to 0, pool.counts())
        assertTrue(l.all().all { it.jobs.size <= 1 })
        assertEquals(450, l.all().sumOf { it.jobs.size })
        assertTrue(l.all().all { it.gone })
    }
}
