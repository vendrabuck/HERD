import type { NotificationPreferences } from "@/api/notifications";
import { isPlainObject } from "@/lib/loadState";

/** Switches of the Settings page, by name, each with the value to store. */
export interface NotificationChanges {
  channels: Record<string, boolean>;
  events: Record<string, boolean>;
}

const NO_CHANGES: NotificationChanges = { channels: {}, events: {} };

/**
 * What the person changed on the Settings page since it last showed them as stored
 * (INTEG-UI-5), and the answer that says what is stored. Every switch in `changes` differs
 * from `stored`: `afterClick` and `afterRead` drop one that does not, so a save sends
 * `changes` as it is. A save that is sent, or that fails, leaves the value alone.
 */
export interface UnsavedSwitches {
  stored: NotificationPreferences | undefined;
  changes: NotificationChanges;
}

export const nothingUnsaved = (stored: NotificationPreferences | undefined): UnsavedSwitches => ({
  stored,
  changes: NO_CHANGES,
});

// Every other switch is on until it is stored off (INTEG-PREFS-1).
const OFF_UNLESS_STORED = ["email", "chat", "webhook"];

function storedSwitch(
  prefs: NotificationPreferences | undefined,
  group: keyof NotificationChanges,
  name: string,
): boolean {
  const stored = prefs?.[group] as Record<string, boolean> | undefined;
  return stored?.[name] ?? !(group === "channels" && OFF_UNLESS_STORED.includes(name));
}

/** What the page shows for one switch: the change made on it, else its stored value, else
 * its default. */
export function shownSwitch(
  { stored, changes }: UnsavedSwitches,
  group: keyof NotificationChanges,
  name: string,
): boolean {
  return changes[group][name] ?? storedSwitch(stored, group, name);
}

function withoutStored({ stored, changes }: UnsavedSwitches): UnsavedSwitches {
  const differing = (group: keyof NotificationChanges) =>
    Object.fromEntries(
      Object.entries(changes[group]).filter(
        ([name, value]) => value !== storedSwitch(stored, group, name),
      ),
    );
  return { stored, changes: { channels: differing("channels"), events: differing("events") } };
}

/** A switch set to its stored value, by a second click for one, is no change. */
export function afterClick(
  { stored, changes }: UnsavedSwitches,
  group: keyof NotificationChanges,
  name: string,
  value: boolean,
): UnsavedSwitches {
  return withoutStored({
    stored,
    changes: { ...changes, [group]: { ...changes[group], [name]: value } },
  });
}

/**
 * A change the answer shows as stored is over, whoever stored it: kept, it would come back,
 * and be saved, once another tab stored the other value. An answer the page cannot use
 * shows nothing as stored.
 */
export function afterRead(
  unsaved: UnsavedSwitches,
  answer: NotificationPreferences | undefined,
): UnsavedSwitches {
  if (answer === unsaved.stored || !isPlainObject(answer)) return unsaved;
  return withoutStored({ stored: answer, changes: unsaved.changes });
}
