import { render } from "@testing-library/react";
import { Position, ReactFlow, ReactFlowProvider, type Edge, type Node } from "@xyflow/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CANVAS_EDGE_TYPES, CANVAS_NODE_TYPES } from "@/components/topology-editor/canvasTypes";
import {
  REACT_FLOW_EDGE_TYPES,
  REACT_FLOW_NODE_TYPES,
  withDrawableType,
} from "@/lib/canvasRenderTypes";
import {
  ELEMENT_LABELS,
  NETWORK_ELEMENT_TYPES,
  UNKNOWN_ELEMENT_LABEL,
  elementIcon,
  elementTypeLabel,
  UNKNOWN_ELEMENT_ICON,
} from "@/lib/networkElements";
import { useTopologyStore } from "@/stores/topologyStore";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

// Issue #1784: no string in stored canvas data breaks the topology editor's
// render. Cabling stores any string as a node's or edge's `type` and as a
// network element's `element_type`, and React Flow and the element node look
// each one up in a table of components, icons, or labels. Each is drawn here
// through the real React Flow with the editor's own tables, with an ordinary
// unknown string and every name a plain object inherits (`constructor`,
// `toString`, `__proto__`, ...): the canvas renders, and each draws as the
// unknown string does.

const UNKNOWN = "bogus_kind";
const NAMES = [UNKNOWN, ...INHERITED_MEMBER_NAMES];

// Fixed sizes and handles, so React Flow positions nodes and edges without
// measuring the DOM, which jsdom cannot do.
const HANDLES = [
  { type: "source" as const, position: Position.Bottom, x: 50, y: 40, width: 1, height: 1, id: null },
  { type: "target" as const, position: Position.Top, x: 50, y: 0, width: 1, height: 1, id: null },
];

function node(id: string, type: unknown, data: Record<string, unknown> = { label: `label-${id}` }): Node {
  return { id, type: type as string, position: { x: 0, y: id === "a" ? 0 : 200 }, width: 100, height: 40, handles: HANDLES, data };
}

function elementNode(id: string, elementType: unknown): Node {
  return node(id, "networkElementNode", {
    element: { id: `el-${id}`, element_type: elementType, label: `element ${id}`, attrs: {} },
  });
}

/** The canvas as the editor hands it to React Flow: every item through withDrawableType. */
function draw(nodes: Node[], edges: Edge[] = []) {
  return render(
    <div style={{ width: 800, height: 600 }}>
      <ReactFlowProvider>
        <ReactFlow
          nodes={nodes.map((n) => withDrawableType(n, CANVAS_NODE_TYPES, REACT_FLOW_NODE_TYPES))}
          edges={edges.map((e) => withDrawableType(e, CANVAS_EDGE_TYPES, REACT_FLOW_EDGE_TYPES))}
          nodeTypes={CANVAS_NODE_TYPES}
          edgeTypes={CANVAS_EDGE_TYPES}
        />
      </ReactFlowProvider>
    </div>,
  );
}

function drawnNode(container: HTMLElement, id: string): HTMLElement {
  const found = container.querySelector<HTMLElement>(`.react-flow__node[data-id="${id}"]`);
  if (!found) throw new Error(`node ${id} was not drawn`);
  return found;
}

function drawnEdges(container: HTMLElement): HTMLElement[] {
  return Array.from(container.querySelectorAll<HTMLElement>(".react-flow__edge"));
}

let consoleError: ReturnType<typeof vi.spyOn>;
beforeEach(() => {
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
  // React Flow reports a type it does not know through console.warn in
  // development; a render error would come through console.error.
  consoleError = vi.spyOn(console, "error");
});
afterEach(() => {
  expect(consoleError).not.toHaveBeenCalled();
  consoleError.mockRestore();
});

describe("a stored node or edge type the editor does not register draws as React Flow's default (issue #1784)", () => {
  it.each(NAMES)("a node typed %s", (name) => {
    const { container } = draw([node("a", name), elementNode("b", "subnet")]);
    const drawn = drawnNode(container, "a");
    expect(drawn.classList).toContain("react-flow__node-default");
    expect(drawn.textContent).toBe("label-a");
    // The rest of the canvas is drawn too.
    expect(drawnNode(container, "b").textContent).toContain("element b");
  });

  it.each(NAMES)("an edge typed %s", (name) => {
    const { container } = draw([node("a", "default"), node("b", "default")], [{ id: "e", source: "a", target: "b", type: name }]);
    const edges = drawnEdges(container);
    expect(edges).toHaveLength(1);
    expect(edges[0].classList).toContain("react-flow__edge-default");
    expect(edges[0].querySelector(".react-flow__edge-path")).not.toBeNull();
  });

  it("keeps every type the editor registers and every type React Flow draws itself", () => {
    for (const type of [...Object.keys(CANVAS_NODE_TYPES), ...REACT_FLOW_NODE_TYPES]) {
      const item = node("a", type);
      expect(withDrawableType(item, CANVAS_NODE_TYPES, REACT_FLOW_NODE_TYPES)).toBe(item);
    }
    for (const type of [...Object.keys(CANVAS_EDGE_TYPES), ...REACT_FLOW_EDGE_TYPES]) {
      const item: Edge = { id: "e", source: "a", target: "b", type };
      expect(withDrawableType(item, CANVAS_EDGE_TYPES, REACT_FLOW_EDGE_TYPES)).toBe(item);
    }
    for (const type of [undefined, null]) {
      const item = node("a", type);
      expect(withDrawableType(item, CANVAS_NODE_TYPES, REACT_FLOW_NODE_TYPES)).toBe(item);
    }
  });

  it("names each React Flow type exactly as React Flow draws it", () => {
    for (const type of REACT_FLOW_NODE_TYPES) {
      const { container, unmount } = draw([node("a", type)]);
      expect(drawnNode(container, "a").classList).toContain(`react-flow__node-${type}`);
      unmount();
    }
    for (const type of REACT_FLOW_EDGE_TYPES) {
      const { container, unmount } = draw([node("a", "default"), node("b", "default")], [{ id: "e", source: "a", target: "b", type }]);
      expect(drawnEdges(container)[0].classList).toContain(`react-flow__edge-${type}`);
      unmount();
    }
  });

  it("hands over a copy with no type for any other value, and leaves the stored item alone", () => {
    for (const type of [...NAMES, "", 7, { kind: "x" }]) {
      const item = node("a", type);
      const drawable = withDrawableType(item, CANVAS_NODE_TYPES, REACT_FLOW_NODE_TYPES);
      expect(drawable).not.toBe(item);
      expect(drawable.type).toBeUndefined();
      expect(item.type).toBe(type);
      expect({ ...drawable, type: item.type }).toEqual(item);
    }
  });
});

describe("a network element whose stored type the editor does not know (issue #1784)", () => {
  it.each(NAMES)("element_type %s draws a generic element with the type as its label", (name) => {
    const { container } = draw([elementNode("a", name)]);
    const drawn = drawnNode(container, "a");
    expect(drawn.textContent).toBe(`${name}element a`);
    expect(drawn.querySelector("svg.lucide-shapes")).not.toBeNull();
  });

  it.each(["", null, undefined, 3])("element_type %s draws a generic element labelled as unknown", (value) => {
    const { container } = draw([elementNode("a", value)]);
    const drawn = drawnNode(container, "a");
    expect(drawn.textContent).toBe(`${UNKNOWN_ELEMENT_LABEL}element a`);
    expect(drawn.querySelector("svg.lucide-shapes")).not.toBeNull();
  });

  it("each known type keeps its own icon and label", () => {
    for (const entry of NETWORK_ELEMENT_TYPES) {
      const { container, unmount } = draw([elementNode("a", entry.type)]);
      const drawn = drawnNode(container, "a");
      expect(drawn.textContent).toBe(`${entry.label}element a`);
      expect(drawn.querySelector("svg.lucide-shapes")).toBeNull();
      expect(elementIcon(entry.type)).toBe(entry.icon);
      expect(elementTypeLabel(entry.type)).toBe(ELEMENT_LABELS[entry.type]);
      unmount();
    }
  });

  it.each(NAMES)("the lookups answer %s with the fallback, never an inherited member", (name) => {
    expect(elementIcon(name)).toBe(UNKNOWN_ELEMENT_ICON);
    expect(elementTypeLabel(name)).toBe(name);
  });
});
