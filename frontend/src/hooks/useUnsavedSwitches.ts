import { useState } from "react";
import type { NotificationPreferences } from "@/api/notifications";
import {
  afterClick,
  afterRead,
  nothingUnsaved,
  shownSwitch,
  type NotificationChanges,
} from "@/lib/notificationChanges";

/**
 * The Settings page's unsaved switches (`UnsavedSwitches`) over the newest answer `prefs`.
 * They live as long as the page is open.
 */
export function useUnsavedSwitches(prefs: NotificationPreferences | undefined) {
  const [held, setHeld] = useState(() => nothingUnsaved(prefs));
  // Adjusted during render when the answer changes (React's pattern for state derived from
  // a changed value), so the page never shows, or saves, a change that is over.
  const unsaved = afterRead(held, prefs);
  if (unsaved !== held) setHeld(unsaved);
  return {
    /** What a save sends. */
    changes: unsaved.changes,
    shown: (group: keyof NotificationChanges, name: string) => shownSwitch(unsaved, group, name),
    set: (group: keyof NotificationChanges, name: string, value: boolean) =>
      setHeld((now) => afterClick(now, group, name, value)),
    /** The save was answered: what was sent is no change any more, whatever is stored now. */
    saved: () => setHeld((now) => nothingUnsaved(now.stored)),
  };
}
