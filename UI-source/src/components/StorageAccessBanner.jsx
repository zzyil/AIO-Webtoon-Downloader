// Library tab banner for Android: the library folder lies outside the app's own
// storage and all-files access is not granted. Android then shows the app only
// the files it created itself, so the scan does NOT fail: it lists a short
// library with no error (measured in P4 S2: 1 of 143 series). This banner is
// the explanation and the way out. Hidden on desktop (usePermissions → null)
// and whenever access is not needed or granted.
// The grant comes back through usePermissions' state; App.jsx re-scans when
// it flips to granted (grep storageGranted in App.jsx).

import React, { useState } from "react";
import { FolderLock } from "lucide-react";
import { Button, Card } from "@/components/ui/primitives";

export default function StorageAccessBanner({ permissions }) {
  const [asking, setAsking] = useState(false);
  const storage = permissions?.state?.storage;
  if (!storage?.needed || storage.granted) return null;

  const ask = async () => {
    setAsking(true);
    try {
      await permissions.request("storage");
    } finally {
      setAsking(false);
    }
  };

  return (
    <Card className="mx-4 mt-3 p-3 border-warning/30 bg-warning/[.08] flex items-center gap-3 text-sm">
      <FolderLock className="w-4 h-4 text-warning shrink-0" />
      <span className="flex-1">
        Android shows this app only the files it created in your library folder, so series
        downloaded by other means are missing here. Allow file access to see the whole library.
      </span>
      <Button size="sm" onClick={ask} disabled={asking}>
        Allow file access
      </Button>
    </Card>
  );
}
