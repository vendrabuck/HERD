import type { NotificationPreferences } from "@/api/notifications";

/** The switches of the Settings page the user changed and has not saved yet, by name. */
export interface NotificationChanges {
  channels: Record<string, boolean>;
  events: Record<string, boolean>;
}

export const NO_NOTIFICATION_CHANGES: NotificationChanges = { channels: {}, events: {} };

// Every other switch is on until it is stored off (INTEG-PREFS-1).
const OFF_UNLESS_STORED = ["email", "chat", "webhook"];

/** What the page shows as stored for one switch: its stored value, or its default. */
export function storedSwitch(
  prefs: NotificationPreferences | undefined,
  group: keyof NotificationChanges,
  name: string,
): boolean {
  const stored = prefs?.[group] as Record<string, boolean> | undefined;
  return stored?.[name] ?? !(group === "channels" && OFF_UNLESS_STORED.includes(name));
}

/**
 * `changes` without the switches that stand as they are stored. Such a switch, set and
 * set back for one, is no change: a save must not name it, since another tab may have
 * stored another value by then (issue #2385).
 */
export function realChanges(
  changes: NotificationChanges,
  prefs: NotificationPreferences | undefined,
): NotificationChanges {
  const differing = (group: keyof NotificationChanges) =>
    Object.fromEntries(
      Object.entries(changes[group]).filter(
        ([name, value]) => value !== storedSwitch(prefs, group, name),
      ),
    );
  return { channels: differing("channels"), events: differing("events") };
}
