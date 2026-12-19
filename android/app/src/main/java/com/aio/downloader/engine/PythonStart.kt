package com.aio.downloader.engine

import android.content.Context
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import java.io.File
import java.io.RandomAccessFile

/**
 * Starts this process's Python interpreter, one process of the app at a time.
 *
 * WHY A CROSS-PROCESS LOCK: the app runs Python in several processes (the main
 * one and every `:engineN`), and Chaquopy 17's start unpacks its assets into
 * filesDir/chaquopy with fixed `.tmp` names, deletes folders whose recorded
 * hash is stale, and records the new hashes with an async `apply()`. After an
 * app update, two processes starting together break each other (measured: 2 of
 * 3 failed in 5 of 5 trials; plan `sync-temp/plans/android-shared-ui.md`
 * §17.11). A failed start cannot be retried in the same process.
 *
 * WHAT THE LOCK COVERS: `Python.start`, where all of that happens, plus one
 * commit() of Chaquopy's SharedPreferences, which waits for the pending
 * apply() so the next process reads the new hashes. NOT the imports that
 * follow: Chaquopy extracts native libraries lazily at import, but through a
 * unique temp file and os.replace (its importer.py AssetZipFile.extract), so
 * two processes importing at once only repeat work.
 *
 * Used by: web/CoreHost.kt boot (main process), [EngineService], the debug probe.
 */
object PythonStart {
    /** Chaquopy's own preferences file (com.chaquo.python.internal.Common.ASSET_DIR). */
    private const val CHAQUOPY_PREFS = "chaquopy"
    private const val LOCK_FILE = "python-start.lock"

    private val inProcess = Any() // FileLock is per process: a second thread would throw, not wait

    /** Idempotent. Blocks (0.5 s cold, longer behind another process); never on the main thread. */
    fun ensure(context: Context) {
        val app = context.applicationContext
        synchronized(inProcess) {
            if (Python.isStarted()) return
            RandomAccessFile(File(app.filesDir, LOCK_FILE), "rw").channel.use { channel ->
                channel.lock().use {
                    Python.start(AndroidPlatform(app))
                    app.getSharedPreferences(CHAQUOPY_PREFS, Context.MODE_PRIVATE).edit().commit()
                }
            }
        }
    }
}
