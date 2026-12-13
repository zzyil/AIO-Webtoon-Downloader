"""JSON-file stores owned by the core. Each store is the ONLY writer of its file
(the desktop host reads settings.json once, read-only, to find Python before the
core exists — grep bootstrapSpawnSettings in UI-source/electron/core/host-settings.js)."""
