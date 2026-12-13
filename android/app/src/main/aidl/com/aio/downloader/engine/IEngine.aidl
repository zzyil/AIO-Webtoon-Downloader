package com.aio.downloader.engine;

import android.os.ParcelFileDescriptor;
import com.aio.downloader.engine.IBrowser;
import com.aio.downloader.engine.IEngineHost;

/**
 * What the main process asks of one engine process (engine/EngineService.kt).
 * oneway, all of it: a blocking call into a process Android froze gets that
 * process killed, and the caller never needs an answer it can wait for (ready
 * and failed come back through IEngineHost, a job's end through its pipes).
 */
oneway interface IEngine {
    /** Once, right after the bind: start Python and import the engine, then report. browser is this engine's own. */
    void attach(IEngineHost host, IBrowser browser);

    /** At most once, after ready: run this job and end the process (aio_core/hosts/engine_child.py serve). */
    void run(String job, in ParcelFileDescriptor stdoutFd, in ParcelFileDescriptor stderrFd, in ParcelFileDescriptor statusFd);
}
