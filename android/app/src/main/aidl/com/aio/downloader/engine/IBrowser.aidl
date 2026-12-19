package com.aio.downloader.engine;

import android.os.ParcelFileDescriptor;
import com.aio.downloader.engine.IBrowserReply;

/**
 * The main process's browser, as one engine process sees it: every engine gets
 * an object of its own with the attach, so whose call it is needs no job id, and
 * the WebViews behind it end with that engine. Both ends and the meaning of
 * op/args: engine/RemoteBrowser.kt.
 *
 * oneway although each call has an answer: calls wait for minutes (a person
 * solving a bot check), and a blocking call would hold one of the main process's
 * few binder threads that long, which Android's own calls into the app need too.
 *
 * Text longer than a transaction should carry comes as a file instead:
 * exactly one of args / argsFile is set.
 */
oneway interface IBrowser {
    void call(int id, String profile, String op, @nullable String args, in @nullable ParcelFileDescriptor argsFile, IBrowserReply reply);
}
