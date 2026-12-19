// ============================================================
// ELECTRON MAIN PROCESS
//
// This runs in Node.js. It creates the app window and acts as
// the bridge between the React UI and the Python side: the app core
// (aio_core, electron/core/) owns settings, history, the download queue and
// each download's recipe/argv/progress; each download or engine operation
// (update check, search, …) is its own Python process, spawned when the core
// asks (downloads: core/runs-host.js; engine operations: core/engine-host.js).
//
// STARTUP FLOW:
//   1. App launches
//   2. If packaged + no Python env → show setup wizard
//   3. Setup downloads Python, installs deps, downloads Chromium
//   4. When setup completes → show main window
//   5. On future launches, skip straight to step 4
//
// IPC CHANNEL NAMES come from the contract (aio_core/contract.py), which
// generates preload.js's allow-list and electron/aio-api.gen.js; the contract
// test (tests/test_aio_core_contract.py) checks every host channel has a handler.
// ============================================================

const { app, BrowserWindow, ipcMain, nativeTheme, dialog, shell, protocol, net, session } = require("electron");
const { pathToFileURL } = require("url");
const path = require("path");
const fs = require("fs");
// App core (aio_core, a long-lived Python child) owns settings, history and
// the download queue; main reads settings synchronously from the mirror and
// executes the runs the core starts (runsHost) and the engine operations its
// scheduler grants (engineHost: checks, search, capabilities, sign-in, metadata).
// grep coreClient / coreMirror / runsHost / engineHost. Plan: sync-temp/plans/android-shared-ui.md §13-§15.
const { CoreClient } = require("./core/client");
const { RunsHost } = require("./core/runs-host");
const { EngineHost } = require("./core/engine-host");
// Device Sync's find-sources searches go through the core (aio_core/search.py).
const { CoreSearcher } = require("./core/core-searcher");
const { libraryHostMethods } = require("./core/library-host");
const { CORE_EVENT_CHANNELS, COVER_REFERERS } = require("./core/contract.gen");
const { CoreMirror } = require("./core/mirror");
const { registerCoreRouter } = require("./core/router");
const { bootstrapSpawnSettings, filterVolatilePaths } = require("./core/host-settings");
const { PythonSetup, isSetupComplete, deleteEnv, PYTHON_VERSION } = require("./setup");
// App self-update (opt-OUT, settings.appAutoUpdate) — cheap require; the
// heavy electron-updater load is deferred inside updater.js. NOT the manga
// chapter checks, which the app core runs (aio_core/updates.py). Polarity is
// owned HERE: updater.js is `opts.enabled === true` throughout and this file
// is its only caller, so the `!== false` (absent-means-ON) reads below are
// the single place the default lives.
const appUpdater = require("./updater");

// ── Device Sync (electron/sync/service.js; off unless settings.syncEnabled) ──
// The require is isolated so a load-time throw anywhere in sync/ can't abort
// this file; every hook below is also wrapped, on top of the facade's own
// never-throw contract, so a sync defect can't break a path every user runs
// with sync off. grep: deviceSync
let initDeviceSync = null;
// get-settings' resolved sync keys (sync/sync-settings.js). A load failure
// leaves the keys out; the renderer then shows its own defaults.
let syncSettingsForRenderer = () => ({});
try {
  ({ initDeviceSync } = require("./sync/service"));
  ({ syncSettingsForRenderer } = require("./sync/sync-settings"));
} catch (e) {
  console.error("[deviceSync] load failed", e);
}
let deviceSync = null;

// Single-instance lock (app-wide, for Device Sync: two instances would both
// own port-5037 sessions and the same userData/sync record). Electron keys
// the lock on the userData directory AT CALL TIME, so anything that moves
// userData must run before this line.
const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) app.quit();

// ── DEV MODE DEFAULTS ──
// When running from source (npm run electron:dev), the app uses
// your system Python and the aio-dl.py / project root that ship in
// this checkout — derived from __dirname so the defaults follow the
// repo wherever it's cloned. Used to bake in an absolute path to the
// original developer's OneDrive folder, which mkdirSync would silently
// re-create on any other machine and leave the user staring at a
// stranger's home path in Settings.
//
// __dirname at runtime is UI-source/electron/, so:
//   ../..  → repo root  (where aio-dl.py + sites/ live in dev)
const DEV_WORKING_DIR = path.resolve(__dirname, "..", "..");
const DEV_SCRIPT_PATH = path.resolve(__dirname, "..", "..", "aio-dl.py");

let DEV_PYTHON_CMD = "python";
const devVenvPython = process.platform === "win32"
  ? path.join(DEV_WORKING_DIR, "venv", "Scripts", "python.exe")
  : path.join(DEV_WORKING_DIR, "venv", "bin", "python");

if (fs.existsSync(devVenvPython)) {
  DEV_PYTHON_CMD = devVenvPython;
} else if (process.platform !== "win32") {
  DEV_PYTHON_CMD = "python3";
}

// ── GLOBALS ──
const IS_PACKAGED = app.isPackaged;

function resolveAppIconPath() {
  const resourceIcon = process.platform === "win32" ? "icon.ico" : "icon.png";
  const candidates = IS_PACKAGED
    ? [
        path.join(process.resourcesPath, resourceIcon),
        path.join(process.resourcesPath, "icon.png"),
      ]
    : [
        path.join(__dirname, "..", "build-resources", resourceIcon),
        path.join(__dirname, "..", "build-resources", "icon.png"),
      ];
  return candidates.find((candidate) => fs.existsSync(candidate));
}

const APP_ICON_PATH = resolveAppIconPath();

// Fix for dark gradient banding (dithering) on high-DPI / 4K monitors.
// Without this, Electron may use limited color depth which causes
// visible color stepping in dark backgrounds.
app.commandLine.appendSwitch("force-color-profile", "srgb");

// Register a custom protocol for serving local files to the renderer.
// The Library tab uses this to load cached thumbnail images from disk
// (stored in %APPDATA%/aio-downloader-ui/thumb-cache/). The renderer
// can't access file:// URLs directly, so we serve them via localfile://.
// MUST be called before app.whenReady().
protocol.registerSchemesAsPrivileged([{
  scheme: "localfile",
  privileges: {
    secure: true,
    supportFetchAPI: true,
    stream: true,
    corsEnabled: true,
  },
}]);

let mainWindow = null;
let setupWindow = null;
let runsHost = null; // core/runs-host.js: the live download processes (created before the core starts)
let engineHost = null; // core/engine-host.js: the live engine operations (same lifetime)
// Folders the core leases for a library delete/merge ("library.leases" events;
// aio_core/queue.py acquire_lease): Device Sync's busy check counts them.
let coreLeases = [];
// The core's update sweep is running ("updates.sweep" events; aio_core/updates.py).
// Device Sync's isCheckAllRunning reads it synchronously. False while the core
// restarts: main kills every engine op then, so no sweep survives it.
let coreSweepRunning = false;
let coreSearcher = null;
// Set once startup finished (the core is up, the queue restored, Device Sync
// initialised): a second launch may then re-create a closed main window.
let startupDone = false;
// The first-run wizard finished: its window closes before the main one exists
// (the core starts in between), which must not read as "the user quit".
let setupFinished = false;
// The saved pythonCmd could not start the core at launch, so this session's core
// runs on the default one (grep startCoreAtLaunch).
let coreIgnoresSavedPython = false;
let coreClient = null;
const coreMirror = new CoreMirror();
let currentSetup = null;  // The PythonSetup instance (only during first-run)

// These are computed after app.whenReady() because app.getPath()
// needs the app to be fully initialized first.
let pythonEnvDir = null;     // Where the downloaded Python lives
let pythonSrcDir = null;     // Where aio-dl.py + sites/ ship (read-only)
let playwrightDir = null;    // Where Playwright's Chromium is stored
let vcRuntimeDir = null;     // Where bundled MSVC++ runtime DLLs ship (read-only).
                             // Setup copies these into the embed Python dir so
                             // C++ extensions like greenlet (playwright dep) can
                             // load. Without this, _greenlet.pyd → "DLL load
                             // failed" because Python embed distro lacks
                             // MSVCP140.dll. Only relevant in packaged mode.

// The resolved paths used for spawning downloads.
// In packaged mode these point to the bundled/downloaded Python.
// In dev mode they point to your system Python.
let defaultPythonCmd = DEV_PYTHON_CMD;
let defaultScriptPath = DEV_SCRIPT_PATH;
let defaultWorkingDir = DEV_WORKING_DIR;

// Quit-confirmation gate. The mainWindow "close" listener (createWindow)
// preventDefaults while a download is actually RUNNING and asks the renderer
// (src/components/ConfirmQuitDialog.jsx) instead of using
// dialog.showMessageBox — a native modal breaks Electron's renderer focus/
// input handling, which is why every confirmation in this app is a React
// affordance (see ResumeBar.jsx's hand-rolled delete confirm).
// quitConfirmed short-circuits the listener once the user (or the safety
// valve, or the silent-update path) has answered. Module-scoped because the
// listener in createWindow() and the IPC handlers in setupIPC() share them.
let quitConfirmed = false;
let quitSafetyTimer = null;

function clearQuitSafetyTimer() {
  if (quitSafetyTimer) {
    clearTimeout(quitSafetyTimer);
    quitSafetyTimer = null;
  }
}

// ── PATH COMPUTATION ──

function computePaths() {
  if (IS_PACKAGED) {
    // Python runtime: downloaded on first run into user's app data folder.
    // This folder persists across app updates and is writable.
    pythonEnvDir = path.join(app.getPath("userData"), "python-env");
    playwrightDir = path.join(pythonEnvDir, "playwright-browsers");

    // Python source: aio-dl.py + sites/ ship inside the installer as
    // "extraResources". They live in the app's resources/ folder (read-only).
    pythonSrcDir = path.join(process.resourcesPath, "python-src");

    // VC++ runtime DLLs (msvcp140, vcruntime140_1, etc.) ship as a separate
    // extraResources entry — see package.json. Setup copies them next to
    // python.exe so C++-using extensions (greenlet primarily) can load.
    vcRuntimeDir = path.join(process.resourcesPath, "vcruntime");

    // The embedded Python is inside the python-env folder. Layout differs:
    //   Windows (python.org embed):  <env>/python/python.exe
    //   Unix (python-build-standalone install_only): <env>/python/bin/python3
    // setup.js's pythonExe getter follows the same convention.
    if (process.platform === "win32") {
      defaultPythonCmd = path.join(pythonEnvDir, "python", "python.exe");
    } else {
      defaultPythonCmd = path.join(pythonEnvDir, "python", "bin", "python3");
    }

    // aio-dl.py is shipped with the app (not in the env folder)
    defaultScriptPath = path.join(pythonSrcDir, "aio-dl.py");

    // Comics are saved to the user's Documents folder (not inside the
    // app install directory, because that's read-only).
    defaultWorkingDir = path.join(app.getPath("documents"), "AIO Downloader");
  }
  // In dev mode, the defaults set above are used as-is.
}

function getConfiguredOutputRoot(workingDir) {
  const root = workingDir || defaultWorkingDir;
  let outputDir = process.env.AIO_OUTPUT_DIR || "manga";
  try {
    const configPath = path.join(root, "aio_config.json");
    if (!process.env.AIO_OUTPUT_DIR && fs.existsSync(configPath)) {
      const config = JSON.parse(fs.readFileSync(configPath, "utf8"));
      if (config && typeof config.output_dir === "string" && config.output_dir.trim()) {
        outputDir = config.output_dir.trim();
      }
    }
  } catch {}
  return path.isAbsolute(outputDir) ? outputDir : path.join(root, outputDir);
}


/**
 * Ensure the python-src directory is in the embedded Python's ._pth file.
 *
 * WHY THIS IS NEEDED (Windows embed only):
 *   The embeddable Python ships with a ._pth file (e.g. python313._pth)
 *   that completely controls sys.path. When this file exists, Python
 *   IGNORES the PYTHONPATH environment variable entirely. The cwd is
 *   set to the user's output folder (Documents/AIO Downloader), but
 *   aio-dl.py needs to import from sites/ which is in resources/python-src/.
 *   Without adding that path to ._pth, you get:
 *     ModuleNotFoundError: No module named 'sites'
 *
 * This runs on every startup (not just first-run setup) because the app
 * install path can change on updates and the ._pth file persists in the
 * separate python-env folder.
 *
 * NO-OP ON UNIX:
 *   python-build-standalone uses a normal site-packages layout with no
 *   ._pth file — standard CPython sys.path discovery applies, which
 *   respects PYTHONPATH. We set PYTHONPATH=pythonSrcDir at spawn time
 *   in initRunsHost() (runs, engine operations and the core) instead.
 */
function ensurePythonSrcInPth() {
  if (process.platform !== "win32") return;
  if (!IS_PACKAGED || !pythonSrcDir) return;

  const pythonDir = path.join(pythonEnvDir, "python");
  if (!fs.existsSync(pythonDir)) return;

  try {
    const files = fs.readdirSync(pythonDir);
    const pthFile = files.find((f) => /^python\d+\._pth$/.test(f));
    if (!pthFile) return;

    const pthPath = path.join(pythonDir, pthFile);
    let content = fs.readFileSync(pthPath, "utf8");

    // Check if python-src path is already present (exact match)
    if (content.includes(pythonSrcDir)) return;

    // Remove any old/stale python-src lines (from previous install locations)
    const lines = content.split("\n").filter(
      (line) => !line.includes("python-src")
    );

    // Add the current python-src path
    lines.push(pythonSrcDir);
    content = lines.join("\n") + "\n";

    fs.writeFileSync(pthPath, content);
    console.log(`Added python-src to ${pthFile}: ${pythonSrcDir}`);
  } catch (err) {
    console.error("Failed to update ._pth file:", err.message);
  }
}

// ============================================================
// HELPER: resolve the spawn paths (python / script / workingDir)
// ============================================================
//
// Both hosts that spawn aio-dl.py (core/runs-host.js, core/engine-host.js; their
// getSpawnPaths) resolve the same three paths from saved settings, each falling
// back to the runtime-computed default
// when the saved value is empty/missing. The empty-string fallback is
// load-bearing: get-settings deliberately does NOT merge the resolved
// paths, and the renderer saves "" for un-customized fields — so
// `settings.X || defaultX` is the ONLY place the default gets applied on
// the spawn side (see the get-settings handler's comment + core/host-settings.js
// filterVolatilePaths for the AppImage/Gatekeeper stale-path story).
// Kept as one helper so all spawn sites stay in lockstep; callers that
// only need workingDir just destructure that field.
function resolveSpawnPaths(settings) {
  return {
    pythonCmd: settings.pythonCmd || defaultPythonCmd,
    scriptPath: settings.scriptPath || defaultScriptPath,
    workingDir: settings.workingDir || defaultWorkingDir,
  };
}

// ============================================================
// HELPER: build the extra environment for a spawned Python process
// ============================================================
//
// PLAYWRIGHT_BROWSERS_PATH (all platforms, packaged only): points
// patchright at the bundled Chromium that setup.js downloaded, so the
// Playwright-driven handlers don't re-download into a system path. Gated on
// fs.existsSync(playwrightDir) — if the browser dir isn't on disk yet
// (setup incomplete), we DON'T pin a nonexistent path and let patchright
// fall back to its own resolution.
//
// PYTHONPATH (packaged Unix only): puts resources/python-src/ on sys.path
// so aio-dl.py can `import sites` / `import aio_search_cli`. On Windows the
// embed Python ignores PYTHONPATH and ensurePythonSrcInPth() writes the
// path into ._pth instead.
//
// RunsHost (core/runs-host.js) and EngineHost add PYTHONUNBUFFERED
// at spawn themselves. NOTE: this is deliberately NOT the same env as
// metadata_cli.py's (initRunsHost metadataEnv), which sets an unconditional
// PYTHONPATH=<script dir> and no Playwright var.
function buildPythonEnv() {
  const env = {};
  if (IS_PACKAGED && playwrightDir && fs.existsSync(playwrightDir)) {
    env.PLAYWRIGHT_BROWSERS_PATH = playwrightDir;
  }
  if (IS_PACKAGED && process.platform !== "win32" && pythonSrcDir) {
    env.PYTHONPATH = pythonSrcDir;
  }
  return env;
}

// ============================================================
// HELPER: send IPC message to a window
// ============================================================

function sendToWindow(win, channel, data) {
  if (win && !win.isDestroyed()) {
    win.webContents.send(channel, data);
  }
}

function sendToUI(channel, data) {
  sendToWindow(mainWindow, channel, data);
}

// Device Sync library hook: debounced re-plan of connected targets. Never
// throws, so it's safe inside handlers whose answer must not change.
function notifySyncLibraryChanged(reason) {
  try {
    deviceSync?.notifyLibraryChanged(reason);
  } catch (e) {
    console.error("[deviceSync] notifyLibraryChanged", e);
  }
}

// ============================================================
// SETUP WIZARD (first-run only)
// ============================================================

/**
 * Opens the setup window and runs PythonSetup.
 * Returns a Promise that resolves when setup is complete.
 * The user can click "Retry" if a step fails.
 */
function runSetupFlow() {
  return new Promise((resolve) => {
    // Create the setup window. Sized to fit the full error+buttons+log-toggle
    // chain even when an error message is long — at 420px the log toggle was
    // pushed off-screen on long errors (e.g. the MSVCP140 DLL ImportError),
    // leaving the user unable to expand the log panel.
    setupWindow = new BrowserWindow({
      width: 540,
      height: 580,
      resizable: false,
      maximizable: false,
      frame: false,  // We draw our own title bar in setup.html
      icon: APP_ICON_PATH,
      backgroundColor: "#0f1117",
      webPreferences: {
        preload: path.join(__dirname, "preload.js"),
        contextIsolation: true,
        nodeIntegration: false,
      },
    });

    setupWindow.loadFile(path.join(__dirname, "setup.html"));

    // Function that creates a PythonSetup instance and runs it.
    // Called on first load and again if the user clicks "Retry".
    const startSetup = () => {
      currentSetup = new PythonSetup({
        envDir: pythonEnvDir,
        // pythonSrcDir is passed so setup.js can (a) add it to ._pth during
        // _configurePython and (b) run the end-to-end smoke test that imports
        // `sites` and `aio_search_cli` from the bundle. ensurePythonSrcInPth()
        // also runs on every launch — this setup-time write just bootstraps
        // it for the first-run smoke test.
        pythonSrcDir,
        // vcRuntimeDir holds the bundled MSVC++ runtime DLLs (msvcp140 etc.).
        // setup.js copies these next to the embed python.exe so C++-using
        // extensions (greenlet → playwright path) load successfully. Without
        // this, _greenlet.pyd fails with "DLL load failed" because Python's
        // embed distro doesn't ship MSVCP140.dll.
        vcRuntimeDir,
        requirementsPath: path.join(pythonSrcDir, "requirements.txt"),

        // Forward progress to the setup window
        onStep: (data) => sendToWindow(setupWindow, "setup-step", data),
        onLog: (line) => sendToWindow(setupWindow, "setup-log", line),
        onProgress: (pct) => sendToWindow(setupWindow, "setup-progress", pct),

        onComplete: () => {
          setupFinished = true;
          sendToWindow(setupWindow, "setup-complete");
          // Give the user a moment to see "Setup complete!" before switching
          setTimeout(() => {
            if (setupWindow && !setupWindow.isDestroyed()) {
              setupWindow.close();
              setupWindow = null;
            }
            currentSetup = null;
            resolve();
          }, 2000);
        },

        onError: (msg) => {
          // Show the error in the setup window — user can click Retry
          sendToWindow(setupWindow, "setup-error", msg);
        },
      });

      currentSetup.run();
    };

    // Store for the retry-setup IPC handler
    ipcMain.removeHandler("retry-setup");
    ipcMain.handle("retry-setup", async () => {
      startSetup();
    });

    // Start setup once the window has finished loading
    setupWindow.webContents.on("did-finish-load", () => {
      startSetup();
    });

    // If the user closes the setup window, quit the app
    setupWindow.on("closed", () => {
      setupWindow = null;
      // If setup isn't complete yet, quit
      if (!isSetupComplete(pythonEnvDir)) {
        app.quit();
      }
    });
  });
}

// ============================================================
// MAIN WINDOW
// ============================================================

// ── Which renderer the main window loads ──
// The Vite dev server ONLY when the app is unpackaged AND AIO_DEV_SERVER_URL
// names it; everything else loads dist/index.html. `npm run electron:dev`
// (scripts/electron-dev.js) starts Vite and sets the variable to the port Vite
// actually bound. A bare `electron .` next to a hand-started `npm run dev`
// therefore loads dist: set AIO_DEV_SERVER_URL or use electron:dev.
// Why not the old "unpackaged → try localhost:5173, fall back to dist": any
// Vite on 5173, e.g. another checkout's, was loaded silently instead of this
// build, so the E2E harnesses (tools/_e2e_*.js) tested the wrong code, and
// electron:preview (NODE_ENV=production) never previewed dist. NODE_ENV no
// longer picks the renderer.
// Localhost only: the preload exposes powerful IPC to whatever this window
// loads, so the URL must never name another machine (the window's own
// navigation is guarded too: guardNavigation).
// Returns the URL to load, or null for dist.
function devServerUrl() {
  const raw = process.env.AIO_DEV_SERVER_URL;
  if (!raw) {
    if (process.env.NODE_ENV === "development" && !IS_PACKAGED) {
      console.warn("[main] NODE_ENV=development without AIO_DEV_SERVER_URL: loading dist. `npm run electron:dev` runs the dev server.");
    }
    return null;
  }
  if (IS_PACKAGED) {
    console.warn("[main] AIO_DEV_SERVER_URL is ignored in a packaged app");
    return null;
  }
  let u;
  try {
    u = new URL(raw);
  } catch {
    console.error(`[main] AIO_DEV_SERVER_URL is not a URL (${raw}); loading dist`);
    return null;
  }
  // WHATWG URL keeps the brackets on an IPv6 hostname.
  const localHost = ["localhost", "127.0.0.1", "[::1]"].includes(u.hostname);
  if (!/^https?:$/.test(u.protocol) || !localHost) {
    console.error(`[main] AIO_DEV_SERVER_URL must be http(s) on localhost (${raw}); loading dist`);
    return null;
  }
  return u.href;
}

// Shown instead of a blank window when an unpackaged run has no build.
const MISSING_DIST_HTML =
  "<!doctype html><meta charset=utf-8><title>No build</title>" +
  "<body style='font:14px sans-serif;padding:2em'><h2>No renderer build</h2>" +
  "<p><code>UI-source/dist/index.html</code> is missing. Run <code>npm run build</code>, " +
  "or <code>npm run electron:dev</code> for the dev server.</p>";

// Only http(s) leaves the app, and only to the system browser.
function openExternalUrl(url) {
  let u;
  try {
    u = new URL(String(url));
  } catch {
    return { ok: false, error: "Not a valid web address." };
  }
  if (u.protocol !== "http:" && u.protocol !== "https:") {
    return { ok: false, error: `Only web links open in the browser (got ${u.protocol}).` };
  }
  shell.openExternal(u.href).catch((err) => console.warn(`[main] openExternal ${u.href}: ${err.message}`));
  return { ok: true };
}

// The main window never shows anything but the renderer (plan §16.6). A
// window.open or a target=_blank link would otherwise open an external page in a
// bare app window (S0 R11: such a child gets no preload API, so this is about
// where the page shows, not a hole), and a plain link click would replace the
// renderer itself. Both go to the browser instead. A navigation to the same
// document (the dev server's own reload, a hash change) is left alone.
function guardNavigation(contents) {
  contents.setWindowOpenHandler(({ url }) => {
    openExternalUrl(url);
    return { action: "deny" };
  });
  contents.on("will-navigate", (event, url) => {
    let current;
    let next;
    try {
      current = new URL(contents.getURL());
      next = new URL(url);
    } catch {
      event.preventDefault();
      return;
    }
    if (next.origin === current.origin && next.pathname === current.pathname) return;
    event.preventDefault();
    openExternalUrl(url);
  });
}

function createWindow() {
  mainWindow = new BrowserWindow({
    width: 1100,
    height: 750,
    minWidth: 800,
    minHeight: 550,
    frame: true,
    icon: APP_ICON_PATH,
    backgroundColor: nativeTheme.shouldUseDarkColors ? "#181b22" : "#fafafa",
    webPreferences: {
      preload: path.join(__dirname, "preload.js"),
      nodeIntegration: false,
      contextIsolation: true,
    },
  });

  // Dev server or dist: see devServerUrl. No silent fallback from one to the
  // other — a failed dev load stays visible and logged. The URL is logged on
  // every load; tools/_e2e_launch.js asserts the same thing from the outside.
  mainWindow.webContents.on("did-finish-load", () => {
    console.log(`[main] renderer: ${mainWindow.webContents.getURL()}`);
  });
  guardNavigation(mainWindow.webContents);
  const devUrl = devServerUrl();
  const distIndex = path.join(__dirname, "..", "dist", "index.html");
  if (devUrl) {
    mainWindow.loadURL(devUrl).catch((err) => {
      console.error(`[main] dev server ${devUrl} failed to load: ${err.message}`);
    });
  } else if (fs.existsSync(distIndex)) {
    mainWindow.loadFile(distIndex);
  } else {
    console.error(`[main] ${distIndex} is missing; run npm run build`);
    mainWindow.loadURL("data:text/html;charset=utf-8," + encodeURIComponent(MISSING_DIST_HTML));
  }

  // ── Confirm on close while a download is running ──
  // ONLY when something is actively running. Queued items now survive the
  // close (download_queue.json, aio_core/store/queue_snapshot.py), so a backlog is not worth a
  // prompt, and prompting on it would fire on nearly every close while a queue
  // drains. See the quitConfirmed declaration for why this is a renderer
  // dialog rather than dialog.showMessageBox.
  // Device Sync asks only while an apply, prune or rename runs; a plan or
  // verify is just cancelled by the quit (sync/contract.js QUIT_ASK_PHASES).
  // payload.sync is {target, phase, unit, done, total} or null (service.js
  // quitInfo); `running` keeps its shape, and ConfirmQuitDialog renders both.
  mainWindow.on("close", (e) => {
    if (quitConfirmed) return;
    const downloadsRunning = !!runsHost && runsHost.runningCount() > 0;
    let syncAsk = false;
    try {
      syncAsk = !!deviceSync?.needsQuitAsk();
    } catch {}
    if (!downloadsRunning && !syncAsk) return;
    e.preventDefault();
    let sync = null;
    try {
      sync = syncAsk ? deviceSync.quitInfo() : null;
    } catch {}
    sendToUI("confirm-quit", { running: runsHost?.getRunning() ?? [], sync });
    // Safety valve: a wedged renderer (crashed React tree, blocked main thread)
    // must never leave the window un-closable. 15s is far longer than the
    // dialog needs to paint, and "quit:cancel" clears it the moment the user
    // actually answers.
    clearQuitSafetyTimer();
    quitSafetyTimer = setTimeout(() => {
      quitSafetyTimer = null;
      quitConfirmed = true;
      if (mainWindow && !mainWindow.isDestroyed()) mainWindow.close();
    }, 15_000);
  });

  applyTheme();
  nativeTheme.on("updated", applyTheme);
}

function applyTheme() {
  if (!mainWindow || mainWindow.isDestroyed()) return;
  const isDark = nativeTheme.shouldUseDarkColors;
  mainWindow.webContents.executeJavaScript(
    `document.documentElement.classList.${isDark ? "add" : "remove"}("dark")`
  );
  sendToUI("theme-changed", isDark ? "dark" : "light");
}

// ============================================================
// DOWNLOAD RUNS + SEARCH INITIALIZATION
// ============================================================

/**
 * Runs host, before coreClient.start(): every handshake (start() and each
 * restart) ends with runsHost.adopt, so the core is "ready" only once it holds
 * the live runs — and, at launch, the restored queue, before the window opens
 * (D-P2-5). The core may ask for a start as soon as that adopt lands.
 * extraEnv = buildPythonEnv() (PLAYWRIGHT_BROWSERS_PATH + Unix PYTHONPATH);
 * runs-host adds PYTHONUNBUFFERED at spawn.
 */
function initRunsHost() {
  runsHost = new RunsHost({
    sendToUI,
    extraEnv: buildPythonEnv(),
    core: coreClient,
    workingDirDefault: defaultWorkingDir,
    getSpawnPaths: () => resolveSpawnPaths(coreMirror.settings()),
  });
  // metadata_cli.py always runs from the app's own sources (never a user-set
  // scriptPath) with only PYTHONPATH added, as before P3.
  const ownSrc = path.dirname(defaultScriptPath);
  engineHost = new EngineHost({
    core: coreClient,
    getSpawnPaths: () => resolveSpawnPaths(coreMirror.settings()),
    extraEnv: buildPythonEnv(),
    metadataScript: path.join(ownSrc, "metadata_cli.py"),
    metadataEnv: { PYTHONPATH: ownSrc },
  });
  coreClient.setHostMethods({ ...runsHost.hostMethods(), ...engineHost.hostMethods(), ...libraryHostMethods() });
  coreClient.setOnConnect((send) => runsHost.adopt(send));
  // Core events with a renderer channel (contract.gen.js CORE_EVENT_CHANNELS)
  // go out unchanged; a finished run or a core-side library write re-plans Device Sync.
  coreClient.on("event", (method, params) => {
    const channel = CORE_EVENT_CHANNELS[method];
    if (channel) sendToUI(channel, params);
    if (method === "runs.complete") notifySyncLibraryChanged("download");
    if (method === "library.changed") notifySyncLibraryChanged(params?.reason || "core");
    if (method === "library.leases") coreLeases = Array.isArray(params?.leases) ? params.leases : [];
    if (method === "updates.sweep") coreSweepRunning = !!params?.running;
  });
  // opDoneAll: the core that accepted the renderer's long operations is gone
  // and will never answer them. Its engine ops die (nothing is adopted: they
  // are cheap to redo) and every accepted waiter fails (aio-api.gen.js coreLong).
  coreClient.on("state", (state) => {
    // The renderer's core banner (src/hooks/useCoreStatus.js) follows these.
    if (state === "restarting" || state === "failed" || state === "ready") {
      sendToUI("aio:core-state", { state, error: state === "failed" ? coreClient.lastError : null });
    }
    if (state !== "restarting" && state !== "failed") return;
    coreSweepRunning = false;
    coreLeases = []; // they lived in that core's memory; the next one starts with none
    engineHost.killAll().catch(() => {});
    sendToUI("aio:op-done", { all: true, error: "the app core restarted; please try again" });
  });
}

/**
 * Device Sync's quit hook (cancel the job, wait <= 5 s, flush) as a promise
 * that can't throw synchronously. Its callers build
 * Promise.allSettled([stopRunsForQuit(), syncShutdownForQuit()]); a
 * synchronous throw while that array is built would skip the await, so the
 * core would shut down before the killed downloads' cancellations reach
 * history (tools/_smoke_device_sync_dev.js --faults hostsync).
 */
function syncShutdownForQuit() {
  return Promise.resolve().then(() => deviceSync?.shutdown({ timeoutMs: 5000 }));
}

/**
 * Quit sequence for downloads (window-all-closed, apply-now, reinstall-python;
 * D-P2-7): the host refuses new starts, the core stops advancing the queue and
 * keeps the killed runs as resumable, then every process dies (≤5 s). Each
 * kill's exit report is an in-flight core call, which coreClient.shutdown()
 * waits for, so history records the cancellations.
 */
async function stopRunsForQuit() {
  runsHost?.setQuitting();
  engineHost?.setQuitting();
  if (coreClient?.state === "ready") {
    try {
      await coreClient.call("core.runs.quitting", {}, { timeoutMs: 3000 });
    } catch (e) {
      console.error("[runs] core.runs.quitting", e.message);
    }
  }
  // Engine ops (checks, searches, sign-in, metadata) are cheap to redo: kill them
  // alongside the downloads, both bounded at 5 s.
  await Promise.allSettled([runsHost?.cancelAll(), engineHost?.killAll()]);
}

// ============================================================
// IPC HANDLERS
// ============================================================

function setupIPC() {
  // ── Get settings ──
  // Returns ONLY what was actually saved on disk plus the resolved keys listed
  // in the last paragraph; never the resolved paths.
  //
  // CRITICAL: This handler used to merge defaultPythonCmd / defaultScriptPath
  // / defaultWorkingDir into the response. That round-trip caused AppImage
  // (random /tmp/.mount_*/ paths), macOS Gatekeeper App Translocation, and
  // .app-launched-from-DMG users to persist volatile paths to settings.json
  // — paths that no longer existed on the next launch and produced ENOENT
  // on every spawn. The renderer now hydrates the path FIELDS from the new
  // get-resolved-paths IPC below; when settings.json has an empty/missing
  // value, every existing spawn site falls back to defaultX via
  // `settings.X || defaultX` (empty string is falsy), so the consumer side
  // works unchanged. See core/host-settings.js filterVolatilePaths for the defense-in-depth
  // write-side volatile-path filter that prevents the regression from
  // re-emerging via a future code path that does happen to send a stale
  // path back.
  //
  // Since P1 the core resolves the core keys (aio_core/store/settings_schema.py
  // resolve_for_renderer: defaults, verboseAlways, appAutoUpdate,
  // logUpdateInterval) and main adds only host keys: Device Sync's resolved
  // keys and isPackaged.
  ipcMain.handle("get-settings", async () => {
    const resolved = await coreClient.call("core.settings.get");
    const saved = coreMirror.settings();
    let syncKeys = {};
    try {
      syncKeys = syncSettingsForRenderer(saved);
    } catch (e) {
      console.error("[deviceSync] get-settings", e);
    }
    return {
      ...resolved,
      // Device Sync's eight global keys, resolved like appAutoUpdate (no
      // phantom dirty count on first launch). Owner: sync/sync-settings.js
      // SYNC_SETTING_SPECS. They never overlap the core-resolved keys.
      ...syncKeys,
      // appAutoUpdate's opt-OUT resolution now lives in the core
      // (resolve_for_renderer); the updater below still reads `!== false` off
      // the raw mirror, which is the same rule.
      isPackaged: IS_PACKAGED,
      // NOTE: intentionally NOT merging pythonCmd / scriptPath / workingDir.
      // The renderer calls get-resolved-paths separately for display, and
      // saves an empty string when the user hasn't customized those fields.
    };
  });

  // ── Get resolved paths (display only) ──
  // Returns the currently-resolved Python command, aio-dl.py script path,
  // and working directory. The renderer uses these for placeholder text
  // in the Settings UI so users see what's auto-resolved without those
  // values getting saved to settings.json. Pure-read; no side effects.
  // This handler is the structural fix to the AppImage / Gatekeeper
  // App Translocation / DMG-direct stale-path bug — see get-settings
  // above for the full story.
  ipcMain.handle("get-resolved-paths", async () => {
    return {
      pythonCmd: defaultPythonCmd,
      scriptPath: defaultScriptPath,
      workingDir: defaultWorkingDir,
    };
  });

  // ── Save settings ──
  // Host-section validation first (core/host-settings.js filterVolatilePaths
  // rejects volatile spawn paths even if main.js / the renderer regress), then
  // the core merges and writes. A failed write answers {ok:false, error}
  // instead of the old unconditional {ok:true}.
  ipcMain.handle("save-settings", async (_event, newSettings) => {
    let saved;
    try {
      saved = await coreClient.call("core.settings.save", { patch: filterVolatilePaths(newSettings || {}) });
    } catch (e) {
      console.error("[settings] save failed", e);
      return { ok: false, error: e.message };
    }
    coreMirror.apply(saved.stored, saved.seq);
    // Live-sync the app self-updater with the (post-merge) saved prefs:
    // enabling arms a check immediately, disabling also flips
    // autoInstallOnAppQuit off so a downloaded update won't install on
    // quit after an opt-out, and a maturity-delay change re-evaluates a
    // deferred release. See electron/updater.js:applySettings.
    const merged = coreMirror.settings();
    appUpdater.applySettings({
      // `!== false` — opt-OUT. Must match the get-settings resolution above
      // and the initAppUpdater call at startup; updater.js itself only ever
      // sees a resolved boolean.
      enabled: merged.appAutoUpdate !== false,
      delayDays: merged.appUpdateDelayDays,
    });
    // Fire-and-forget with its own catch: a sync defect never turns a
    // successful save into a rejected IPC call. Starts or stops the monitor
    // and pre-warm; turning sync off cancels a running job first.
    try {
      Promise.resolve(deviceSync?.applySettings(merged)).catch((e) => console.error("[deviceSync] applySettings", e));
    } catch (e) {
      console.error("[deviceSync] applySettings", e);
    }
    return { ok: true };
  });

  // Starting, resuming, queueing, scanning and deleting resumable folders are
  // core-owned since P2 (renderer → "aio:core" → aio_core/downloads.py; the
  // core asks runsHost to spawn). Only Stop stays here: it must work while the
  // core restarts, and the host owns the process.
  ipcMain.handle("cancel-download", async (_event, downloadId) => {
    return runsHost ? runsHost.cancel(downloadId) : { ok: true, known: false };
  });

  // Cross-site search is core-owned since P3 S5 (renderer → "aio:core" →
  // aio_core/search.py; the core asks engineHost to run it).

  // getHistory, the downloads view/queue intents, scanResumable and deleteTemp
  // are core-owned: the renderer reaches them through "aio:core"
  // (core/router.js), not channels here.

  // ── Quit confirmation (ConfirmQuitDialog.jsx) ──
  // The window "close" listener in createWindow() preventDefaults while a
  // download is running and pushes "confirm-quit"; these two are the answers.
  // The reinstall-python handler is deliberately UNAFFECTED: it uses
  // app.exit(0), which tears the process down without ever emitting a window
  // "close" event, so no prompt can appear there.
  ipcMain.handle("quit:confirm", async () => {
    clearQuitSafetyTimer();
    quitConfirmed = true;
    if (mainWindow && !mainWindow.isDestroyed()) mainWindow.close();
    return { ok: true };
  });

  ipcMain.handle("quit:cancel", async () => {
    clearQuitSafetyTimer();
    return { ok: true };
  });

  // ── Reveal a folder in the OS file manager (Explorer / Finder / Files) ──
  ipcMain.handle("open-folder", async (_event, folderPath) => {
    shell.openPath(folderPath);
    return { ok: true };
  });

  // ── Folder picker dialog ──
  ipcMain.handle("pick-folder", async () => {
    const result = await dialog.showOpenDialog(mainWindow, {
      properties: ["openDirectory"],
    });
    if (result.canceled) return null;
    return result.filePaths[0];
  });

  // ── File picker dialog ──
  ipcMain.handle("pick-file", async (_event, filters) => {
    const result = await dialog.showOpenDialog(mainWindow, {
      properties: ["openFile"],
      filters: filters || [{ name: "Python Scripts", extensions: ["py"] }],
    });
    if (result.canceled) return null;
    return result.filePaths[0];
  });

  // metadata:read / metadata:update and comix:login moved to the core in P3
  // (aio_core/ops.py, run by core/engine-host.js).

  // scan-library moved to the core in P3 (aio_core/library/service.py); the
  // host serves its collation and PDF thumbnails (core/library-host.js).

  // A question waits for the user (contract.py requestAttention). macOS keeps bouncing until
  // the app is activated by itself; a flashing button has to be told to stop.
  const calm = new WeakSet(); // windows that already stop flashing on focus
  ipcMain.handle("request-attention", async () => {
    const win = mainWindow;
    if (!win || win.isDestroyed() || win.isFocused()) return { ok: false };
    if (process.platform === "darwin") {
      app.dock?.bounce("critical");
    } else {
      if (!calm.has(win)) {
        calm.add(win);
        win.on("focus", () => win.flashFrame(false));
      }
      win.flashFrame(true);
    }
    return { ok: true };
  });

  // ── Open a web link in the system browser (renderer "Source" buttons etc.) ──
  ipcMain.handle("open-external", async (_event, url) => openExternalUrl(url));

  // ── Open a file with the system default app (e.g. PDF reader) ──
  ipcMain.handle("open-file", async (_event, filePath) => {
    const result = await shell.openPath(filePath);
    // shell.openPath returns "" on success, or an error string
    return { ok: !result, error: result || undefined };
  });

  // ── Delete a series folder from the library ──
  // delete-series moved to the core in P3 S3 (aio_core/library/writes.py delete:
  // library containment, no links, a folder lease that waits out downloads).

  // site-capabilities moved to the core in P3 (aio_core/ops.py: cached per core session).

  // check-for-updates, check-all-updates, get-update-check-state and
  // cancel-check-all-updates moved to the core in P3 S4 (aio_core/updates.py: the
  // checks through the engine scheduler, the sweep and its record, persisted across
  // a core restart; the diff is aio_core/library/update_check.py).

  // set-chapters-ignored moved to the core in P3 S3 (aio_core/library/writes.py
  // set_ignored: applyIgnored's delta, under the ledger lock aio-dl.py takes).

  // merge-series-folders moved to the core in P3 S3 (aio_core/library/merge.py,
  // run by writes.py merge under a folder lease).

  // save-series-meta moved to the core in P3 S3 (aio_core/library/writes.py save_meta).

  // ── Get system theme ──
  ipcMain.handle("get-theme", async () => {
    return nativeTheme.shouldUseDarkColors ? "dark" : "light";
  });

  // ── Retry a core that gave up (the renderer's boot banner) ──
  // contract restartCore; client.js retry() leaves a working core alone.
  ipcMain.handle("core:restart", async () => coreClient.retry());

  // ── Quit the app (used by setup window's close/quit buttons) ──
  ipcMain.handle("quit-app", async () => {
    app.quit();
  });

  // ── Reinstall Python environment ──
  // Deletes the downloaded Python env and restarts the app.
  // On restart, the app sees no .setup-complete marker and
  // automatically shows the setup wizard again.
  ipcMain.handle("reinstall-python", async () => {
    if (!IS_PACKAGED || !pythonEnvDir) {
      return { ok: false, error: "Only available in installed mode" };
    }

    // Device Sync: refuse during a job; stop find-sources' search tree and
    // wait for it (≤5 s), or rmSync would throw EBUSY on a dying python.exe.
    let syncJob = false;
    try {
      syncJob = !!deviceSync?.isJobRunning();
    } catch {}
    if (syncJob) return { ok: false, error: "A device sync job is running. Cancel it first." };
    try {
      await deviceSync?.cancelFindSources();
    } catch {}

    // Downloads and the core run from the environment about to be deleted
    // (python.exe and DLLs are locked while they run): the quit sequence first
    // (killed runs stay resumable), then the core.
    appQuitting = true;
    quitConfirmed = true;
    await stopRunsForQuit();
    await coreClient?.shutdown();

    // Delete the entire Python environment
    deleteEnv(pythonEnvDir);

    // app.exit() skips before-quit/will-quit but still emits 'quit' —
    // which is where electron-updater's install-on-quit hook lives. A
    // pending downloaded update would silently install WHILE the
    // relaunched app starts (and the installer kills it). Suppress it;
    // the update applies on the next normal exit instead.
    appUpdater.suppressInstallOnQuit();

    // Restart the app — on next launch, setup will re-run
    app.relaunch();
    app.exit(0);
  });

  // ── App self-update (opt-out; electron/updater.js) ──
  // Not the manga chapter checks (aio_core/updates.py). get-status
  // returns the full status snapshot (SettingsTab fetches it on mount,
  // then live-updates from the "app-update-status" push channel).
  ipcMain.handle("app-update:get-status", async () => {
    return appUpdater.getStatus();
  });

  ipcMain.handle("app-update:check-now", async () => {
    return appUpdater.checkNow();
  });

  // Same pre-quit cleanup window-all-closed does: kill running Python
  // children first so they can't outlive Electron and hold tmp_<hid>/
  // locks; the cancelled runs surface in the resume bar on relaunch.
  // Guard BEFORE cancelAll — a spurious invoke with no downloaded update
  // must not kill active downloads for nothing.
  ipcMain.handle("app-update:apply-now", async () => {
    if (appUpdater.getStatus().state !== "downloaded") {
      return { ok: false, reason: "No downloaded update to apply." };
    }
    // Set BEFORE stopRunsForQuit: it bounds itself at 5s, so a stuck child
    // could still be in runs-host's table when quitAndInstall closes the window, and
    // the close listener would answer a user-initiated update with a quit
    // prompt. Explicit here rather than relying on runningCount() hitting 0.
    quitConfirmed = true;
    appQuitting = true;
    // Neither call throws synchronously (syncShutdownForQuit), so the await always happens.
    await Promise.allSettled([stopRunsForQuit(), syncShutdownForQuit()]);
    // The installer replaces python-src, which the core runs from.
    try {
      await coreClient?.shutdown();
    } catch (e) {
      console.error("[apply-now] core shutdown", e);
    }
    return appUpdater.applyNow();
  });
}

// ============================================================
// APP LIFECYCLE
// ============================================================

// Set once the app is on its way out (window-all-closed or any quit path), so
// a second launch arriving during the ≤5 s shutdown wait can't open a window
// that the pending app.quit() would then tear down.
let appQuitting = false;
app.on("before-quit", () => {
  appQuitting = true;
});

// A second launch focuses this instance instead of starting another (see the
// gotSingleInstanceLock declaration). During first-run setup the only window
// is the setup wizard; once startup is done and no window is left (the user
// closed it but the quit is still pending) it re-creates the main window, so
// a second launch never just vanishes.
app.on("second-instance", () => {
  try {
    const win = (mainWindow && !mainWindow.isDestroyed() ? mainWindow : null) || BrowserWindow.getAllWindows()[0] || null;
    if (win) {
      if (win.isMinimized()) win.restore();
      win.show();
      win.focus();
      return;
    }
    if (app.isReady() && startupDone && !appQuitting) createWindow();
  } catch (e) {
    console.error("[second-instance]", e);
  }
});

app.whenReady().then(async () => {
  // An app.quit() before ready only defers shutdown; ready still resolves.
  if (!gotSingleInstanceLock) return;

  if (process.platform === "darwin" && APP_ICON_PATH && app.dock) {
    app.dock.setIcon(APP_ICON_PATH);
  }

  // Compute all paths now that the app is ready
  computePaths();

  // ── Register custom protocol handler ──
  // Serves local files to the renderer via localfile:// URLs.
  // URL format: localfile:///C:/Users/legoc/manga/Title/file.pdf
  protocol.handle("localfile", (request) => {
    const url = new URL(request.url);
    let filePath = decodeURIComponent(url.pathname);
    // On Windows, URL pathname has an extra leading slash: /C:/path
    if (process.platform === "win32" && filePath.startsWith("/")) {
      filePath = filePath.substring(1);
    }
    return net.fetch(pathToFileURL(filePath).href);
  });

  // ── Covers only their own site's pages can show ──
  // Send the site's Referer, and drop the response header that makes Chromium
  // refuse the image. The table is the contract's (COVER_REFERERS), shared with
  // Android's UiPage.
  const coverFilter = { urls: COVER_REFERERS.map(([suffix]) => `*://*.${suffix}/*`) };
  session.defaultSession.webRequest.onHeadersReceived(coverFilter, (details, callback) => {
    if (details.resourceType !== "image") return callback({});
    const responseHeaders = Object.fromEntries(
      Object.entries(details.responseHeaders || {}).filter(([k]) => k.toLowerCase() !== "cross-origin-resource-policy")
    );
    callback({ responseHeaders });
  });
  session.defaultSession.webRequest.onBeforeSendHeaders(
    coverFilter,
    (details, callback) => {
      let host = "";
      try { host = new URL(details.url).hostname; } catch { /* not a URL: no header */ }
      const hit = COVER_REFERERS.find(([suffix]) => host.endsWith(`.${suffix}`));
      if (hit) details.requestHeaders["Referer"] = hit[1];
      callback({ cancel: false, requestHeaders: details.requestHeaders });
    }
  );

  // NOTE: Don't create defaultWorkingDir here — it gets created on-demand
  // when the first download starts (aio-dl.py creates manga/ inside it).
  // Creating it at startup would leave an empty "AIO Downloader" folder
  // in Documents even if setup hasn't finished or the user never downloads.

  // The app core (aio_core) is created now so its IPC router exists before any
  // window, but STARTED only after setup: it runs on the Python environment the
  // first-run wizard installs. Spawn paths come from the mirror once it is
  // filled, before that from the one read-only bootstrap read of settings.json.
  coreClient = new CoreClient({
    userDataDir: app.getPath("userData"),
    mirror: coreMirror,
    getSpawn: () => {
      const saved = coreMirror.filled ? coreMirror.settings() : bootstrapSpawnSettings(app.getPath("userData"));
      const { pythonCmd } = resolveSpawnPaths(coreIgnoresSavedPython ? {} : saved);
      // The core always comes from the app's OWN sources (repo root in dev,
      // python-src packaged), never from a user-set scriptPath: the core must
      // match this build's contract (core.hello checks it). Same rule as
      // metadata_cli.py (initRunsHost). The user's pythonCmd is honoured (the core is stdlib only).
      // PYTHONPATH covers interpreters that don't put cwd on sys.path for -m;
      // the Windows embed Python ignores it and finds python-src via ._pth.
      const coreDir = path.dirname(defaultScriptPath);
      return { pythonCmd, cwd: coreDir, env: { ...buildPythonEnv(), PYTHONPATH: coreDir } };
    },
  });

  // Set up all IPC handlers (both setup and normal download handlers).
  // We do this before the setup window opens so it can send IPC messages.
  setupIPC();
  registerCoreRouter(ipcMain, coreClient);

  // ── FIRST-RUN SETUP ──
  // In packaged mode, check if the Python environment exists.
  // If not, show the setup wizard that downloads everything.
  if (IS_PACKAGED && !isSetupComplete(pythonEnvDir)) {
    await runSetupFlow();
  }

  // ── NORMAL STARTUP ──
  // Ensure the python-src path is in the ._pth file so Python can find
  // the 'sites' module. Runs every startup (not just first-run) because
  // the app install path can change on updates.
  ensurePythonSrcInPth();

  // Everything below reads settings from the mirror, which the core fills.
  // No silent fallback: without the core the app has no settings store.
  initRunsHost();
  try {
    // Resolves after the first adopt: the saved queue is restored (old running
    // entries come back as resume jobs) before any window can show or change it.
    await startCoreAtLaunch();
  } catch (err) {
    console.error("[core] start failed", err);
    dialog.showErrorBox(
      "AIO Downloader could not start",
      `The app core (Python) failed to start, so settings and history are unavailable.\n\n${err.message}`,
    );
    appQuitting = true;
    app.exit(1);
    return;
  }

  coreSearcher = new CoreSearcher({ core: coreClient, engineHost });
  // Device Sync. Window-dependent deps read lazily: the window doesn't exist
  // yet. initDeviceSync throws on a missing/mistyped dep (logged; sync stays
  // off). getLibraryRoot must name the same folder as the core's
  // aio_core/library/root.py.
  if (initDeviceSync) {
    try {
      deviceSync = initDeviceSync({
        ipcMain,
        send: sendToUI,
        userDataDir: path.join(app.getPath("userData"), "sync"),
        getSettings: () => coreMirror.settings(),
        getLibraryRoot: () => getConfiguredOutputRoot(resolveSpawnPaths(coreMirror.settings()).workingDir),
        // A folder the core holds for a delete/merge counts as busy too
        // (aio_core/queue.py acquire_lease; Device Sync matches seriesDir).
        getRunningDownloads: () => [
          ...(runsHost?.getRunning() ?? []),
          ...coreLeases.flatMap((l) => (l.folders || []).map((f) => ({ title: l.reason, url: "", seriesDir: f }))),
        ],
        isCheckAllRunning: () => coreSweepRunning || (engineHost?.hasLive("sweep") ?? false),
        // A Search-tab search the host runs (one queued in the core has no
        // process yet; the core's sync-search lane waits for it anyway).
        isSearchRunning: () => engineHost?.hasLive("search-tab") ?? false,
        makeSearcher: () => coreSearcher,
        onFocus: (cb) => app.on("browser-window-focus", cb),
        isFocused: () => !!BrowserWindow.getFocusedWindow(),
        getWindow: () => mainWindow,
        showSaveDialog: (o) => dialog.showSaveDialog(mainWindow, o),
      });
    } catch (e) {
      console.error("[deviceSync] init failed", e);
    }
  }
  startupDone = true;
  createWindow();
  if (coreIgnoresSavedPython) {
    dialog.showMessageBox(mainWindow, {
      type: "warning",
      title: "Saved Python could not be used",
      message: "The Python set in Settings could not start the app, so the default one is running it.",
      detail: `${coreMirror.settings().pythonCmd}\n\nDownloads still use that path. Clear or correct it in Settings.`,
    }).catch(() => {});
  }

  // App self-update — armed unless the user opted OUT (Settings →
  // General → App Updates) AND this install supports it (packaged
  // Windows NSIS / Linux AppImage). First check runs ~30s post-launch;
  // the require("electron-updater") itself is deferred until then, so
  // startup cost is zero either way. See electron/updater.js. The stored
  // `false` that the old opt-in default wrote for every saving user is
  // cleared once by the v1 settings migration (aio_core/store/settings_schema.py) — without that,
  // `!== false` would leave the whole existing install base off.
  const updaterSettings = coreMirror.settings();
  appUpdater.initAppUpdater({
    enabled: updaterSettings.appAutoUpdate !== false,
    delayDays: updaterSettings.appUpdateDelayDays,
    onStatus: (s) => sendToUI("app-update-status", s),
  });
});

/**
 * Start the core; when a saved pythonCmd can't, once more with the default
 * interpreter. Without that second try a wrong path locked the user out: the app
 * exited at every launch and the field to correct it is inside the app.
 */
async function startCoreAtLaunch() {
  try {
    await coreClient.start();
  } catch (err) {
    const saved = bootstrapSpawnSettings(app.getPath("userData")).pythonCmd;
    if (!saved || saved === defaultPythonCmd) throw err;
    console.error(`[core] could not start with the saved pythonCmd "${saved}"; trying the default`, err);
    coreIgnoresSavedPython = true;
    const r = await coreClient.retry();
    if (!r.ok) throw err;
  }
}

app.on("window-all-closed", async () => {
  if (setupFinished && !startupDone && !appQuitting) return;
  // Wait for in-flight downloads to actually die before quitting. Without
  // the await, fire-and-forget taskkill on Windows lets Python children
  // outlive Electron — if the user immediately relaunches, the orphan
  // children may still hold tmp_<hid>/ lockfiles (resume detection bug).
  // stopRunsForQuit() bounds itself at 5s so a stuck child can't trap quit.
  // Device Sync's shutdown (cancel the job, wait ≤5 s, flush) runs in
  // parallel; allSettled so neither can keep the other from quitting.
  appQuitting = true;
  // Neither call throws synchronously (syncShutdownForQuit), so the await always happens.
  await Promise.allSettled([stopRunsForQuit(), syncShutdownForQuit()]);
  // After the downloads: their cancellations write history through the core.
  try {
    await coreClient?.shutdown();
  } catch (e) {
    console.error("[window-all-closed] core shutdown", e);
  }
  app.quit();
});

// Every quit path ends here, including app.quit() from quit-app / the updater
// and app.exit() from reinstall-python, neither of which emits
// window-all-closed. shutdownNow is synchronous and idempotent.
app.on("quit", () => {
  try {
    deviceSync?.shutdownNow();
  } catch (e) {
    console.error("[deviceSync] shutdownNow", e);
  }
});
