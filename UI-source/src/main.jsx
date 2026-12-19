// First: builds window.electronAPI from the preload's transport (generated from
// aio_core/contract.py) before any component module can read it.
import "../electron/aio-api.gen.js";
import React from "react";
import ReactDOM from "react-dom/client";
import App from "./App";
// Fonts ship inside the bundle on both platforms (plan android-shared-ui §16.9,
// D-F2): no network fetch at startup (the tablet measured ~0.4 s of first paint
// on the old Google Fonts link) and the right faces offline. DM Sans is the
// variable build (weight + optical-size axes; family "DM Sans Variable", used by
// tailwind.config.js and globals.css); JetBrains Mono only in the two weights
// the log panel and UpdatesCenter use.
import "@fontsource-variable/dm-sans/opsz.css";
import "@fontsource-variable/dm-sans/opsz-italic.css";
import "@fontsource/jetbrains-mono/400.css";
import "@fontsource/jetbrains-mono/500.css";
import "./styles/globals.css";
import { installLongPressTitles } from "./lib/longPressTitle";

// Touch screens: a long press shows an element's title (nothing hovers there).
// Before the first render; no React state involved (lib/longPressTitle.js).
installLongPressTitles();

const root = ReactDOM.createRoot(document.getElementById("root"));

// DEV-only Device Sync gallery (src/dev/SyncGallery.jsx). The import sits
// inside the import.meta.env.DEV branch so a production build drops it and
// its fixtures entirely; tools/_check_sync_dist.js greps dist for the
// fixtures' "__aioSyncFixture" marker after a build.
if (import.meta.env.DEV && new URLSearchParams(window.location.search).get("gallery") === "sync") {
  import("./dev/SyncGallery").then(({ default: SyncGallery }) =>
    root.render(
      <React.StrictMode>
        <SyncGallery />
      </React.StrictMode>
    )
  );
} else {
  root.render(
    <React.StrictMode>
      <App />
    </React.StrictMode>
  );
}
