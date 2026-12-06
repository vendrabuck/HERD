import { fireEvent, render, within } from "@testing-library/react";
import { Position, ReactFlow, ReactFlowProvider, type Edge, type Node } from "@xyflow/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { CANVAS_EDGE_TYPES, CANVAS_NODE_TYPES } from "@/components/topology-editor/canvasTypes";
import {
  REACT_FLOW_EDGE_TYPES,
  REACT_FLOW_NODE_TYPES,
  withDrawableLabel,
  withDrawableType,
} from "@/lib/canvasRenderTypes";
import { UNKNOWN_TEMPLATE_LABEL, UNNAMED_DEVICE_LABEL, UNNAMED_ELEMENT_LABEL } from "@/lib/canvasValues";
import {
  ELEMENT_LABELS,
  NETWORK_ELEMENT_TYPES,
  UNKNOWN_ELEMENT_LABEL,
  elementIcon,
  elementTypeLabel,
  UNKNOWN_ELEMENT_ICON,
} from "@/lib/networkElements";
import { useTopologyStore } from "@/stores/topologyStore";
import type { CanvasNodeData } from "@/types/topology.types";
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

// Issue #1784, the shape-level side: no stored canvas value, of any JSON type,
// at any part a node or line component reads, breaks the render. Cabling
// accepts null or an absent key at every part it names and does not judge the
// rest (a placeholder's template fields, a line's `members`, the editor-only
// keys), and a canvas imported or written before a check existed may hold
// anything. Each registered node and line type is drawn here through the real
// React Flow with the editor's tables: its whole `data` as each shape below,
// and each part it reads as each value below, starting from data that draws
// normally. Every case draws the item with no console error (afterEach) and
// no object turned into text.

const MISSING = Symbol("missing");
const DATA_SHAPES: ReadonlyArray<[string, unknown]> = [
  ["absent", MISSING],
  ["null", null],
  ["an empty object", {}],
  ["a string", "text"],
  ["a number", 7],
  ["a boolean", true],
  ["an empty array", []],
  ["an array of objects", [{ label: "x" }]],
];
const FIELD_VALUES: ReadonlyArray<[string, unknown]> = [
  ["absent", MISSING],
  ["null", null],
  ["an empty string", ""],
  ["a string", "text"],
  ["a number", 7],
  ["a boolean", false],
  ["an object", { label: "x" }],
  ["an empty object", {}],
  ["an array", ["x"]],
  ["an array of objects", [{ label: "x" }]],
];

/** `base` with the part at `path` set to `value`, or removed for MISSING. */
function withPart(base: Record<string, unknown>, path: readonly (string | number)[], value: unknown): unknown {
  if (path.length === 0) return value === MISSING ? undefined : value;
  const copy = structuredClone(base) as Record<string | number, unknown>;
  let at = copy;
  for (const key of path.slice(0, -1)) at = at[key] as Record<string | number, unknown>;
  const last = path[path.length - 1];
  if (value === MISSING) delete at[last];
  else at[last] = value;
  return copy;
}

const DEVICE_DATA = {
  label: "r1",
  topologyType: "PHYSICAL",
  isProposal: false,
  l3: { routes: [] },
  device: {
    id: "dev-1",
    name: "r1",
    topology_type: "PHYSICAL",
    connection_type: "SSH",
    status: "AVAILABLE",
    template_name: "Router",
    template_icon: "/icons/router.svg",
  },
};
const PLACEHOLDER_DATA = { templateId: "tpl-1", templateName: "Ubuntu VM", templateIcon: "/icons/vm.svg", count: 2 };
const ELEMENT_DATA = {
  isProposal: false,
  element: { id: "el-1", element_type: "subnet", label: "net a", attrs: { cidr: "10.0.0.0/24" } },
};
const LINE_DATA = {
  layer: "L2",
  source_port_name: "eth0",
  target_port_name: "eth1",
  sourcePort: "p-1",
  targetPort: "p-2",
  isProposal: false,
  portsCabled: true,
  pathValid: true,
  pathHopCount: 2,
};
const BUNDLE_DATA = {
  isReadOnly: false,
  members: [
    { id: "m-1", data: LINE_DATA },
    { id: "m-2", data: { ...LINE_DATA, layer: "L3" } },
  ],
};

// Each node type, the data it draws from normally, and every part it reads.
const NODE_CASES: ReadonlyArray<[string, Record<string, unknown>, ReadonlyArray<readonly (string | number)[]>]> = [
  [
    "deviceNode",
    DEVICE_DATA,
    [
      ["label"],
      ["isProposal"],
      ["l3ValidationInvalid"],
      ["l3"],
      ["l3", "routes"],
      ["device"],
      ["device", "name"],
      ["device", "topology_type"],
      ["device", "status"],
      ["device", "template_name"],
      ["device", "template_icon"],
    ],
  ],
  ["dynamicPlaceholderNode", PLACEHOLDER_DATA, [["templateName"], ["templateIcon"], ["count"], ["templateId"]]],
  [
    "networkElementNode",
    ELEMENT_DATA,
    [["isProposal"], ["element"], ["element", "label"], ["element", "element_type"], ["element", "id"], ["element", "attrs"]],
  ],
  // Drawn by React Flow's own components: a type the editor does not register
  // (handed over with no type) and React Flow's own types.
  ["bogus_kind", { label: "stored" }, [["label"]]],
  ["default", { label: "stored" }, [["label"]]],
  ["input", { label: "stored" }, [["label"]]],
  ["output", { label: "stored" }, [["label"]]],
];

const EDGE_CASES: ReadonlyArray<[string, Record<string, unknown>, ReadonlyArray<readonly (string | number)[]>]> = [
  [
    "layerEdge",
    LINE_DATA,
    [
      ["layer"],
      ["source_port_name"],
      ["target_port_name"],
      ["isProposal"],
      ["portsCabled"],
      ["pathValid"],
      ["pathHopCount"],
      ["diffStatus"],
      ["serverInvalidReason"],
    ],
  ],
  [
    "bundledEdge",
    BUNDLE_DATA,
    [
      ["isReadOnly"],
      ["members"],
      ["members", 0],
      ["members", 0, "id"],
      ["members", 0, "data"],
      ["members", 0, "data", "layer"],
      ["members", 0, "data", "source_port_name"],
      ["members", 0, "data", "target_port_name"],
      ["members", 0, "data", "portsCabled"],
      ["members", 0, "data", "pathValid"],
      ["members", 0, "data", "pathHopCount"],
      ["members", 0, "data", "serverInvalidReason"],
    ],
  ],
];

function shapedNode(type: string, data: unknown): Node {
  const item = { id: "a", type, position: { x: 0, y: 0 }, width: 100, height: 40, handles: HANDLES } as Node;
  if (data !== undefined) item.data = data as Record<string, unknown>;
  return item;
}

/** The canvas as the editor hands it to React Flow, labels included. */
function drawShaped(nodes: Node[], edges: Edge[] = []) {
  return draw(nodes.map((n) => withDrawableLabel(n)), edges);
}

function expectDrawnAsText(element: HTMLElement) {
  expect(element.textContent ?? "").not.toContain("[object");
  expect(element.textContent ?? "").not.toContain("function");
}

const nodeShapeCases = NODE_CASES.flatMap(([type]) => DATA_SHAPES.map(([shape, value]) => [type, shape, value] as const));
const nodePartCases = NODE_CASES.flatMap(([type, base, paths]) =>
  paths.flatMap((path) =>
    FIELD_VALUES.map(([kind, value]) => [type, path.join("."), kind, withPart(base, path, value)] as const),
  ),
);
const edgeShapeCases = EDGE_CASES.flatMap(([type]) => DATA_SHAPES.map(([shape, value]) => [type, shape, value] as const));
const edgePartCases = EDGE_CASES.flatMap(([type, base, paths]) =>
  paths.flatMap((path) =>
    FIELD_VALUES.map(([kind, value]) => [type, path.join("."), kind, withPart(base, path, value)] as const),
  ),
);

/** Draws one line of `type` between two plain nodes, expands a bundle, and returns the line. */
function drawLine(type: string, data: unknown): HTMLElement {
  const edge = { id: "e", source: "a", target: "b", type } as Edge;
  if (data !== MISSING) edge.data = data as Record<string, unknown>;
  const { container } = drawShaped([node("a", "default"), node("b", "default")], [edge]);
  const lines = drawnEdges(container);
  expect(lines).toHaveLength(1);
  const countButton = within(container).queryByRole("button", { name: /connections/ });
  if (countButton) fireEvent.click(countButton);
  return container;
}

describe("a stored node of any shape draws (issue #1784)", () => {
  it.each(nodeShapeCases)("a %s node whose data is %s", (type, _shape, value) => {
    const { container } = drawShaped([shapedNode(type, value === MISSING ? undefined : value)]);
    expectDrawnAsText(drawnNode(container, "a"));
  });

  it.each(nodePartCases)("a %s node whose %s is %s", (type, _path, _kind, data) => {
    const { container } = drawShaped([shapedNode(type, data)]);
    expectDrawnAsText(drawnNode(container, "a"));
  });

  it.each([7, { kind: "x" }, ["deviceNode"], true, ""])("a node whose type is %j draws as React Flow's default", (type) => {
    const { container } = drawShaped([node("a", type)]);
    const drawn = drawnNode(container, "a");
    expect(drawn.classList).toContain("react-flow__node-default");
    expect(drawn.textContent).toBe("label-a");
  });

  it.each(DATA_SHAPES.filter(([, v]) => v === MISSING || typeof v !== "object" || v === null || Array.isArray(v) || Object.keys(v).length === 0))(
    "an element node whose data is %s draws as an element of unknown type with no name",
    (_shape, value) => {
      const { container } = drawShaped([shapedNode("networkElementNode", value === MISSING ? undefined : value)]);
      const drawn = drawnNode(container, "a");
      expect(drawn.textContent).toBe(`${UNKNOWN_ELEMENT_LABEL}${UNNAMED_ELEMENT_LABEL}`);
      expect(drawn.querySelector("svg.lucide-shapes")).not.toBeNull();
    },
  );

  it.each([null, "text", 7, [], ["x"]])("an element node whose element is %j draws as an element of unknown type with no name", (element) => {
    const { container } = drawShaped([shapedNode("networkElementNode", { element })]);
    expect(drawnNode(container, "a").textContent).toBe(`${UNKNOWN_ELEMENT_LABEL}${UNNAMED_ELEMENT_LABEL}`);
  });

  it.each([
    [MISSING, UNNAMED_ELEMENT_LABEL],
    [null, UNNAMED_ELEMENT_LABEL],
    [{ label: "x" }, UNNAMED_ELEMENT_LABEL],
    [["x"], UNNAMED_ELEMENT_LABEL],
    [7, "7"],
    [false, "false"],
    ["", ""],
  ])("an element label stored as %j draws as %j", (label, shown) => {
    const { container } = drawShaped([shapedNode("networkElementNode", withPart(ELEMENT_DATA, ["element", "label"], label))]);
    expect(drawnNode(container, "a").textContent).toBe(`Subnet${shown}`);
  });

  it.each([MISSING, null, { n: 1 }, ["x"]])("a device name stored as %j draws as the unnamed device", (name) => {
    const { container } = drawShaped([shapedNode("deviceNode", withPart(DEVICE_DATA, ["device", "name"], name))]);
    expect(drawnNode(container, "a").textContent).toContain(UNNAMED_DEVICE_LABEL);
  });

  it.each([null, "text", 7, [], {}])("a placeholder whose data is %j draws the unknown template with no count", (data) => {
    const { container } = drawShaped([shapedNode("dynamicPlaceholderNode", data)]);
    const drawn = drawnNode(container, "a");
    expect(drawn.textContent).toContain(UNKNOWN_TEMPLATE_LABEL);
    expect((drawn.querySelector("input") as HTMLInputElement).value).toBe("");
    expect(drawn.querySelector("img")).toBeNull();
  });

  it.each([{ x: 1 }, [{}], {}])("a label React Flow draws itself, stored as %j, draws as no label", (label) => {
    for (const type of ["bogus_kind", ...REACT_FLOW_NODE_TYPES.filter((t) => t !== "group")]) {
      const { container, unmount } = drawShaped([shapedNode(type, { label })]);
      expect(drawnNode(container, "a").textContent).toBe("");
      unmount();
    }
  });

  it("an element whose stored data is not an object can still be renamed", () => {
    useTopologyStore.setState({ nodes: [shapedNode("networkElementNode", null) as Node<CanvasNodeData>], edges: [] });
    const { container } = drawShaped([shapedNode("networkElementNode", null)]);
    fireEvent.doubleClick(within(drawnNode(container, "a")).getByRole("button", { name: `Edit label for ${UNNAMED_ELEMENT_LABEL}` }));
    const input = within(drawnNode(container, "a")).getByRole("textbox");
    // The rename starts empty, not from the fallback text.
    expect((input as HTMLInputElement).value).toBe("");
    fireEvent.change(input, { target: { value: "core net" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(useTopologyStore.getState().nodes[0].data).toEqual({ element: { label: "core net" } });
  });
});

describe("withDrawableLabel (issue #1784)", () => {
  it("leaves a node alone unless its data.label is an object or a list", () => {
    for (const data of [undefined, null, "text", 7, [], {}, { label: "x" }, { label: 7 }, { label: null }, { label: true }]) {
      const item = shapedNode("bogus_kind", data);
      expect(withDrawableLabel(item)).toBe(item);
    }
  });

  it("hands over a copy with an empty label and leaves the stored node alone", () => {
    for (const label of [{ x: 1 }, [], ["x"], [{}]]) {
      const item = shapedNode("bogus_kind", { label, other: 1 });
      const drawable = withDrawableLabel(item);
      expect(drawable).not.toBe(item);
      expect(drawable.data).toEqual({ label: "", other: 1 });
      expect(item.data).toEqual({ label, other: 1 });
    }
  });
});

describe("a stored line of any shape draws (issue #1784)", () => {
  it.each(edgeShapeCases)("a %s line whose data is %s", (type, _shape, value) => {
    expectDrawnAsText(drawLine(type, value));
  });

  it.each(edgePartCases)("a %s line whose %s is %s", (type, _path, _kind, data) => {
    expectDrawnAsText(drawLine(type, data));
  });

  it.each([7, { kind: "x" }, ["layerEdge"], true, ""])("a line whose type is %j draws as React Flow's default", (type) => {
    const { container } = drawShaped([node("a", "default"), node("b", "default")], [
      { id: "e", source: "a", target: "b", type: type as string },
    ]);
    expect(drawnEdges(container)[0].classList).toContain("react-flow__edge-default");
  });

  it.each([MISSING, null, "text", 7, {}, [{ x: 1 }]])("a bundled line whose members are %j draws no members", (members) => {
    const container = drawLine("bundledEdge", withPart(BUNDLE_DATA, ["members"], members));
    expect(within(container).getByRole("button", { name: /connections/ }).textContent).toBe(
      Array.isArray(members) ? `${members.length} connections` : "0 connections",
    );
  });

  it.each([
    [{ n: 1 }, "L2"],
    [["L3"], "L2"],
    [null, "L2"],
    [7, "7"],
  ])("a bundled member's layer stored as %j shows as %j", (layer, shown) => {
    const container = drawLine("bundledEdge", withPart(BUNDLE_DATA, ["members", 0, "data", "layer"], layer));
    expect(within(container).getAllByText(shown).length).toBeGreaterThan(0);
  });

  it.each([{ x: 1 }, ["no_path"], 7])("a stored serverInvalidReason of %j is not drawn as a status", (reason) => {
    const container = drawLine("layerEdge", { ...LINE_DATA, pathValid: undefined, serverInvalidReason: reason });
    expect(container.textContent).not.toContain("no_path");
    expect(container.textContent).not.toContain("7");
  });

  it.each([{ x: 1 }, ["eth9"], 7, null])("a layer line's port name stored as %j is not drawn", (name) => {
    const container = drawLine("layerEdge", { ...LINE_DATA, source_port_name: name, target_port_name: name });
    expect(container.textContent).not.toContain("eth9");
    expect(container.textContent).not.toContain(" - ");
  });
});
