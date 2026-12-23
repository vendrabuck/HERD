import { describe, expect, it } from "vitest";
import type { Edge, Node } from "@xyflow/react";

import {
  EDGE_VIEW_FIELDS,
  NODE_VIEW_FIELDS,
  persistableCanvasOf,
  previewCanvasOf,
  stripTransientEdgeFields,
  stripTransientNodeFields,
  withoutViewState,
} from "@/lib/canvasPersist";
import type { CanvasNodeData, LayerEdgeData } from "@/types/topology.types";

// Issue #1655: the persist path drops React Flow's view state from nodes as it
// already did from lines (issue #517), and the load drops it from a stored row.

// A node as the store holds it once loaded: every key Save keeps.
function storeNode(): Node<CanvasNodeData> {
  return {
    id: "n-1",
    type: "deviceNode",
    position: { x: 12.5, y: 40 },
    sourcePosition: "right",
    targetPosition: "left",
    data: {
      device: {
        id: "d-1",
        name: "spine-1",
        topology_type: "PHYSICAL",
        status: "AVAILABLE",
        serial_number: "SN-1",
      },
      label: "spine-1",
      topologyType: "PHYSICAL",
      l3: { routes: [{ destination: "10.0.0.0/24", interface: "eth1", next_hop: null, virtual_router: null }] },
    },
  } as unknown as Node<CanvasNodeData>;
}

function storeEdge(): Edge<LayerEdgeData> {
  return {
    id: "e-1",
    source: "n-1",
    target: "n-2",
    sourceHandle: "right",
    targetHandle: "left",
    type: "layerEdge",
    data: { layer: "L1", source_port_name: "eth1", target_port_name: "eth2", pathValid: true, pathHopCount: 1 },
  };
}

const NODE_VIEW_VALUES: Record<(typeof NODE_VIEW_FIELDS)[number], unknown> = {
  selected: true,
  dragging: false,
  resizing: false,
  measured: { width: 120, height: 60 },
  width: 120,
  height: 60,
};

const EDGE_VIEW_VALUES: Record<(typeof EDGE_VIEW_FIELDS)[number], unknown> = {
  selected: true,
  animated: true,
  style: { stroke: "red" },
  zIndex: 1000,
};

describe("stripTransientNodeFields (issue #1655)", () => {
  it("names exactly React Flow's node view fields", () => {
    expect([...NODE_VIEW_FIELDS].sort()).toEqual(["dragging", "height", "measured", "resizing", "selected", "width"]);
  });

  it.each(NODE_VIEW_FIELDS.map((key) => [key]))("removes %s and keeps every other key", (key) => {
    const node = { ...storeNode(), [key]: NODE_VIEW_VALUES[key] } as Node<CanvasNodeData>;
    expect(stripTransientNodeFields(node)).toStrictEqual(storeNode());
  });

  it("removes every view field at once", () => {
    const node = { ...storeNode(), ...NODE_VIEW_VALUES } as Node<CanvasNodeData>;
    expect(stripTransientNodeFields(node)).toStrictEqual(storeNode());
  });

  it("returns a node with no view field as it is (the same object)", () => {
    const node = storeNode();
    expect(stripTransientNodeFields(node)).toBe(node);
  });
});

describe("stripTransientEdgeFields", () => {
  it.each(EDGE_VIEW_FIELDS.map((key) => [key]))("removes %s and keeps every other key", (key) => {
    const edge = { ...storeEdge(), [key]: EDGE_VIEW_VALUES[key] } as Edge<LayerEdgeData>;
    expect(stripTransientEdgeFields(edge)).toStrictEqual(storeEdge());
  });

  it("removes every view field and the render-only serverInvalidReason at once", () => {
    const base = storeEdge();
    const edge = { ...base, ...EDGE_VIEW_VALUES, data: { ...base.data!, serverInvalidReason: "no_port_path" } } as Edge<LayerEdgeData>;
    expect(stripTransientEdgeFields(edge)).toStrictEqual(storeEdge());
  });

  it("keeps an edge with no view field equal to itself", () => {
    expect(stripTransientEdgeFields(storeEdge())).toStrictEqual(storeEdge());
  });
});

describe("persistableCanvasOf: the canvas a Save sends (issue #1655)", () => {
  it("drops every node view field, narrows the device, and keeps ids, type, position, handles, and data", () => {
    const nodes = [{ ...storeNode(), ...NODE_VIEW_VALUES } as Node<CanvasNodeData>];
    const sent = persistableCanvasOf(nodes, [stripTransientEdgeFields({ ...storeEdge(), ...EDGE_VIEW_VALUES } as Edge<LayerEdgeData>)], "L2");
    const node = sent.nodes[0];
    for (const key of NODE_VIEW_FIELDS) expect(node).not.toHaveProperty(key);
    for (const key of EDGE_VIEW_FIELDS) expect(sent.edges[0]).not.toHaveProperty(key);
    const expected = storeNode();
    const { serial_number: _serial, ...narrowed } = (expected.data as unknown as { device: Record<string, unknown> }).device;
    expect(node).toStrictEqual({ ...expected, data: { ...expected.data, device: narrowed } });
    expect(sent.selectedEdgeLayer).toBe("L2");
  });

  it("two canvases that differ only in view state are sent byte-equal", () => {
    const plain = persistableCanvasOf([storeNode()], [storeEdge()], "L1");
    const viewed = persistableCanvasOf(
      [{ ...storeNode(), selected: true, dragging: false, measured: { width: 181.5, height: 72 } } as Node<CanvasNodeData>],
      [stripTransientEdgeFields({ ...storeEdge(), selected: true })],
      "L1",
    );
    expect(JSON.stringify(viewed)).toBe(JSON.stringify(plain));
  });

  it("leaves dynamic placeholders and their lines out, and keeps network elements", () => {
    const placeholder = {
      id: "ph",
      type: "dynamicPlaceholderNode",
      position: { x: 0, y: 0 },
      data: { templateId: "t", templateName: "T", templateIcon: null, count: 1 },
      selected: true,
    } as unknown as Node<CanvasNodeData>;
    const element = {
      id: "el",
      type: "networkElementNode",
      position: { x: 1, y: 1 },
      data: { element: { id: "el-1", element_type: "vlan_segment", label: "VLAN", attrs: {} } },
      measured: { width: 10, height: 10 },
    } as unknown as Node<CanvasNodeData>;
    const toPlaceholder = { ...storeEdge(), id: "e-ph", target: "ph" };
    const sent = persistableCanvasOf([storeNode(), placeholder, element], [storeEdge(), toPlaceholder], "L2");
    expect(sent.nodes.map((n) => n.id)).toEqual(["n-1", "el"]);
    expect(sent.nodes[1]).not.toHaveProperty("measured");
    expect(sent.edges.map((e) => e.id)).toEqual(["e-1"]);
  });

  const marked = (id: string) => ({ ...storeNode(), id, data: { ...storeNode().data, isProposal: true } });

  it("leaves out the items of a proposal under review, with every line on them (issue #2228)", () => {
    const own = { ...storeNode(), id: "n-2" };
    const proposalLine = { ...storeEdge(), id: "e-ai", source: "ai-1", target: "ai-2", data: { layer: "L1" as const, isProposal: true } };
    const drawnTo = { ...storeEdge(), id: "e-to", target: "ai-1" };
    const drawnFrom = { ...storeEdge(), id: "e-from", source: "ai-1" };
    const markedBetweenOwn = { ...storeEdge(), id: "e-marked", data: { layer: "L1" as const, isProposal: true } };
    const sent = persistableCanvasOf(
      [storeNode(), marked("ai-1"), own, marked("ai-2")],
      [proposalLine, storeEdge(), drawnTo, drawnFrom, markedBetweenOwn],
      "L2",
    );
    expect(sent.nodes.map((n) => n.id)).toEqual(["n-1", "n-2"]);
    expect(sent.edges.map((e) => e.id)).toEqual(["e-1"]);
  });

  it("keeps an item whose proposal mark Modify cleared (issue #2228)", () => {
    const accepted = { ...marked("ai-1"), data: { ...marked("ai-1").data, isProposal: false } };
    const sent = persistableCanvasOf([accepted], [], "L2");
    expect(sent.nodes.map((n) => n.id)).toEqual(["ai-1"]);
  });

  it("keeps a previewed version whole and drops its mark: no canvas sent carries isPreview (issue #2228)", () => {
    const preview = previewCanvasOf({ nodes: [storeNode()], edges: [storeEdge()], selectedEdgeLayer: "L2" });
    const sent = persistableCanvasOf(preview.nodes, preview.edges, "L2");
    expect(sent).toStrictEqual(persistableCanvasOf([storeNode()], [storeEdge()], "L2"));
  });
});

describe("withoutViewState: what the load drops from a stored canvas (issue #1655)", () => {
  it("drops view state from every node and line, keeps everything else", () => {
    const stored = {
      nodes: [{ ...storeNode(), ...NODE_VIEW_VALUES }],
      edges: [{ ...storeEdge(), ...EDGE_VIEW_VALUES }],
      selectedEdgeLayer: "L3" as const,
    };
    expect(withoutViewState(stored as never)).toStrictEqual({
      nodes: [storeNode()],
      edges: [storeEdge()],
      selectedEdgeLayer: "L3",
    });
  });

  it("drops a stored preview mark, so the item opens as an ordinary one (issue #2228)", () => {
    const canvas = { nodes: [storeNode()], edges: [storeEdge()], selectedEdgeLayer: "L2" as const };
    expect(withoutViewState(previewCanvasOf(canvas))).toStrictEqual(canvas);
  });

  it("reads a canvas with no node or line list as empty", () => {
    expect(withoutViewState({} as never)).toStrictEqual({ nodes: [], edges: [] });
  });
});
