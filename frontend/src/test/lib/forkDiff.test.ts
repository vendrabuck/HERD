import { describe, expect, it } from "vitest";

import {
  buildForkDiffOverlayCanvas,
  canvasHasUnsavedEdits,
  diffForkCanvases,
  edgeIdentityKey,
} from "@/lib/forkDiff";
import type { CanvasData, L3RouteIntent } from "@/types/topology.types";

// Whether the diff finds anything between the two.
function diffFinds(...sides: Parameters<typeof diffForkCanvases>): boolean {
  return Object.values(diffForkCanvases(...sides)).some((found: unknown[]) => found.length > 0);
}

function node(id: string, label = id): CanvasData["nodes"][number] {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: { device: { id: `dev-${id}`, name: label }, label, topologyType: "PHYSICAL" },
  } as unknown as CanvasData["nodes"][number];
}

function l3Node(id: string, routes: L3RouteIntent[], label = id): CanvasData["nodes"][number] {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id: `dev-${id}`, name: label },
      label,
      topologyType: "PHYSICAL",
      l3: { routes },
    },
  } as unknown as CanvasData["nodes"][number];
}

function route(overrides: Partial<L3RouteIntent> = {}): L3RouteIntent {
  return {
    destination: "10.0.0.0/24",
    next_hop: null,
    interface: "eth0",
    virtual_router: null,
    ...overrides,
  };
}

function edge(
  id: string,
  source: string,
  target: string,
  sourcePortName: string,
  targetPortName: string,
): CanvasData["edges"][number] {
  return {
    id,
    source,
    target,
    type: "layerEdge",
    data: {
      layer: "L1",
      source_port_name: sourcePortName,
      target_port_name: targetPortName,
    },
  } as unknown as CanvasData["edges"][number];
}

function canvas(
  nodes: CanvasData["nodes"],
  edges: CanvasData["edges"],
): CanvasData {
  return { nodes, edges, selectedEdgeLayer: "L1" };
}

describe("diffForkCanvases", () => {
  it("reports no differences between identical canvases", () => {
    const before = canvas([node("n1"), node("n2")], [edge("e1", "n1", "n2", "eth1", "eth2")]);
    const after = canvas([node("n1"), node("n2")], [edge("e1", "n1", "n2", "eth1", "eth2")]);
    const diff = diffForkCanvases(before, after);
    expect(diff.addedNodes).toEqual([]);
    expect(diff.removedNodes).toEqual([]);
    expect(diff.addedEdges).toEqual([]);
    expect(diff.removedEdges).toEqual([]);
  });

  it("reports an added edge", () => {
    const before = canvas([node("n1"), node("n2")], [edge("e1", "n1", "n2", "eth1", "eth2")]);
    const after = canvas(
      [node("n1"), node("n2")],
      [edge("e1", "n1", "n2", "eth1", "eth2"), edge("e2", "n1", "n2", "eth3", "eth4")],
    );
    const diff = diffForkCanvases(before, after);
    expect(diff.addedEdges).toHaveLength(1);
    expect(diff.addedEdges[0].id).toBe("e2");
    expect(diff.removedEdges).toEqual([]);
    expect(diff.addedNodes).toEqual([]);
    expect(diff.removedNodes).toEqual([]);
  });

  it("reports a removed node (and its now-dangling edge as removed too)", () => {
    const before = canvas(
      [node("n1"), node("n2")],
      [edge("e1", "n1", "n2", "eth1", "eth2")],
    );
    const after = canvas([node("n1")], []);
    const diff = diffForkCanvases(before, after);
    expect(diff.removedNodes).toHaveLength(1);
    expect(diff.removedNodes[0].id).toBe("n2");
    expect(diff.addedNodes).toEqual([]);
    expect(diff.removedEdges).toHaveLength(1);
    expect(diff.removedEdges[0].id).toBe("e1");
  });

  it("does not report churn for the same wire re-drawn under a new edge id", () => {
    // Deleting an edge and redrawing the identical wire re-mints a fresh
    // genId() for the edge itself (see TopologyEditorPage/WiringDialog); the
    // underlying wire (same nodes, same port names) is unchanged.
    const before = canvas([node("n1"), node("n2")], [edge("e1", "n1", "n2", "eth1", "eth2")]);
    const after = canvas([node("n1"), node("n2")], [edge("e2-new-id", "n1", "n2", "eth1", "eth2")]);
    const diff = diffForkCanvases(before, after);
    expect(diff.addedEdges).toEqual([]);
    expect(diff.removedEdges).toEqual([]);
  });

  it("uses multiset semantics for same-key edges, not set membership (coordinator review)", () => {
    // Two edges between the same pair with no recorded port names (pre-#531
    // canvases stored no source_port_name/target_port_name) share the exact
    // same identity key. A plain Set of keys would collapse them into one
    // membership test and report zero change when only one is removed;
    // per-key COUNTS must catch it instead.
    const dupBefore = canvas(
      [node("n1"), node("n2")],
      [edge("e1", "n1", "n2", "", ""), edge("e2", "n1", "n2", "", "")],
    );
    const dupAfterOne = canvas([node("n1"), node("n2")], [edge("e1", "n1", "n2", "", "")]);

    const shrunk = diffForkCanvases(dupBefore, dupAfterOne);
    expect(shrunk.removedEdges).toHaveLength(1);
    expect(shrunk.addedEdges).toEqual([]);

    // The reverse: one same-key edge duplicating to two reports one added.
    const grown = diffForkCanvases(dupAfterOne, dupBefore);
    expect(grown.addedEdges).toHaveLength(1);
    expect(grown.removedEdges).toEqual([]);
  });

  it("treats a null/undefined canvas as empty rather than throwing", () => {
    const after = canvas([node("n1")], [edge("e1", "n1", "n1", "eth1", "eth2")]);
    expect(diffForkCanvases(null, after).addedNodes).toHaveLength(1);
    expect(diffForkCanvases(undefined, undefined).addedNodes).toEqual([]);
    expect(diffForkCanvases(after, null).removedNodes).toHaveLength(1);
  });
});

describe("edgeIdentityKey", () => {
  it("ignores the edge's own id", () => {
    const a = edge("e1", "n1", "n2", "eth1", "eth2");
    const b = edge("e2", "n1", "n2", "eth1", "eth2");
    expect(edgeIdentityKey(a)).toBe(edgeIdentityKey(b));
  });

  it("differs when the port names differ", () => {
    const a = edge("e1", "n1", "n2", "eth1", "eth2");
    const b = edge("e1", "n1", "n2", "eth9", "eth2");
    expect(edgeIdentityKey(a)).not.toBe(edgeIdentityKey(b));
  });
});

describe("buildForkDiffOverlayCanvas", () => {
  it("marks an added edge and keeps the compare side's nodes", () => {
    const compare = canvas(
      [node("n1"), node("n2")],
      [edge("e1", "n1", "n2", "eth1", "eth2")],
    );
    const diff = diffForkCanvases(canvas([node("n1"), node("n2")], []), compare);
    const overlay = buildForkDiffOverlayCanvas(compare, diff);
    expect(overlay.nodes).toHaveLength(2);
    const overlaidEdge = overlay.edges.find((e) => e.id === "e1");
    expect((overlaidEdge?.data as { diffStatus?: string })?.diffStatus).toBe("added");
  });

  it("synthesizes a removed edge back in when both endpoints survive", () => {
    const before = canvas([node("n1"), node("n2")], [edge("e1", "n1", "n2", "eth1", "eth2")]);
    const compare = canvas([node("n1"), node("n2")], []);
    const diff = diffForkCanvases(before, compare);
    const overlay = buildForkDiffOverlayCanvas(compare, diff);
    const ghost = overlay.edges.find((e) => e.id === "diff-removed-e1");
    expect(ghost).toBeDefined();
    expect((ghost?.data as { diffStatus?: string })?.diffStatus).toBe("removed");
  });

  it("does not synthesize a removed edge whose endpoint node is also gone", () => {
    const before = canvas(
      [node("n1"), node("n2")],
      [edge("e1", "n1", "n2", "eth1", "eth2")],
    );
    const compare = canvas([node("n1")], []); // n2 removed too
    const diff = diffForkCanvases(before, compare);
    const overlay = buildForkDiffOverlayCanvas(compare, diff);
    expect(overlay.edges.find((e) => e.id === "diff-removed-e1")).toBeUndefined();
  });
});

describe("diffForkCanvases: routingChangedNodes (E6, issue #34)", () => {
  it("reports no routing change for identical route sets in a different order", () => {
    const before = canvas(
      [l3Node("n1", [route({ destination: "10.0.0.0/24" }), route({ interface: "eth1" })])],
      [],
    );
    const after = canvas(
      [l3Node("n1", [route({ interface: "eth1" }), route({ destination: "10.0.0.0/24" })])],
      [],
    );
    expect(diffForkCanvases(before, after).routingChangedNodes).toEqual([]);
  });

  it("reports an added and a removed route on the same node", () => {
    const before = canvas([l3Node("n1", [route({ interface: "eth0" })])], []);
    const after = canvas([l3Node("n1", [route({ interface: "eth1" })])], []);
    const diff = diffForkCanvases(before, after);
    expect(diff.routingChangedNodes).toHaveLength(1);
    expect(diff.routingChangedNodes[0].node.id).toBe("n1");
    expect(diff.routingChangedNodes[0].added).toBe(1);
    expect(diff.routingChangedNodes[0].removed).toBe(1);
  });

  // Review fix F7: a client-side destination canonicalizer briefly lived in
  // lib/forkDiff.ts to make THIS case report no change; it was removed
  // because its premise was wrong (the server canonicalizes only into
  // fork_l3_routes, never back into canvas_data, so both canvases always
  // hold the user's own raw text and there is no canonicalization-only
  // difference to hide). Pinning the opposite now: two differently-written
  // but "same" destinations DO report a change, the same way edgeIdentityKey
  // diffs raw port names.
  it("reports a change when the destination text differs, even if it would canonicalize to the same network", () => {
    const before = canvas([l3Node("n1", [route({ destination: "10.0.0.5/24" })])], []);
    const after = canvas([l3Node("n1", [route({ destination: "10.0.0.0/24" })])], []);
    const diff = diffForkCanvases(before, after);
    expect(diff.routingChangedNodes).toHaveLength(1);
    expect(diff.routingChangedNodes[0].added).toBe(1);
    expect(diff.routingChangedNodes[0].removed).toBe(1);
  });

  it("does not report a node present on only one side (covered by added/removedNodes instead)", () => {
    const before = canvas([node("n1")], []);
    const after = canvas([node("n1"), l3Node("n2", [route()])], []);
    const diff = diffForkCanvases(before, after);
    expect(diff.routingChangedNodes).toEqual([]);
    expect(diff.addedNodes.map((n) => n.id)).toEqual(["n2"]);
  });

  // Issue #1653: routes are read by the node's shape (an object under
  // `data.device`, not a network element), whatever its `type`, as cabling's
  // `is_device_node` reads them.
  it("a stored switch with no type reads the same before and after the load types it", () => {
    const stored = canvas([node("a"), { ...l3Node("b", [route()]), type: undefined }], []);
    const loaded = canvas([node("a"), l3Node("b", [route()])], []);
    expect(diffFinds(stored, loaded)).toBe(false);
    expect(diffForkCanvases(stored, loaded).routingChangedNodes).toEqual([]);
  });

  it("a route edited on an untyped stored switch is still a routing change", () => {
    const stored = canvas([{ ...l3Node("b", [route()]), type: null } as unknown as CanvasData["nodes"][number]], []);
    const edited = canvas([l3Node("b", [route({ interface: "eth9" })])], []);
    const diff = diffForkCanvases(stored, edited);
    expect(diff.routingChangedNodes.map((c) => [c.node.id, c.added, c.removed])).toEqual([["b", 1, 1]]);
    expect(diffFinds(stored, edited)).toBe(true);
  });

  it("routes on a network element or a node with no device object are not a device's routes", () => {
    const strayRoutes = { l3: { routes: [route()] } };
    const element = {
      id: "v",
      type: "networkElementNode",
      position: { x: 0, y: 0 },
      data: { element: { id: "el-v", element_type: "vlan_segment", label: "VLAN", attrs: {} }, device: { id: "dev-v" }, ...strayRoutes },
    } as unknown as CanvasData["nodes"][number];
    const deviceless = { id: "x", type: "deviceNode", position: { x: 0, y: 0 }, data: { label: "x", ...strayRoutes } } as unknown as CanvasData["nodes"][number];
    const withRoutes = canvas([element, deviceless], []);
    const without = canvas(
      [
        { ...element, data: { element: (element.data as { element: unknown }).element } },
        { ...deviceless, data: { label: "x" } },
      ] as CanvasData["nodes"],
      [],
    );
    expect(diffForkCanvases(withRoutes, without).routingChangedNodes).toEqual([]);
    expect(diffFinds(withRoutes, without)).toBe(false);
  });

  it("distinguishes routes that differ only by virtual_router", () => {
    const before = canvas([l3Node("n1", [route({ virtual_router: "vr1" })])], []);
    const after = canvas([l3Node("n1", [route({ virtual_router: "vr2" })])], []);
    const diff = diffForkCanvases(before, after);
    expect(diff.routingChangedNodes).toHaveLength(1);
    expect(diff.routingChangedNodes[0].added).toBe(1);
    expect(diff.routingChangedNodes[0].removed).toBe(1);
  });
});

describe("diffForkCanvases: what counts as a change", () => {
  const saved = canvas(
    [node("a"), l3Node("b", [route()])],
    [edge("e1", "a", "b", "eth1", "eth2")],
  );

  it.each([
    ["the same canvas", false, saved],
    ["a node added", true, canvas([...saved.nodes, node("c")], saved.edges)],
    ["a node removed", true, canvas([saved.nodes[1]], saved.edges)],
    ["a line added", true, canvas(saved.nodes, [...saved.edges, edge("e2", "b", "a", "x", "y")])],
    ["a line removed", true, canvas(saved.nodes, [])],
    ["a second line on the same ports", true, canvas(saved.nodes, [...saved.edges, edge("e9", "a", "b", "eth1", "eth2")])],
    ["a route added", true, canvas([node("a"), l3Node("b", [route(), route({ destination: "10.1.0.0/24" })])], saved.edges)],
    ["a route removed", true, canvas([node("a"), l3Node("b", [])], saved.edges)],
    // Not compared by this diff; the guard's canvasHasUnsavedEdits compares a move.
    ["a line redrawn with a new id on the same ports", false, canvas(saved.nodes, [edge("e5", "a", "b", "eth1", "eth2")])],
    ["a node moved and relabelled", false, canvas([{ ...node("a", "renamed"), position: { x: 40, y: 80 } }, saved.nodes[1]], saved.edges)],
  ] as const)("%s: has changes %s", (_label, expected, after) => {
    expect(diffFinds(saved, after)).toBe(expected);
  });

  it("the same routes in another order are no change", () => {
    const r1 = route();
    const r2 = route({ destination: "10.9.0.0/24" });
    expect(diffFinds(canvas([l3Node("b", [r1, r2])], []), canvas([l3Node("b", [r2, r1])], []))).toBe(false);
  });

  it("a canvas never saved (null) has changes once it holds a node, and none while empty", () => {
    expect(diffFinds(null, canvas([], []))).toBe(false);
    expect(diffFinds(undefined, canvas([node("a")], []))).toBe(true);
    expect(diffFinds(saved, null)).toBe(true);
  });
});

function elementNode(id: string, label: string, x = 300, y = 40): CanvasData["nodes"][number] {
  return {
    id,
    type: "networkElementNode",
    position: { x, y },
    data: { element: { id: `el-${id}`, element_type: "vlan_segment", label, attrs: {} } },
  } as unknown as CanvasData["nodes"][number];
}

function at(n: CanvasData["nodes"][number], x: number, y: number): CanvasData["nodes"][number] {
  return { ...n, position: { x, y } };
}

function withLayer(e: CanvasData["edges"][number], layer: string, id = e.id): CanvasData["edges"][number] {
  return { ...e, id, data: { ...e.data!, layer } } as CanvasData["edges"][number];
}

function withData<T extends { data?: unknown }>(item: T, extra: Record<string, unknown>): T {
  return { ...item, data: { ...(item.data as object), ...extra } };
}

describe("canvasHasUnsavedEdits: the plain editor's unsaved-changes guard (issue #1342)", () => {
  // The stored side, as a save sends it: thin device nodes, an element, two
  // lines, a switch with two routes, float positions.
  const r1 = route();
  const r2 = route({ destination: "10.9.0.0/24", next_hop: "10.9.0.1" });
  const sw = at(l3Node("b", [r1, r2]), 240.5, 120.25);
  const el = elementNode("v", "VLAN 10");
  const line = edge("e1", "a", "b", "eth1", "eth2");
  const attach = { ...edge("e2", "a", "v", "eth3", ""), data: { layer: "L2", source_port_name: "eth3" } } as CanvasData["edges"][number];
  const saved: CanvasData = { nodes: [at(node("a"), 10.125, 20), sw, el], edges: [line, attach], selectedEdgeLayer: "L2" };
  const withNodes = (nodes: CanvasData["nodes"]): CanvasData => ({ ...saved, nodes });
  const withEdges = (edges: CanvasData["edges"]): CanvasData => ({ ...saved, edges });
  const l3NodeAt = (routes: L3RouteIntent[]) => at(l3Node("b", routes), 240.5, 120.25);

  // Every user action whose result Save stores, one per row.
  it.each<[string, CanvasData]>([
    ["a node added", withNodes([...saved.nodes, node("c")])],
    ["a node removed", withNodes([saved.nodes[0], el])],
    ["a line added", withEdges([...saved.edges, edge("e3", "b", "a", "x", "y")])],
    ["a line removed", withEdges([attach])],
    ["a line deleted and redrawn on the same ports with another layer (L1 to L3)", withEdges([withLayer(line, "L3", "e1-redrawn"), attach])],
    ["an attachment's layer changed", withEdges([line, withLayer(attach, "L3")])],
    ["a network element renamed", withNodes([saved.nodes[0], sw, elementNode("v", "VLAN 20")])],
    ["a node moved", withNodes([at(saved.nodes[0], 60, 20), sw, el])],
    ["a node moved on one axis only", withNodes([saved.nodes[0], at(sw, 240.5, 125.25), el])],
    ["a node moved by one arrow-key step (5)", withNodes([saved.nodes[0], sw, at(el, 305, 40)])],
    ["a node moved by half a flow unit (one screen pixel at maxZoom)", withNodes([at(saved.nodes[0], 10.625, 20), sw, el])],
    ["a route added", withNodes([saved.nodes[0], l3NodeAt([r1, r2, route({ interface: "eth7" })]), el])],
    ["a route removed", withNodes([saved.nodes[0], l3NodeAt([r1]), el])],
    ["a route edited", withNodes([saved.nodes[0], l3NodeAt([r1, { ...r2, next_hop: "10.9.0.2" }]), el])],
    ["the same route added twice", withNodes([saved.nodes[0], l3NodeAt([r1, r2, r2]), el])],
    ["an AI proposal's node made ordinary by Modify", withNodes([...saved.nodes, withData(node("p"), { isProposal: false })])],
  ])("%s: unsaved", (_label, after) => {
    expect(canvasHasUnsavedEdits(saved, after)).toBe(true);
  });

  it("one of two copies of a route removed is unsaved, though the route set is the same", () => {
    const twice = withNodes([saved.nodes[0], l3NodeAt([r1, r2, r2]), el]);
    expect(diffFinds(twice, saved)).toBe(false);
    expect(canvasHasUnsavedEdits(twice, saved)).toBe(true);
  });

  it("a malformed routing intent removed (Remove all) is unsaved", () => {
    const malformed = withNodes([saved.nodes[0], withData(sw, { l3: { routes: null } }), el]);
    const repaired = withNodes([saved.nodes[0], at(l3Node("b", []), 240.5, 120.25), el]);
    const { l3: _l3, ...noIntent } = repaired.nodes[1].data as Record<string, unknown>;
    const cleared = withNodes([saved.nodes[0], { ...repaired.nodes[1], data: noIntent } as CanvasData["nodes"][number], el]);
    expect(canvasHasUnsavedEdits(malformed, cleared)).toBe(true);
    expect(canvasHasUnsavedEdits(malformed, malformed)).toBe(false);
  });

  it("an AI proposal under review is not an edit, stored or on screen, until Modify makes its items ordinary (issue #2228)", () => {
    const ghost = withData(node("p"), { isProposal: true });
    const ghostLine = withData(edge("e9", "a", "p", "", ""), { isProposal: true });
    const storedWithGhosts: CanvasData = { nodes: [...saved.nodes, ghost], edges: [...saved.edges, ghostLine], selectedEdgeLayer: "L2" };
    expect(canvasHasUnsavedEdits(saved, storedWithGhosts)).toBe(false);
    expect(canvasHasUnsavedEdits(storedWithGhosts, saved)).toBe(false);
    expect(diffFinds(saved, storedWithGhosts)).toBe(false);
    expect(diffFinds(storedWithGhosts, saved)).toBe(false);
    const modified: CanvasData = {
      ...storedWithGhosts,
      nodes: [...saved.nodes, withData(ghost, { isProposal: false })],
      edges: [...saved.edges, withData(ghostLine, { isProposal: false })],
    };
    expect(canvasHasUnsavedEdits(storedWithGhosts, modified)).toBe(true);
    expect(diffFinds(storedWithGhosts, modified)).toBe(true);
  });

  it("a stored proposed device the reservation holds is the ordinary device on the other side (issue #2228)", () => {
    const booked = node("p");
    const drawn = edge("e9", "a", "p", "", "");
    const before: CanvasData = { nodes: [...saved.nodes, withData(booked, { isProposal: true })], edges: [...saved.edges, drawn], selectedEdgeLayer: "L2" };
    const after: CanvasData = { nodes: [...saved.nodes, booked], edges: [...saved.edges, drawn], selectedEdgeLayer: "L2" };
    const held = [(booked.data as { device: { id: string } }).device.id];
    expect(diffForkCanvases(before, after, held)).toEqual(diffForkCanvases(after, after));
    expect(diffForkCanvases(before, after).addedNodes).toEqual([booked]);
  });

  // What is not an edit: view state, what the load writes, what the editor
  // computes, and serialization.
  it.each<[string, CanvasData]>([
    ["the same canvas", saved],
    ["a deep copy (JSON round trip)", JSON.parse(JSON.stringify(saved)) as CanvasData],
    [
      "React Flow's view fields on every node and line",
      {
        ...saved,
        nodes: saved.nodes.map((n) => ({
          ...n,
          selected: true,
          dragging: false,
          resizing: false,
          measured: { width: 160, height: 72 },
          width: 160,
          height: 72,
        })),
        edges: saved.edges.map((e) => ({ ...e, selected: true, animated: true })),
      },
    ],
    [
      "what hydration writes on load (device, label, topologyType, type)",
      withNodes([
        {
          ...saved.nodes[0],
          type: "deviceNode",
          data: {
            ...(saved.nodes[0].data as object),
            device: { id: "dev-a", name: "renamed in inventory", status: "AVAILABLE", serial_number: "S1" },
            label: "renamed in inventory",
            topologyType: "CLOUD",
          },
        } as unknown as CanvasData["nodes"][number],
        sw,
        el,
      ]),
    ],
    ["what pathfind and the wiring dialog compute for a line", withEdges([withData(line, { pathValid: false, pathHopCount: 3, portsCabled: true }), attach])],
    ["a line redrawn with a new id, other handles, and other port ids on the same ports and layer", withEdges([{ ...withData(line, { source_port_id: "p-9" }), id: "e1-new", sourceHandle: "left", targetHandle: "top" }, attach])],
    ["nodes and lines in another order", { ...saved, nodes: [...saved.nodes].reverse(), edges: [...saved.edges].reverse() }],
    ["route rows in another order", withNodes([saved.nodes[0], l3NodeAt([r2, r1]), el])],
    ["another selected layer (a tool setting)", { ...saved, selectedEdgeLayer: "L3" }],
    ["float noise in a position", withNodes([at(saved.nodes[0], 10.125 + 1e-9, 20 - 1e-9), sw, el])],
  ])("%s: nothing unsaved", (_label, after) => {
    expect(canvasHasUnsavedEdits(saved, after)).toBe(false);
  });

  it("a switch stored with no type, typed by the load's hydration, is not an edit to either comparison (issue #1653)", () => {
    const untyped = { ...sw, type: undefined } as unknown as CanvasData["nodes"][number];
    const storedUntyped = withNodes([saved.nodes[0], untyped, el]);
    expect(canvasHasUnsavedEdits(storedUntyped, saved)).toBe(false);
    expect(diffFinds(storedUntyped, saved)).toBe(false);
    const edited = withNodes([saved.nodes[0], l3NodeAt([r1]), el]);
    expect(canvasHasUnsavedEdits(storedUntyped, edited)).toBe(true);
    expect(diffFinds(storedUntyped, edited)).toBe(true);
  });

  it("treats a null canvas as empty, as diffForkCanvases does", () => {
    expect(canvasHasUnsavedEdits(null, { nodes: [], edges: [] })).toBe(false);
    expect(canvasHasUnsavedEdits(undefined, undefined)).toBe(false);
    expect(canvasHasUnsavedEdits(null, saved)).toBe(true);
    expect(canvasHasUnsavedEdits(saved, null)).toBe(true);
  });
});
