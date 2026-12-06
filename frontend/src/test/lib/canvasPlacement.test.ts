import { describe, expect, it } from "vitest";
import type { Node, XYPosition } from "@xyflow/react";
import {
  NOMINAL_NODE_SIZE,
  PLACEMENT_GAP,
  PLACEMENT_MAX_RINGS,
  findFreeCanvasPosition,
} from "@/lib/canvasPlacement";

// Issue #1323: the "Add to canvas" button has no pointer to drop at, so it
// centres the node on the viewport centre and, when that spot is taken,
// tiles outwards. The invariant: however many adds land on one centre, no new
// node's box (padded by the gap) overlaps any node already there.

const CENTRE: XYPosition = { x: 500, y: 300 };
const ORIGIN: XYPosition = {
  x: CENTRE.x - NOMINAL_NODE_SIZE.width / 2,
  y: CENTRE.y - NOMINAL_NODE_SIZE.height / 2,
};
const STEP_X = NOMINAL_NODE_SIZE.width + PLACEMENT_GAP;
const STEP_Y = NOMINAL_NODE_SIZE.height + PLACEMENT_GAP;

function nodeAt(id: string, position: XYPosition, measured?: { width: number; height: number }): Node {
  return { id, position, data: {}, ...(measured ? { measured } : {}) };
}

function box(n: Node) {
  return {
    x: n.position.x,
    y: n.position.y,
    w: n.measured?.width ?? NOMINAL_NODE_SIZE.width,
    h: n.measured?.height ?? NOMINAL_NODE_SIZE.height,
  };
}

function overlapsWithGap(a: Node, b: Node): boolean {
  const p = box(a);
  const q = box(b);
  return (
    p.x < q.x + q.w + PLACEMENT_GAP &&
    p.x + p.w + PLACEMENT_GAP > q.x &&
    p.y < q.y + q.h + PLACEMENT_GAP &&
    p.y + p.h + PLACEMENT_GAP > q.y
  );
}

describe("findFreeCanvasPosition (issue #1323)", () => {
  it("centres the first node on the centre of an empty canvas", () => {
    expect(findFreeCanvasPosition(CENTRE, [])).toEqual(ORIGIN);
  });

  it("puts the second node in the nearest free slot, directly above, never on the first", () => {
    const first = nodeAt("a", findFreeCanvasPosition(CENTRE, []));
    expect(findFreeCanvasPosition(CENTRE, [first])).toEqual({ x: ORIGIN.x, y: ORIGIN.y - STEP_Y });
  });

  it("forty adds at one centre give forty distinct, non-overlapping boxes", () => {
    const placed: Node[] = [];
    for (let i = 0; i < 40; i++) {
      placed.push(nodeAt(`n${i}`, findFreeCanvasPosition(CENTRE, placed)));
    }
    const keys = new Set(placed.map((n) => `${n.position.x},${n.position.y}`));
    expect(keys.size).toBe(40);
    for (let i = 0; i < placed.length; i++) {
      for (let j = i + 1; j < placed.length; j++) {
        expect(overlapsWithGap(placed[i], placed[j]), `${placed[i].id} overlaps ${placed[j].id}`).toBe(false);
      }
    }
  });

  it("keeps clear of a node the user dragged near the centre, by its measured size", () => {
    // A wide node whose box covers the centre and both side slots of ring 1.
    const wide = nodeAt("wide", { x: ORIGIN.x - 250, y: ORIGIN.y }, { width: 660, height: 110 });
    const at = findFreeCanvasPosition(CENTRE, [wide]);
    expect(overlapsWithGap(nodeAt("new", at), wide)).toBe(false);
    expect(at).toEqual({ x: ORIGIN.x, y: ORIGIN.y - STEP_Y });
  });

  it("a node inside the gap on any side of the centre slot takes it, at the nominal size when unmeasured", () => {
    // Each one is clear of the centre slot's bare box but inside its padded
    // one, so the centre slot is not free.
    const { width, height } = NOMINAL_NODE_SIZE;
    const justInside = [
      { x: ORIGIN.x + width + PLACEMENT_GAP - 1, y: ORIGIN.y },
      { x: ORIGIN.x - width - PLACEMENT_GAP + 1, y: ORIGIN.y },
      { x: ORIGIN.x, y: ORIGIN.y + height + PLACEMENT_GAP - 1 },
      { x: ORIGIN.x, y: ORIGIN.y - height - PLACEMENT_GAP + 1 },
    ];
    for (const position of justInside) {
      const nearby = nodeAt("nearby", position);
      const at = findFreeCanvasPosition(CENTRE, [nearby]);
      expect(at, JSON.stringify(position)).not.toEqual(ORIGIN);
      expect(overlapsWithGap(nodeAt("new", at), nearby), JSON.stringify(position)).toBe(false);
    }
    // Exactly one gap away on every side leaves the centre slot free.
    const justClear = [
      { x: ORIGIN.x + width + PLACEMENT_GAP, y: ORIGIN.y },
      { x: ORIGIN.x - width - PLACEMENT_GAP, y: ORIGIN.y },
      { x: ORIGIN.x, y: ORIGIN.y + height + PLACEMENT_GAP },
      { x: ORIGIN.x, y: ORIGIN.y - height - PLACEMENT_GAP },
    ].map((p, i) => nodeAt(`clear${i}`, p));
    expect(findFreeCanvasPosition(CENTRE, justClear)).toEqual(ORIGIN);
  });

  it("falls back to the centred spot when every slot within the searched rings is taken", () => {
    const full: Node[] = [];
    for (let j = -PLACEMENT_MAX_RINGS; j <= PLACEMENT_MAX_RINGS; j++) {
      for (let i = -PLACEMENT_MAX_RINGS; i <= PLACEMENT_MAX_RINGS; i++) {
        full.push(nodeAt(`${i},${j}`, { x: ORIGIN.x + i * STEP_X, y: ORIGIN.y + j * STEP_Y }));
      }
    }
    expect(findFreeCanvasPosition(CENTRE, full)).toEqual(ORIGIN);
  });
});

describe("findFreeCanvasPosition over a stored position React Flow cannot use (issue #1784)", () => {
  it.each<[string, unknown]>([
    ["null", null],
    ["absent", undefined],
    ["text", "x"],
    ["text coordinates", { x: "500", y: "300" }],
  ])("reads a node whose position is %s as React Flow draws it, at the origin", (_name, position) => {
    const stored = { id: "s", position, data: {} } as unknown as Node;
    // The origin box, 160 by 110, lies far from the centre: the centre slot is free.
    expect(findFreeCanvasPosition(CENTRE, [stored])).toEqual(ORIGIN);
    // Centred on the origin box, the first slot is taken and the next one is used.
    const nearOrigin = { x: NOMINAL_NODE_SIZE.width / 2, y: NOMINAL_NODE_SIZE.height / 2 };
    const placed = findFreeCanvasPosition(nearOrigin, [stored]);
    expect(placed).not.toEqual({ x: 0, y: 0 });
    expect(Number.isFinite(placed.x) && Number.isFinite(placed.y)).toBe(true);
  });
});
