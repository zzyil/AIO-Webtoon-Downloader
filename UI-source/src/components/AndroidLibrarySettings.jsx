// Settings → General → "Library & permissions" on Android (plan §16.8): where the
// library lives and the two permissions the app asks for. Replaces the desktop's
// "Paths & Python" card there (SettingsTab renderPaths picks by the platform's
// libraryFolderPicker capability).
//
// The folder goes into the settings DRAFT like every other setting
// (set("libraryDir", path)) and is written by the tab's Save: saving here
// directly would be overwritten by the next Save of a draft still holding the
// old value. An empty libraryDir means the app's own storage, whose path the
// host adds to getSettings as the read-only `libraryDirDefault` (Kotlin
// UiBridge.getSettings; stripped again on save).
//
// The picker's answer is the only probe: a folder on the device's own storage
// is created if needed and test-written, and its series counted, unless
// Android would hide other apps' files there without all-files access
// (needsAccess), where a count would be wrong. Kotlin: web/HostFiles.kt
// pickLibraryFolder; permissions: web/HostPermissions.kt via usePermissions.

import React, { useState } from "react";
import { FolderOpen, Bell, FolderLock, Check } from "lucide-react";
import { Button, Label, Badge } from "@/components/ui/primitives";
import { usePermissions } from "@/hooks/usePermissions";

function formatBytes(n) {
  if (!Number.isFinite(n) || n <= 0) return null;
  const gb = n / 1024 ** 3;
  return gb >= 1 ? `${gb.toFixed(1)} GB` : `${Math.round(n / 1024 ** 2)} MB`;
}

function PermissionRow({ icon: Icon, label, granted, detail, onAllow, busy }) {
  return (
    <div className="flex items-center gap-3">
      <Icon className="w-3.5 h-3.5 text-muted-foreground shrink-0" />
      <div className="flex-1 min-w-0">
        <div className="flex items-center gap-2">
          <span className="text-xs font-medium">{label}</span>
          {granted ? (
            <Badge variant="success" className="text-[10px] gap-1"><Check className="w-2.5 h-2.5" />Allowed</Badge>
          ) : (
            <Badge variant="secondary" className="text-[10px]">Not allowed</Badge>
          )}
        </div>
        <p className="text-[10px] text-muted-foreground mt-0.5 leading-snug">{detail}</p>
      </div>
      {!granted && (
        <Button variant="outline" size="sm" className="text-xs shrink-0" onClick={onAllow} disabled={busy}>
          Allow
        </Button>
      )}
    </div>
  );
}

export default function AndroidLibrarySettings({ local, set, saved }) {
  const permissions = usePermissions();
  const [pick, setPick] = useState(null); // the last picker answer, for its line under the path
  const [busy, setBusy] = useState(null); // "pick" | "storage" | "notifications"

  const configured = (local.libraryDir || "").trim();
  const shown = configured || local.libraryDirDefault || "";
  const unsaved = configured !== ((saved?.libraryDir || "").trim());

  const choose = async () => {
    setBusy("pick");
    try {
      const res = await window.electronAPI.pickLibraryFolder();
      if (!res) return; // cancelled
      setPick(res);
      if (res.ok) set("libraryDir", res.path);
    } catch (err) {
      setPick({ ok: false, error: err?.message || String(err) });
    } finally {
      setBusy(null);
    }
  };

  const useAppStorage = () => {
    setPick(null);
    set("libraryDir", "");
  };

  const ask = async (name) => {
    setBusy(name);
    try {
      await permissions?.request(name);
    } finally {
      setBusy(null);
    }
  };

  const storage = permissions?.state?.storage;
  const notifications = permissions?.state?.notifications;

  let pickLine = null;
  if (pick && !pick.ok) {
    pickLine = <span className="text-destructive">{pick.error}</span>;
  } else if (pick?.ok && pick.path === configured) {
    if (pick.needsAccess) {
      // Not probed (a count without access would be wrong). Once allowed,
      // choosing the folder again counts its series.
      pickLine = storage?.granted
        ? <>File access is allowed now; choose the folder again to see how many series it holds.</>
        : <>Allow file access below so the app can read the series already in this folder.</>;
    } else {
      const free = formatBytes(pick.freeBytes);
      pickLine = (
        <>
          {pick.seriesCount === 1 ? "1 series" : `${pick.seriesCount ?? 0} series`} found here
          {free ? ` · ${free} free` : ""}.
        </>
      );
    }
  }

  return (
    <div className="space-y-4">
      <div>
        <Label className="text-xs">Library folder</Label>
        <div className="mt-1 rounded-md border border-border bg-muted/30 px-2.5 py-1.5 font-mono text-xs break-all">
          {shown || "…"}
        </div>
        <p className="text-[10px] text-muted-foreground mt-1 leading-snug">
          {configured
            ? <>Downloads are saved here and the Library tab lists this folder. Other reader apps can open it too.</>
            : <>The app's own storage: needs no permission, but other reader apps cannot see it and it is deleted if the app is uninstalled.</>}
          {pickLine && <><br />{pickLine}</>}
          {unsaved && <><br /><span className="text-warning">Save to switch to this folder.</span></>}
        </p>
        <div className="flex gap-2 mt-2">
          <Button variant="outline" size="sm" className="text-xs gap-1.5" onClick={choose} disabled={busy === "pick"}>
            <FolderOpen className="w-3.5 h-3.5" />
            Choose folder…
          </Button>
          {configured && (
            <Button variant="ghost" size="sm" className="text-xs" onClick={useAppStorage}>
              Use app storage
            </Button>
          )}
        </div>
      </div>

      {permissions && (
        <div className="space-y-3 pt-3 border-t border-border/50">
          <PermissionRow
            icon={FolderLock}
            label="File access"
            granted={!!storage?.granted}
            busy={busy === "storage"}
            onAllow={() => ask("storage")}
            detail={storage?.needed
              ? "Needed for your library folder: without it Android shows the app only the files it created there."
              : "Needed only for a library folder outside the app's own storage."}
          />
          <PermissionRow
            icon={Bell}
            label="Notifications"
            granted={!!notifications?.granted}
            busy={busy === "notifications"}
            onAllow={() => ask("notifications")}
            detail="Shows a running download's progress with a Stop button, and tells you when an app update is ready."
          />
        </div>
      )}
    </div>
  );
}
