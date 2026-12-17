import { describe, expect, it } from "vitest";

import { commitConfigProblemText } from "@/lib/aiCommitResult";

describe("commitConfigProblemText (issue #2042)", () => {
  it("keeps the failed-only sentence the toast always had", () => {
    expect(commitConfigProblemText(1, 0, 0)).toBe(
      "Topology created, but 1 device config failed to apply",
    );
    expect(commitConfigProblemText(2, 0, 0)).toBe(
      "Topology created, but 2 device configs failed to apply",
    );
  });

  it("never counts a push with no answer as failed", () => {
    expect(commitConfigProblemText(0, 1, 0)).toBe(
      "Topology created, but 1 device config got no answer in time and may still be applying",
    );
  });

  it("names the devices the time limit left unattempted", () => {
    expect(commitConfigProblemText(0, 0, 1)).toBe(
      "Topology created, but 1 device config was not attempted before the time limit",
    );
    expect(commitConfigProblemText(0, 0, 3)).toBe(
      "Topology created, but 3 device configs were not attempted before the time limit",
    );
  });

  it("joins every kind present in a fixed order", () => {
    expect(commitConfigProblemText(1, 2, 3)).toBe(
      "Topology created, but 1 device config failed to apply; " +
        "2 device configs got no answer in time and may still be applying; " +
        "3 device configs were not attempted before the time limit",
    );
  });
});
