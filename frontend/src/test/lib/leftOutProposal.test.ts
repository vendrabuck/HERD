import { describe, expect, it } from "vitest";

import { leftOutProposalText } from "@/lib/leftOutProposal";
import type { CanvasData } from "@/types/topology.types";

function stored(...names: (string | null)[]): CanvasData {
  return {
    nodes: names.map((name, i) => ({
      id: `n${i}`,
      type: "deviceNode",
      position: { x: 0, y: 0 },
      data: { device: { id: `d${i}`, name }, isProposal: true },
    })),
    edges: [],
  } as unknown as CanvasData;
}

describe("leftOutProposalText: what a load says it left out (issue #2228)", () => {
  it("names each item, isolated, or in words for one with no name, never by an id", () => {
    expect(leftOutProposalText(stored("fw\u2069-a", null), "as-built")).toBe(
      "Left off the canvas, with every line on them: \u2068fw-a\u2069, \u2068Unnamed device\u2069. " +
        "They came from an AI proposal that was never accepted.",
    );
  });

  it.each([
    ["topology", " Add back any you want to keep, and save the topology before you reserve it."],
    ["reservation", " Add back any you want to keep before the next Commit, which stores the canvas as shown."],
    ["as-built", ""],
  ] as const)("on a %s ends with what to do there", (place, ending) => {
    const text = leftOutProposalText(stored("a"), place);
    expect(text?.split("never accepted.")[1]).toBe(ending);
  });

  it("says nothing for a canvas with nothing proposed, or no canvas", () => {
    expect(leftOutProposalText({ nodes: [], edges: [] }, "topology")).toBeNull();
    expect(leftOutProposalText(null, "topology")).toBeNull();
  });
});
