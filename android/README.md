# AIO Downloader for Android

The Android app is the desktop app with a different host. It shows the desktop's
React pages (`UI-source/`) in a WebView, and the same Python core (`aio_core/`)
makes every decision: the queue, settings, the library, update checks, search.
Kotlin does only what needs Android: windows, processes, the notification, the
browser, files and permissions.

So a UI or behaviour change belongs in the shared code, not here. What still
differs from the desktop, on purpose or not, is listed in [PARITY.md](PARITY.md).
How to test on a device is in [TESTING.md](TESTING.md).

## How it fits together

| Process | What runs there |
|---|---|
| main | The page, the Python core, the notification service and every WebView that reads a site |
| `:engine0` to `:engine5` | One job each: a download, a search, a chapter listing. The process ends with its job |
| `:restart` | Restarts the app after a failed boot |

**Every download, search and update check has a process of its own**, like on the
desktop. `aio-dl.py` keeps its state in module globals, so two jobs cannot share
an interpreter, and Stop can simply kill the process. At most one download and two
other jobs run at once (`RUN_CAPACITY`, `OP_CAPACITY` in
`aio_core/transport_inproc.py`). One spare engine process is kept warm while the
app is in front or working, because a cold start takes about two seconds.

Metadata edits are the exception: they run inside the core's own process.

### Where things are

Kotlin, under `app/src/main/java/com/aio/downloader/`:

| File | Owns |
|---|---|
| `web/CoreHost.kt` | The Python core: boot, the one thread that may call it, the port Python calls back through |
| `web/UiPage.kt`, `UiBridge.kt`, `WebUiActivity.kt` | The page, its messages, its window. The page outlives the window |
| `web/RunService.kt` | The foreground service: notification, wake lock, Wi-Fi lock. It shows the core's state and decides nothing |
| `web/Host*.kt`, `LocalFiles.kt`, `CoverFetch.kt` | Pickers, permissions, opening files, thumbnails, self-update, covers |
| `web/Contract.kt` | Generated. See "The contract" |
| `engine/` | The pool of engine processes and the service that runs inside each |
| `browser/WebViewBridge.kt` | Off-screen WebViews for sites that need a real browser, one per job and profile |
| `browser/QuietPass.kt` | Bot checks that clear by themselves |
| `browser/ChallengeSolver.kt`, `ChallengeActivity.kt` | Bot checks the user has to pass |
| `core/AppUpdater.kt`, `ImageCodecBridge.kt` | Self-update; the platform's image codec for Pillow |

Python that only Android uses:

| File | Owns |
|---|---|
| `aio_core/transport_inproc.py` | The core's connection to Kotlin and to the page |
| `aio_core/hosts/proc_engine.py`, `android_spawner.py` | Starting, reading and killing engine processes |
| `aio_core/hosts/engine_child.py` | What runs inside an engine process |
| `aio_core/hosts/activity.py` | What the notification shows |
| `aio_android.py` | Two adapters: the WebView as a browser, the platform codec |

### From a tap to a file

1. The page calls `window.electronAPI.enqueueDownload`, the same call as on the
   desktop. `UiBridge` hands it to the core.
2. The core puts the item in its queue and builds the `aio-dl.py` command line
   when the item starts.
3. `proc_engine.py` takes an engine process and gives it three pipes: output,
   errors, exit status. `engine_child.py` runs `aio-dl.py` in it.
4. Progress comes back as one JSON record per line on the output pipe
   (`--events-jsonl`, the same format as on the desktop). Everything else on that
   pipe is the log.
5. Pages collect in `files/work/tmp_*`. The finished file goes to the library.

### Stopping, pausing, and Android's limits

- **Stop kills the engine process.** Finished chapters stay in the work folder and
  a resume uses them. Files that matter are written under a temporary name and
  then renamed, so a kill cannot leave half a file (`atomic_io.py`).
- **Pausing the queue** stops the running download and puts it back first in line.
- **Android 15 allows about six hours of background work a day.** At the limit the
  queue pauses by itself and continues the next time the app is opened.
- **If Android kills the app**, its engine processes end too. The queue is on disk
  and continues when the app is opened. It does not restart on its own.
- **Python starts once per process.** A core that failed to boot can only come back
  in a new process, so the Retry button restarts the app.

### Sites that need a browser

Android cannot run Patchright or Playwright. `aio_android.py` installs the WebView
as the backend behind `sites/browser_backend.py` instead. Engine processes have no
WebView; their browser calls go to the main process.

A Cloudflare check usually clears without anybody (`browser/QuietPass.kt`): the app uses
the pass its WebView already has, or loads the site in a hidden page and waits. Searches
and update checks stop there and report the site as needing a check. A download goes one
step further: the user gets a window (or a notification, when the app is in the
background) and 180 seconds to pass it. A host the user did not get through is not asked
about again in the same job. Python decides all of this (`sites/crawlee_utils.py`
`get_cf_session`); the WebView side only carries it out. Three rules keep it working:

- `evaluateJavascript` returns before a promise settles. Every script goes through
  `BrowserJs.buildEvalScript`, which waits for it.
- Read the user agent from the WebView's settings and never set one. Cloudflare
  ties its clearance to it.
- `browser/BrowserJs.kt` has no Android imports, so plain JVM tests cover it.

### Storage

| Where | What |
|---|---|
| `files/core/` | Settings, queue, history, results of update checks, thumbnails |
| `files/work/` | Unfinished downloads. Not in the cache folder, because Android may empty that mid-download |
| `cache/` | Browser profiles and picked cover files |
| `Android/data/com.aio.downloader/files/manga` | The library, unless the user picks another folder |

A library folder outside the app needs Android's all-files permission. The Storage
Access Framework is not an option: Python needs real paths. Without the permission
Android gives a *shorter list* of a shared folder rather than an error, so the app
checks the permission instead of trusting what it can list.

Uninstalling deletes everything in this table, the default library included.

## The contract

Every call between page, host and core is declared in `aio_core/contract.py`.
After changing it, from the repo root:

```
python -m aio_core.codegen
```

That writes the desktop's files, `app/src/main/assets/aio/android-transport.js` and
`web/Contract.kt`. A host channel without a Kotlin handler does not compile, and
`tests/test_aio_core_contract.py` fails when the generated files are out of date.

## Building

You need the Android SDK (named in `android/local.properties`), **JDK 17 to 21**,
Python 3.13, Node, and one `npm ci` in `UI-source/`. AGP 8.13 refuses a newer JDK.
Android Studio's own JDK fits; set it for the one command instead of changing your
environment.

```powershell
$env:JAVA_HOME = "C:\Program Files\Android\Android Studio\jbr"
cd android
.\gradlew.bat :app:assembleDebug
```

The APK is `app/build/outputs/apk/debug/app-debug.apk`. The build also builds the
renderer and puts it in the APK. `./gradlew :app:testDebugUnitTest` runs the Kotlin
tests.

| Setting | Effect |
|---|---|
| `-PaioAbis=arm64-v8a` or `AIO_ABIS` | Leaves out the emulator's half, about 28 of 72 MB |
| `-PaioNode`, `AIO_NODE` | The Node to use |
| `-PaioBuildPython`, `AIO_BUILD_PYTHON` | The Python that Chaquopy builds with |
| `AIO_KEYSTORE_FILE`, `AIO_KEYSTORE_PASSWORD`, `AIO_KEY_ALIAS`, `AIO_KEY_PASSWORD` | Release signing, all four or none. Without them a release build has the debug key and self-update is off |

CI builds and unit-tests every pull request (`.github/workflows/android.yml`) and
builds the signed arm64 APK for a release (`release.yml`).

### Which Python files go in

`stagePythonSources` in `app/build.gradle.kts` copies `aio_core/`, `sites/` and an
explicit list of root modules. It is a list because the repo root also holds debug
scripts that must not ship. **A new root module has to be added there and in
`UI-source/scripts/prepare-src.js`**, or the packaged apps fail on import. `sites/`
also carries two JSON files; a filter for `*.py` only would lose them silently.

## Why these versions

Every pin comes from Chaquopy 17.0's published compatibility table: **Python 3.10
to 3.14, AGP 7.3 to 9.3, minSdk 24.** The pins are in
`gradle/libs.versions.toml` and `app/build.gradle.kts`.

| Component | Pinned | Why |
|---|---|---|
| Chaquopy | 17.0.0 | The only line with Python 3.13 |
| Python | 3.13 | The desktop app's version, so a difference in behaviour is never a version difference |
| AGP | 8.13.2 | Not the newest on purpose. AGP 9 is a major with its own breaking changes, and 8.13 also fits Chaquopy 16.1 if we ever have to go back |
| Gradle | 8.14.5 | AGP 8.13 wants 8.13 or newer |
| Kotlin | 2.2.21 | Pairs with AGP 8.13 |
| compileSdk, targetSdk | 36 | |
| minSdk | 26 | Chaquopy's floor is 24; 26 loses hardly any devices |
| ABIs | `arm64-v8a`, `x86_64` | Chaquopy's Python 3.12+ is 64-bit only. `x86_64` is for emulators, and releases leave it out |

## Dependency triage

Native packages come from Chaquopy's wheel index, pure-Python ones from PyPI, and
some wheels are our own (`wheels/`, how and why in
[wheels/README.md](wheels/README.md)).

| Package | Version | Note |
|---|---|---|
| Pillow | 11.0.0, our build | Chaquopy's build has no WebP codec; ours has one |
| numpy | 1.26.2 | Page comparison in search and multi-source |
| lxml | 5.3.0 | BeautifulSoup's fast parser |
| cryptography | 42.0.8 | kagane, mangago, mangareader |
| rapidfuzz | 3.14.5, our build | Pure Python, because no index has an Android build |

**The native versions are pinned exactly.** Unpinned, pip takes a newer release from
PyPI, finds no Android wheel and fails trying to compile it. Check
`https://chaquo.com/pypi-13.1/<name>/` before changing one.

**Pillow.** If our wheel ever stops matching, after a Python bump for example, pip
silently takes Chaquopy's build without WebP. `image_codec.py` then uses the
platform's codec through `ImageCodecBridge.kt`. The same bridge reads AVIF, which
Pillow 11 cannot, on Android 12 and newer.

**rapidfuzz.** The pure-Python backend is about 16 times slower than the desktop's
compiled one (79 ms against 4.9 ms per search, which spends a minute on the network).
The two score a few characters differently. `sites/fuzzy_match.py` evens out the ones
that occur in titles, and `tests/test_fuzzy_match.py` fails if an update widens the
gap.

Not installed:

| Package | Without it |
|---|---|
| curl_cffi | Images for MangaFire and LINE Webtoon use the slower path |
| impit | Cloudflare checks go to the hidden page instead |
| pyvips | WebP pages are encoded by Pillow, slower |
| patchright, zendriver | The WebView replaces them, except for comix, which does not work |
| pywidevine | kagane does not work |
| pillow-jxl-plugin, an AVIF writer | No Modernize; Settings hides it |
| fastapi, uvicorn | No REST server |
