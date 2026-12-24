import { NodeChangeset, type Node, type NodeChange } from "@xyflow/react";
import { describe, expect, it } from "vitest";

import { viewChangesOnly } from "@/lib/canvasViewChanges";

const NODE: Node = { id: "n-1", position: { x: 1, y: 2 }, data: { label: "stored" } };
const after = (...changes: NodeChange<Node>[]) => viewChangesOnly(new NodeChangeset(changes)).applyTo([NODE]);

// What a save sends of a node is its place and its data (TOPO-UIFORK-18).
const drawn = (nodes: Node[]) => nodes.map(({ id, position, data }) => ({ id, position, data }));

describe("viewChangesOnly", () => {
  it.each([
    ["a move", { id: "n-1", type: "position", position: { x: 9, y: 9 }, dragging: true }],
    ["a removal", { id: "n-1", type: "remove" }],
    ["a replacement", { id: "n-1", type: "replace", item: { ...NODE, data: { label: "new" } } }],
    ["an added node", { id: "n-2", type: "add", item: { ...NODE, id: "n-2" } }],
  ] satisfies [string, NodeChange<Node>][])("%s changes nothing a save sends", (_name, change) => {
    expect(drawn(after(change))).toEqual(drawn([NODE]));
  });

  it("a selection, a measured size, and the end of a drag are kept", () => {
    expect(after({ id: "n-1", type: "select", selected: true })[0].selected).toBe(true);
    // Without its measured size React Flow keeps a node hidden.
    expect(after({ id: "n-1", type: "dimensions", dimensions: { width: 140, height: 80 } })[0].measured).toEqual({
      width: 140,
      height: 80,
    });
    expect(after({ id: "n-1", type: "position", dragging: false })[0].dragging).toBe(false);
  });
});
