import { describe, expect, it } from "vitest";
import type { NotificationPreferences } from "@/api/notifications";
import {
  afterClick,
  afterRead,
  nothingUnsaved,
  shownSwitch,
  type NotificationChanges,
} from "@/lib/notificationChanges";

const CHANNELS = ["in_app", "email", "chat", "webhook"] as const;
const EVENTS = ["reservation.created", "device.health_transition"];
const ALL = [
  ...CHANNELS.map((name) => ["channels", name] as const),
  ...EVENTS.map((name) => ["events", name] as const),
];
// INTEG-PREFS-1: only the outbound channels are off with nothing stored.
const DEFAULT_OFF = ["email", "chat", "webhook"];
const NONE: NotificationChanges = { channels: {}, events: {} };

const answer = (body: Partial<NotificationChanges>) =>
  ({ ...NONE, ...body }) as unknown as NotificationPreferences;
const holding = (group: "channels" | "events", name: string, value: boolean) =>
  answer({ [group]: { [name]: value } });

describe.each(ALL)("%s %s", (group, name) => {
  const byDefault = !DEFAULT_OFF.includes(name);

  it.each([
    ["nothing read", undefined, byDefault],
    ["nothing stored", answer({}), byDefault],
    ["stored on", holding(group, name, true), true],
    ["stored off", holding(group, name, false), false],
  ])("with %s, only the other value is a change", (_what, prefs, stored) => {
    const start = nothingUnsaved(prefs);
    expect(shownSwitch(start, group, name)).toBe(stored);
    expect(afterClick(start, group, name, stored).changes).toEqual(NONE);

    const changed = afterClick(start, group, name, !stored);
    expect(changed.changes).toEqual({ ...NONE, [group]: { [name]: !stored } });
    expect(shownSwitch(changed, group, name)).toBe(!stored);
    expect(afterClick(changed, group, name, stored).changes).toEqual(NONE);
  });

  it.each([true, false])("a change to %s outlives a read of the other value, not one of its own", (value) => {
    const changed = afterClick(nothingUnsaved(holding(group, name, !value)), group, name, value);
    const kept = afterRead(changed, holding(group, name, !value));
    expect(kept.changes).toEqual(changed.changes);

    const over = afterRead(kept, holding(group, name, value));
    expect(over.changes).toEqual(NONE);
    expect(shownSwitch(over, group, name)).toBe(value);
    // Stored back elsewhere: the page shows that, and has nothing to save.
    const undone = afterRead(over, holding(group, name, !value));
    expect(undone.changes).toEqual(NONE);
    expect(shownSwitch(undone, group, name)).toBe(!value);
  });
});

it("a read ends the changes it shows as stored and keeps the others, in both groups", () => {
  let unsaved = nothingUnsaved(answer({ events: { "reservation.updated": true } }));
  unsaved = afterClick(unsaved, "channels", "email", true);
  unsaved = afterClick(unsaved, "channels", "chat", true);
  unsaved = afterClick(unsaved, "events", "reservation.updated", false);
  unsaved = afterClick(unsaved, "events", "reservation.failed", false);
  expect(
    afterRead(
      unsaved,
      answer({ channels: { email: true }, events: { "reservation.failed": false } }),
    ).changes,
  ).toEqual({ channels: { chat: true }, events: { "reservation.updated": false } });
});

it.each([undefined, null, "<!doctype html>", ["a"]])(
  "an answer the page cannot use (%j) shows nothing as stored",
  (body) => {
    // On is this event's default, so a body read as settings would end the change.
    const unsaved = afterClick(
      nothingUnsaved(holding("events", "reservation.updated", false)),
      "events",
      "reservation.updated",
      true,
    );
    expect(afterRead(unsaved, body as unknown as NotificationPreferences)).toBe(unsaved);
  },
);
