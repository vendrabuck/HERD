import { describe, expect, it } from "vitest";

import { cloneNameOf, clonedToReserveText, clonedWithoutCanvasText } from "@/lib/reserveQuestion";

describe("the clone Reserve Topology offers (TOPO-UI-9, issue #2343)", () => {
  it.each([
    ["Lab", "Lab (copy)"],
    ["x".repeat(93), "x".repeat(93) + " (copy)"],
    ["x".repeat(100), "x".repeat(93) + " (copy)"],
    // Counted in characters, as cabling counts them, and never cut inside one.
    ["\u{1F98C}".repeat(100), "\u{1F98C}".repeat(93) + " (copy)"],
  ])("names %s so that cabling takes it", (name, expected) => {
    expect(cloneNameOf(name)).toBe(expected);
    expect([...cloneNameOf(name)].length).toBeLessThanOrEqual(100);
  });

  it("says what the clone holds, with the name isolated, and which planned instances it does not", () => {
    expect(clonedToReserveText("Lab (copy)", false)).toBe(
      "Topology cloned as \u2068Lab (copy)\u2069, with this canvas. You can reserve it from here.",
    );
    expect(clonedToReserveText("Lab (copy)", true)).toBe(
      "Topology cloned as \u2068Lab (copy)\u2069, with this canvas. You can reserve it from here. Dynamic placeholders are not saved; add them again before you reserve.",
    );
    // A failed save may have been stored, so neither is claimed.
    expect(clonedWithoutCanvasText("Lab (copy)", false)).toBe(
      "Topology cloned as \u2068Lab (copy)\u2069, but saving the canvas in it was not confirmed. The clone holds either that canvas or the topology as it was last saved. Open it to see before you clone again.",
    );
    expect(clonedWithoutCanvasText("Lab (copy)", true)).toBe(
      "Topology cloned as \u2068Lab (copy)\u2069, but saving the canvas in it was not confirmed. The clone holds either that canvas or the topology as it was last saved. Open it in another tab to see before you clone again: this page still has the canvas.",
    );
  });
});
