import { describe, expect, it } from "vitest";
import {
  ACTIVITY_SCOPE_SENTENCE,
  CANCELLED_HELD_SHORT,
  CANCELLED_HELD_TEXT,
  REPORT_CANCELLED_SENTENCE,
  activityCellText,
  activitySentence,
  measuredSinceText,
} from "@/lib/activity";

// The wording every activity surface shares (issue #1946), byte for byte.

describe("activity wording", () => {
  it("writes the figure as a sentence and as the list cell's short form", () => {
    expect(activitySentence(3, 6)).toBe("3 of 6 device-hours had activity through HERD");
    expect(activitySentence(0, 0)).toBe("0 of 0 device-hours had activity through HERD");
    expect(activityCellText(3, 6)).toBe("3 of 6 h");
  });

  it("says since when in the viewer's local date, then what HERD cannot see", () => {
    expect(ACTIVITY_SCOPE_SENTENCE).toBe(
      "HERD sees only actions taken through HERD; sessions opened directly on a device are not seen.",
    );
    // 23:30 UTC is the next day east of UTC and the same day west of it: the
    // date shown is the one the viewer's zone gives the instant.
    const since = "2026-01-01T23:30:00Z";
    expect(measuredSinceText(since)).toBe(
      `Measured since ${new Date(since).toLocaleDateString()}. ${ACTIVITY_SCOPE_SENTENCE}`,
    );
  });

  it.each([null, undefined, ""])("says only what HERD cannot see without a ledger start (%s)", (since) => {
    expect(measuredSinceText(since)).toBe(ACTIVITY_SCOPE_SENTENCE);
  });

  it("labels a cancelled reservation's hours as held and, if never activated, never activated", () => {
    expect(CANCELLED_HELD_SHORT).toBe("Held to the cancel");
    expect(CANCELLED_HELD_TEXT).toBe(
      "Cancelled: these hours run to the cancel. If the reservation was cancelled before it became active, they were held and never activated.",
    );
    expect(REPORT_CANCELLED_SENTENCE).toBe(
      "Cancelled hours are the reserved hours of reservations cancelled after their start, counted to the cancel; a reservation cancelled before it became active held them and never activated.",
    );
  });

  it("uses none of the words that judge a reservation", () => {
    const all = [
      activitySentence(1, 2),
      activityCellText(1, 2),
      ACTIVITY_SCOPE_SENTENCE,
      CANCELLED_HELD_SHORT,
      CANCELLED_HELD_TEXT,
      REPORT_CANCELLED_SENTENCE,
    ].join(" ");
    expect(all).not.toMatch(/idle|inactive|unused|wasted/i);
  });
});
