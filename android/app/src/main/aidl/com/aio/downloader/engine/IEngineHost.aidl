package com.aio.downloader.engine;

/**
 * What an engine process tells the main process (engine/ServiceLauncher.kt).
 * The engine also watches this binder: when it dies, the main process is gone
 * and the engine ends itself.
 */
oneway interface IEngineHost {
    /** First thing, before Python starts: the pid to kill. (A oneway call carries no caller pid.) */
    void attached(int pid);

    /** Python is up and aio-dl.py is imported; info is for the log. */
    void ready(String info);

    /** Python could not start or the engine could not be imported. This process is useless. */
    void failed(String error);
}
