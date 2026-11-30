import { describe, expect, it } from "vitest";

import { ADMIN_NAV } from "@/lib/adminNav";
import {
  ADD_DEVICE_LABEL,
  ADD_DEVICE_PATH,
  ALL_MATCHING_ON_CANVAS_TEXT,
  ALL_ON_CANVAS_TEXT,
  NO_DEVICES_ADMIN_LEAD,
  NO_DEVICES_ON_PAGE_TEXT,
  NO_FILTER_MATCH_TEXT,
  NO_VISIBLE_DEVICES_TEXT,
} from "@/lib/deviceEmptyState";

describe("device empty-state copy (issue #1334)", () => {
  it("links admins to the Add Device page the Administration menu lists under the same label", () => {
    const entry = ADMIN_NAV.find((item) => item.to === ADD_DEVICE_PATH);
    expect(entry?.label).toBe(ADD_DEVICE_LABEL);
  });

  it("never names the seed command, and only the non-admin copy explains device groups", () => {
    const every = [
      NO_VISIBLE_DEVICES_TEXT,
      NO_FILTER_MATCH_TEXT,
      NO_DEVICES_ON_PAGE_TEXT,
      ALL_ON_CANVAS_TEXT,
      ALL_MATCHING_ON_CANVAS_TEXT,
      ...Object.values(NO_DEVICES_ADMIN_LEAD),
    ];
    for (const text of every) expect(text).not.toMatch(/seed/i);
    expect(every.filter((text) => text.includes("device group"))).toEqual([NO_VISIBLE_DEVICES_TEXT]);
  });

  it("pins the non-admin copy", () => {
    expect(NO_VISIBLE_DEVICES_TEXT).toBe(
      "No devices to show. You can see devices in the device groups you belong to. Ask an administrator to add you to a device group. If you already belong to one, it has no devices you can reserve here.",
    );
  });
});
