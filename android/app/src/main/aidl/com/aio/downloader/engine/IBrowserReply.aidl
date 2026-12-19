package com.aio.downloader.engine;

import android.os.ParcelFileDescriptor;

/** The answer to IBrowser.call `id`, once each. ok = false: the text is the error's message. */
oneway interface IBrowserReply {
    void settle(int id, boolean ok, @nullable String text, in @nullable ParcelFileDescriptor textFile);
}
