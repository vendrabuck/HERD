import { describe, expect, it } from "vitest";

import { generationWindowRefusal, startAheadText } from "@/lib/generationWindow";

// Issue #1948: the generate dialog's copy of the service's window checks (AI-GEN-1),
// which are a reservation create's own; each bound on both sides, in the service's
// order, with its sentence.
const NOW = new Date("2030-05-01T09:00:00Z");
const BOUNDS = { start_grace_seconds: 300, max_start_ahead_seconds: 86400, max_duration_seconds: 3600 };
const at = (offsetSeconds: number) => new Date(NOW.getTime() + offsetSeconds * 1000);

describe("generationWindowRefusal", () => {
  it("refuses an end not after the start first, with or without bounds", () => {
    expect(generationWindowRefusal(at(60), at(60), NOW, undefined)).toBe(
      "End time must be after start time",
    );
    expect(generationWindowRefusal(at(-9999), at(-9999), NOW, BOUNDS)).toBe(
      "End time must be after start time",
    );
  });

  it("judges only the order without bounds", () => {
    expect(generationWindowRefusal(at(-99999), at(9999999), NOW, undefined)).toBeNull();
  });

  it("the past grace passes at the bound and refuses one millisecond older", () => {
    expect(generationWindowRefusal(at(-300), at(60), NOW, BOUNDS)).toBeNull();
    expect(generationWindowRefusal(new Date(at(-300).getTime() - 1), at(60), NOW, BOUNDS)).toBe(
      "start_time is too far in the past (more than 300s before now)",
    );
  });

  it("the ahead bound passes at the bound and refuses one millisecond later", () => {
    expect(generationWindowRefusal(at(86400), at(86460), NOW, BOUNDS)).toBeNull();
    const later = new Date(at(86400).getTime() + 1);
    expect(generationWindowRefusal(later, at(86460), NOW, BOUNDS)).toBe(
      "start_time is too far in the future (more than 1 day after now)",
    );
  });

  it("the cap passes at the cap and refuses one millisecond longer", () => {
    expect(generationWindowRefusal(at(60), at(3660), NOW, BOUNDS)).toBeNull();
    expect(generationWindowRefusal(at(60), new Date(at(3660).getTime() + 1), NOW, BOUNDS)).toBe(
      "reservation duration exceeds the maximum of 3600s",
    );
  });

  it("checks in the service's order: past, then ahead, then the cap", () => {
    expect(generationWindowRefusal(at(-9999), at(99999), NOW, BOUNDS)).toMatch(/too far in the past/);
    expect(generationWindowRefusal(at(99999), at(999999), NOW, BOUNDS)).toMatch(/too far in the future/);
  });

  it("0 disables the ahead bound and the cap, never the grace", () => {
    const off = { start_grace_seconds: 0, max_start_ahead_seconds: 0, max_duration_seconds: 0 };
    expect(generationWindowRefusal(at(10 ** 9), at(2 * 10 ** 9), NOW, off)).toBeNull();
    expect(generationWindowRefusal(at(0), at(60), NOW, off)).toBeNull();
    expect(generationWindowRefusal(new Date(NOW.getTime() - 1), at(60), NOW, off)).toBe(
      "start_time is too far in the past (more than 0s before now)",
    );
  });
});

describe("startAheadText", () => {
  it.each([
    [365 * 86400, "365 days"],
    [86400, "1 day"],
    [2 * 86400, "2 days"],
    [90000, "90000s"],
    [86401, "86401s"],
  ])("names %i seconds as %s, as the service does", (seconds, text) => {
    expect(startAheadText(seconds)).toBe(text);
  });
});
