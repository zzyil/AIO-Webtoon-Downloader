# Testing on a device

Read this before touching a device. It is written for an agent that does not know the
app; [README.md](README.md) explains how the app works.

## Rules

- **Never dump raw logcat.** It prints thousands of unrelated lines a second. Filter by
  tag and take the last lines: `adb logcat -d -s AioWeb:* AioEngine:* | tail -40`.
- **Never uninstall the app to update it.** That deletes the default library. Use
  `adb install -r`.
- **The library may be the user's real one.** Look at the app's library folder setting
  first. Test downloads belong in a folder under the app's cache, and get deleted after.
- **Never work around the lock screen.** Ask the user to unlock the device, and check that
  nobody is using it: `adb shell dumpsys window | grep mCurrentFocus`.
- Don't change system settings, DNS or developer options. Don't answer Google or security
  prompts for the user.

## Without a device

Most of the app is shared, so most of it is tested on the PC:

```
python -m pytest -q tests/
cd android && ./gradlew :app:testDebugUnitTest
```

The Gradle task prints little; the result per test is in
`app/build/test-results/testDebugUnitTest/`. The Python files that cover the Android side:

| `tests/` | Covers |
|---|---|
| `test_aio_core_inproc.py` | The core's connection to Kotlin and the page |
| `test_aio_core_proc_engine.py`, `test_aio_core_android_spawner.py` | Engine processes, with PC processes in their place |
| `test_engine_kill_safety.py`, `test_atomic_io.py` | A kill at a bad moment leaves nothing broken |
| `test_android_browser_backend.py` | The WebView adapter |
| `test_image_codec.py`, `test_fuzzy_match.py` | The packages that differ from the desktop's |
| `test_aio_core_contract.py` | The generated contract files are current |

What needs a device: process start and death, WebViews, notifications, permissions,
pickers, and Android's limits on background work.

## Install

Build as in README "Building", then:

```
adb devices -l
adb install -r app/build/outputs/apk/debug/app-debug.apk
adb shell am start -n com.aio.downloader/.web.WebUiActivity
```

`unauthorized` means the device is asking about USB debugging; the user has to accept.
`INSTALL_FAILED_UPDATE_INCOMPATIBLE` means the installed app has another signing key. Stop
and ask: the only way on is an uninstall, which deletes the library.

In Git Bash set `MSYS_NO_PATHCONV=1`, or device paths become Windows paths.

## Is it alive?

```
adb logcat -d -s AioWeb:* AioEngine:* AioWebConsole:E | tail -40
```

A healthy start has these lines:

- `core ready N ms after process start` (AioWeb)
- `engine in slot N ready: {...}` (AioEngine). `pillow_webp_decode` and
  `pillow_webp_encode` are true, and `bridge_installed` lists only `AVIF`, or nothing
  before Android 12. `WEBP` there means our Pillow wheel was not used.
- Nothing from `AioWebConsole:E`, which carries the page's JavaScript errors.

| Tag | Carries |
|---|---|
| `AioWeb` | Core, page, service, bot checks |
| `AioWebConsole` | The page's console |
| `AioEngine` | Engine processes starting and ending |
| `AioUpdate`, `AioCodec` | Failures of self-update and of the image codec |
| `AioProbe` | Probe scripts (below) |
| `python.stdout`, `python.stderr` | The core's own errors, and an engine process while it boots |

**The download log is not in logcat.** A job's output goes to the core through a pipe. Read
it in the app's log panel or through the page, as below.

## Drive the page

In a debug build the page is open to Chrome's DevTools protocol. This is the best way to
test: it uses the real buttons and reads real state.

```
adb shell pidof com.aio.downloader
adb forward tcp:9333 localabstract:webview_devtools_remote_<pid>
```

```python
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    browser = p.chromium.connect_over_cdp("http://127.0.0.1:9333")
    page = next(x for c in browser.contexts for x in c.pages if "appassets" in x.url)
    print(page.evaluate("window.electronAPI.getDownloadLogTail()"))
```

Pick the page by its URL: the WebViews that read sites show up in the same list. A restart
of the app changes the pid, so forward again.

`window.electronAPI` has every call the buttons use. `aio_core/contract.py` lists them.

## Run Python inside the app

Debug builds have a probe activity that runs a script in the app's main process, next to
the live core:

```
adb push probe.py /data/local/tmp/probe.py
adb shell "run-as com.aio.downloader sh -c 'mkdir -p files/probe && cat /data/local/tmp/probe.py > files/probe/probe.py'"
adb shell am start -n com.aio.downloader/.probe.ProbeActivity --es mode py \
  --es script /data/user/0/com.aio.downloader/files/probe/probe.py --es args '{}'
adb logcat -d -s AioProbe:* | tail -5
adb shell run-as com.aio.downloader ls files/probe/out
```

The script finds its arguments in the environment variable `PROBE_ARGS` and its output
folder in `PROBE_OUT`. The last log line is `PROBE py done <name> ok` or `ERR`; a traceback
is in `<name>.err`. The modes `web`, `collate` and `crash` are described in
`app/src/debug/java/com/aio/downloader/probe/ProbeActivity.kt`.

The variable `AIO_MANGAFIRE_FORCE_CF=hold` in a job's environment makes MangaFire count as
bot-checked until a person is asked, so a download opens the window after 20 seconds. It
proves the window, not that Cloudflare accepts the result.

## What to check after a change

| Changed | Check |
|---|---|
| Anything | A one-chapter download to a cache folder, and that the file opens |
| Engine processes | Stop during start-up and mid-download, then resume. A search beside a download. `adb shell ps -A \| grep engine` afterwards: one spare at most |
| The service | The notification's progress and Stop; press Home during a download |
| The browser | A MangaFire series. A forced bot check: pass it, decline it, stop the job while it is open. An update check of a site with a real check, with the screen off |
| Storage | Pick a folder, remove the permission, start the app again. Removing it kills the app; that is Android |
| The main process | `kill -9` it during a download (as the app's user, `run-as`). The engines must end too, and the queue must be back on the next start. `am force-stop` does not test this: it kills everything |

**Open the file; its size proves nothing.** A CBZ of a few KB has no pages, and one of 60 MB
can be right. Every entry should start with an image's first bytes: `FF D8` (JPEG),
`89 50 4E 47` (PNG), `52 49 46 46` (WebP). Files in the app's own folder are not readable by
the `shell` user, so copy them out with `run-as`.

A good test series is `https://mangadex.org/title/db84bc96-05db-4022-9b61-11982f67c18e`
(*Anne Shirley*: short, rated safe). **Don't use a series with an official English release.**
MangaDex removes those chapters, and the run then ends with "No chapters selected", which
looks like a bug.

## What looks like a bug and is not

| You see | It is |
|---|---|
| `NameResolutionError`, or one chapter retrying for minutes | Often the network's DNS. Run it again before looking further |
| A slow download | Often the Wi-Fi. Fetch `https://speed.cloudflare.com/__down?bytes=20000000` on the device and compare |
| `No chapters selected` | Usually the licensed series above |
| Early log lines are missing | The device's log buffer is small and fills in seconds |
| `API reader ready` on every MangaFire run | Expected. The site's tokens expire in minutes, so each process reads the site again |
| A tap does nothing | The keyboard may cover the button. `uiautomator dump` does not show the keyboard |

## What is a bug

| You see | Look at |
|---|---|
| `core failed to start` | `python.stderr`, for the traceback |
| `[!] The engine process died unexpectedly` | `adb logcat -d -s DEBUG:* AndroidRuntime:* \| tail -40` for a native crash. Otherwise the system killed it, often for memory |
| A site that works on the PC has "no handler" | A package did not install. `sites._OPTIONAL_HANDLER_ERRORS` says which; read it with a probe script |
| MangaFire: `site reader not found: chunks 0` | The page never loaded, usually because a bot check was in front |
| MangaFire: `rejected the API token because this device's clock is …` | The device's clock is off; set it to automatic time |
| `site verification was not completed within 180s` | Nobody passed the check. In the background, was the notification allowed? |
| A window with a WebView is black, with no error | The WebView has no height. Check the bounds with `uiautomator dump` |
| The library lists fewer series than the folder has | The all-files permission is missing |
