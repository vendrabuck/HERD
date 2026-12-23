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

const own = { id: "own", type: "deviceNode", position: { x: 0, y: 0 }, data: { device: { id: "d-own", name: "own" } } };
const WHY = "They were marked as part of an AI proposal that was never accepted.";

// `stored(...names)` beside one ordinary device, and any lines.
function storedBesideOwn(names: (string | null)[], edges: unknown[] = []): CanvasData {
  return { nodes: [own, ...stored(...names).nodes], edges } as unknown as CanvasData;
}

describe("leftOutProposalText: what a load says it left out (issue #2228)", () => {
  it("names each item, isolated, or in words for one with no name, never by an id", () => {
    expect(leftOutProposalText(storedBesideOwn(["fw\u2069-a", null]), "as-built")).toBe(
      `Left off the canvas, with every line on them: \u2068fw-a\u2069, \u2068Unnamed device\u2069. ${WHY}`,
    );
  });

  it("says so when the canvas held nothing else", () => {
    expect(leftOutProposalText(stored("a", "b"), "as-built")).toBe(
      `Left off the canvas, which held nothing else: \u2068a\u2069, \u2068b\u2069. ${WHY}`,
    );
  });

  it("says nothing of a device the reservation holds, and names a proposed line left out between two that stay, once", () => {
    const marked = { source: "n0", target: "n1", data: { layer: "L1", isProposal: true } };
    const canvas = storedBesideOwn(["a", "b"], [
      { id: "drawn", source: "own", target: "n0", data: { layer: "L1" } },
      { ...marked, id: "e1" },
      { ...marked, id: "e2" },
    ]);
    expect(leftOutProposalText({ ...canvas, edges: canvas.edges.slice(0, 1) }, "as-built", ["d0", "d1"])).toBeNull();
    expect(leftOutProposalText(canvas, "as-built", ["d0", "d1"])).toBe(
      `Lines left off the canvas: \u2068a\u2069 to \u2068b\u2069. ${WHY}`,
    );
    // With `b` left out its lines go with it, and are not listed apart.
    expect(leftOutProposalText(canvas, "as-built", ["d0"])).toBe(
      `Left off the canvas, with every line on them: \u2068b\u2069. ${WHY}`,
    );
  });

  it.each([
    [
      "topology",
      " Add back any you want to keep, and save the topology before you reserve it. If you cannot save it, clone it, then save and reserve the clone.",
    ],
    ["reservation", " Add back any you want to keep before the next Commit, which stores the canvas as shown."],
    ["as-built", ""],
  ] as const)("on a %s ends with what to do there", (place, ending) => {
    expect(leftOutProposalText(stored("a"), place)?.split(WHY)[1]).toBe(ending);
  });

  it("says nothing for a canvas with nothing proposed, or no canvas", () => {
    expect(leftOutProposalText({ nodes: [], edges: [] }, "topology")).toBeNull();
    expect(leftOutProposalText(null, "topology")).toBeNull();
  });
});
