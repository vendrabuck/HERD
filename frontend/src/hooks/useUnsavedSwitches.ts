import { useState } from "react";
import type { NotificationPreferences } from "@/api/notifications";
import {
  NO_NOTIFICATION_CHANGES,
  realChanges,
  storedSwitch,
  type NotificationChanges,
} from "@/lib/notificationChanges";

/**
 * The switches of the Settings page changed and not saved yet, never a copy of the stored
 * ones: a save names these alone, so it leaves what another tab stored (INTEG-UI-5).
 */
export function useUnsavedSwitches(prefs: NotificationPreferences | undefined) {
  const [changes, setChanges] = useState(NO_NOTIFICATION_CHANGES);
  return {
    /** What a save sends. */
    changes: realChanges(changes, prefs),
    /** What the page shows for a switch: the change made here, or what is stored. */
    shown: (group: keyof NotificationChanges, name: string) =>
      changes[group][name] ?? storedSwitch(prefs, group, name),
    set: (group: keyof NotificationChanges, name: string, value: boolean) =>
      setChanges((now) => realChanges({ ...now, [group]: { ...now[group], [name]: value } }, prefs)),
    saved: () => setChanges(NO_NOTIFICATION_CHANGES),
  };
}
