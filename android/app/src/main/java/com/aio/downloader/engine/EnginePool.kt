package com.aio.downloader.engine

import java.util.concurrent.TimeUnit
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.withLock

/**
 * Which engine processes exist: the slots, the jobs running in them, and the
 * one pre-started spare. Plan `sync-temp/plans/android-shared-ui.md` §17.1.
 * No Android import, so `EnginePoolTest` covers it on the PC; the processes
 * themselves are behind [Launcher] ([ServiceLauncher] in the app).
 *
 * A slot is one `:engineN` process name. It goes: free → an engine starting →
 * ready → running one job → gone → free. An engine is never reused, so a slot is
 * busy until Android reports its process dead; freed slots go to the back of
 * the line, which gives Android the longest time to finish with the old process
 * before the name is used again. There are more slots than jobs + spare for the
 * same reason: a run started right after a Stop must not wait for the stopped
 * one to die.
 *
 * The spare: while [setWarm] is on, one engine without a job is kept started, so
 * a job begins at once instead of after a ~2 s cold start. A job takes it and
 * the next one is started. A spare that dies or fails by itself is NOT replaced
 * until the next job or setWarm(true): a start that always fails must not loop.
 *
 * Any thread. [start] blocks its caller; everything else returns at once. The
 * lock is held while calling the launcher, so a launcher must not wait for a
 * thread that is inside this class, and must deliver [Events] later, from
 * another call stack.
 */
class EnginePool(
    private val launcher: Launcher,
    slots: Int,
    /** How long one engine may take to become ready. Generous: the first start after an update unpacks Python. */
    private val readyTimeoutMs: Long = 60_000,
    private val log: (String) -> Unit = {},
) {
    interface Launcher {
        /** Starts an engine process in [slot]. Throws when Android refuses; then no event follows. */
        fun launch(slot: Int, events: Events): Engine
    }

    /** One engine process. After [kill], or when it ends by itself, [Events.died] comes exactly once. */
    interface Engine {
        val pid: Int

        /** Hands over the one job; the fds stay the caller's. Throws when the process is gone. */
        fun run(job: String, outFd: Int, errFd: Int, statusFd: Int)

        /** Ends the process; idempotent, and fine at any moment, ready or not. */
        fun kill()
    }

    interface Events {
        fun ready(info: String)
        fun failed(error: String)
        fun died()
    }

    data class Started(val handle: Int, val pid: Int)

    /** ENDED: failed, or told to die; useless, but its slot is busy until the process is reported GONE. */
    private enum class State { STARTING, READY, ENDED, GONE }

    private inner class Member(val slot: Int) : Events {
        var state = State.STARTING
        var engine: Engine? = null
        var claimed = false // a start() call waits for it, or its job runs
        var error: String? = null
        val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(readyTimeoutMs)

        /** Under the lock. */
        fun end() {
            if (state != State.GONE) state = State.ENDED
            engine?.kill()
        }

        override fun ready(info: String) = lock.withLock {
            if (state == State.STARTING) {
                state = State.READY
                log("engine in slot $slot ready: $info")
                changed.signalAll()
            }
        }

        override fun failed(error: String) = lock.withLock {
            if (state == State.STARTING) {
                this.error = error
                log("engine in slot $slot failed to start: $error")
                end()
                changed.signalAll()
            }
        }

        override fun died() = lock.withLock {
            if (state != State.GONE) {
                if (state == State.STARTING) error = "the engine process died while starting"
                state = State.GONE
                members.remove(this)
                running.values.remove(this)
                free.addLast(slot)
                changed.signalAll()
            }
        }
    }

    private val lock = ReentrantLock()
    private val changed = lock.newCondition()
    private val free = ArrayDeque((0 until slots).toList())
    private val members = mutableSetOf<Member>() // every engine whose process may exist
    private val running = mutableMapOf<Int, Member>()
    private var nextHandle = 1
    private var warm = false

    // Jobs told to stop before start() returned. An abort that came just too
    // late leaves its id here: harmless, job ids are never used twice.
    private val aborted = mutableSetOf<String>()

    /**
     * Runs [job] in an engine process of its own and returns once the process
     * has it. Throws IllegalStateException (its message is shown to the user as
     * the job's error) when no engine could be started, or when [abort] came.
     */
    fun start(jobId: String, job: String, outFd: Int, errFd: Int, statusFd: Int): Started = lock.withLock {
        var lastError = "every engine slot is busy"
        repeat(ATTEMPTS) {
            val m = try {
                claim(jobId) ?: error(lastError)
            } catch (e: LaunchException) {
                lastError = e.message!!
                return@repeat
            }
            if (awaitReady(m, jobId)) {
                try {
                    m.engine!!.run(job, outFd, errFd, statusFd)
                    val handle = nextHandle++
                    running[handle] = m
                    topUp()
                    return Started(handle, m.engine!!.pid)
                } catch (e: Exception) { // it died between ready and now (a spare Android reclaimed)
                    lastError = "the engine process did not take the job: ${e.message ?: e}"
                }
            } else {
                if (aborted.remove(jobId)) {
                    release(m)
                    error(STOPPED)
                }
                lastError = m.error ?: "the engine process did not become ready in ${readyTimeoutMs / 1000} s"
            }
            log("engine start failed in slot ${m.slot}: $lastError")
            m.end()
        }
        error(lastError)
    }

    /** Makes the [start] of this job give up at once, whether it is waiting or about to be called. */
    fun abort(jobId: String) = lock.withLock {
        aborted.add(jobId)
        changed.signalAll()
    }

    /** Ends a job's process. A handle that is unknown or already over is ignored. */
    fun kill(handle: Int) = lock.withLock { running[handle]?.engine?.kill() ?: Unit }

    /** Whether to keep a spare. Off also ends the one there is (not one a job has taken). */
    fun setWarm(on: Boolean) = lock.withLock {
        warm = on
        if (on) topUp() else members.filter { !it.claimed }.forEach { it.end() }
    }

    /** For tests: slots with a process, of which unclaimed. */
    fun counts(): Pair<Int, Int> = lock.withLock { members.size to members.count { !it.claimed } }

    private class LaunchException(message: String) : Exception(message)

    /** A spare (ready first), else a new engine; waits for a slot when all are busy. Null = none came free. */
    private fun claim(jobId: String): Member? {
        val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(readyTimeoutMs)
        while (true) {
            if (aborted.remove(jobId)) error(STOPPED)
            val m = members.firstOrNull { !it.claimed && it.state == State.READY }
                ?: members.firstOrNull { !it.claimed && it.state == State.STARTING }
                ?: if (free.isNotEmpty()) launch() else null
            if (m != null) {
                m.claimed = true
                return m
            }
            val left = deadline - System.nanoTime()
            if (left <= 0) return null
            changed.awaitNanos(left)
        }
    }

    private fun awaitReady(m: Member, jobId: String): Boolean {
        while (m.state == State.STARTING && jobId !in aborted) {
            val left = m.deadline - System.nanoTime()
            if (left <= 0) break
            changed.awaitNanos(left)
        }
        return m.state == State.READY && jobId !in aborted
    }

    /** A stopped job's engine, which never got the job: it becomes the spare if one is wanted. */
    private fun release(m: Member) {
        if (warm && !hasSpare()) m.claimed = false else m.end()
        changed.signalAll() // another start() may be waiting for an engine
    }

    private fun hasSpare() = members.any { !it.claimed && (it.state == State.STARTING || it.state == State.READY) }

    private fun launch(): Member {
        val m = Member(free.removeFirst())
        try {
            m.engine = launcher.launch(m.slot, m)
        } catch (e: Exception) {
            free.addLast(m.slot)
            throw LaunchException("Android did not start the engine process: ${e.message ?: e}")
        }
        members.add(m)
        return m
    }

    private fun topUp() {
        if (!warm || free.isEmpty()) return
        if (hasSpare()) return
        try {
            launch()
        } catch (e: LaunchException) {
            log("no spare engine: ${e.message}")
        }
    }

    private companion object {
        const val ATTEMPTS = 3
        const val STOPPED = "stopped before it started"
    }
}
