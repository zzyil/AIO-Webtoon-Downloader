# What Android does differently from the desktop

Both apps show the same pages and run the same core, so they behave alike unless
this file says otherwise. Keep it current: when a difference goes away, delete its
line.

The earlier version of this file compared the old Compose app with the desktop app.
It is in git at `1d8e8b5`.

## By design

**Downloads**
- The default format is CBZ. The desktop's is PDF. (`aio_core/store/settings_schema.py`,
  `PLATFORM_DEFAULTS`)
- One download runs at a time. "Move to front" replaces "Start alongside", and several
  URLs added at once become one queue item each.
- Downloads run behind a notification with progress and a Stop button.
- At most two searches and update checks run at once.

**Files**
- The library is the app's own folder until the user picks another one. A folder
  outside the app needs the all-files permission. Cloud folders cannot be used.
- There is no "Open folder". A chapter kept as images opens at its first page.

**Bot checks**
- The user passes them in a window inside the app.

**App**
- Updates download on unmetered networks and end in Android's install prompt. They
  work only in release-signed builds.
- After a failed start, Retry restarts the app.
- A metadata edit runs inside the app's process, so a crash in an image library would
  close the app. On the desktop it is a separate program.
- Not on Android: Device Sync, the setup wizard, Python paths, the quit dialog.

## Does not work

- **comix.to cannot be downloaded.** It drives its own desktop browser
  (`sites/comix.py`). The app still accepts the link, and the New tab shows the desktop's
  note about a browser window, with a sign-in button that does nothing.
- **Kagane** needs pywidevine.

## Limits

- **A site that shows a Cloudflare check is left out of searches and update checks** when
  it is read over plain HTTP: Madara and MangaThemesia sites and WeebCentral. Only a
  download may ask the user (`sites/crawlee_utils.py`, `rescue_cf_html`). The check
  window works against real checks, but no download has yet been seen to go on after one.
- **AVIF pages need Android 12** for EPUB, PDF, resizing and quality changes. CBZ stores
  the pages as they are and is not affected.
- **No Modernize (JXL/AVIF).** Android has no encoder for either format, so Settings hides
  it and a saved setting is ignored.
- **No cover from JPEG XL pages.** A series with no cover of its own gets one from its first
  page, but Pillow has no JPEG XL here, so such a series (modernized on the desktop, no
  `cover.jpg`) shows its initials. The desktop makes that cover.
- **No fast image path.** curl_cffi is not installed, so MangaFire and LINE Webtoon images
  use the slower path, and Settings hides the two options that tune it.
- **"Check All" runs 1 or 2 checks at once.** The desktop offers up to 8.
- **Android 15 allows about six hours of background work a day.** The queue then pauses
  until the app is opened.
- **A bot check that comes up in the background** is only visible with the notification
  permission.
- **64-bit devices with Android 8 or newer**, and a recent Android System WebView.
