import { describe, expect, it } from "vitest";
import type { NotificationPreferences } from "@/api/notifications";
import { realChanges, storedSwitch } from "@/lib/notificationChanges";

const CHANNELS = ["in_app", "email", "chat", "webhook"] as const;
const EVENTS = ["reservation.created", "device.health_transition"];
const ALL = [
  ...CHANNELS.map((name) => ["channels", name] as const),
  ...EVENTS.map((name) => ["events", name] as const),
];
// INTEG-PREFS-1: only the outbound channels are off with nothing stored.
const DEFAULT_OFF = ["email", "chat", "webhook"];

const holding = (group: "channels" | "events", name: string, value: boolean) =>
  ({ channels: {}, events: {}, [group]: { [name]: value } }) as unknown as NotificationPreferences;

describe.each(ALL)("%s %s", (group, name) => {
  const byDefault = !DEFAULT_OFF.includes(name);

  it.each([
    ["nothing read", undefined, byDefault],
    ["nothing stored", { channels: {}, events: {} } as unknown as NotificationPreferences, byDefault],
    ["stored on", holding(group, name, true), true],
    ["stored off", holding(group, name, false), false],
  ])("with %s, only the other value is a change", (_what, prefs, stored) => {
    expect(storedSwitch(prefs, group, name)).toBe(stored);
    const none = { channels: {}, events: {} };
    const set = (value: boolean) => ({ ...none, [group]: { [name]: value } });
    expect(realChanges(set(stored), prefs)).toEqual(none);
    expect(realChanges(set(!stored), prefs)).toEqual(set(!stored));
  });
});

it("keeps each change that differs and drops each that does not, in both groups", () => {
  const prefs = holding("events", "reservation.created", false);
  expect(
    realChanges(
      {
        channels: { in_app: true, email: true, chat: false },
        events: { "reservation.created": true, "reservation.failed": true, "reservation.updated": false },
      },
      prefs,
    ),
  ).toEqual({
    channels: { email: true },
    events: { "reservation.created": true, "reservation.updated": false },
  });
});
