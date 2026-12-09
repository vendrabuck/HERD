import { cleanup, fireEvent, render, within } from "@testing-library/react";
import { MiniMap, Position, ReactFlow, ReactFlowProvider, type Edge, type Node } from "@xyflow/react";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import {
  CANVAS_EDGE_TYPES,
  CANVAS_NODE_TYPES,
  drawableEdge,
  drawableNode,
} from "@/components/topology-editor/canvasTypes";
import {
  EDGE_FIELD_CHECKS,
  NODE_FIELD_CHECKS,
  REACT_FLOW_EDGE_TYPES,
  REACT_FLOW_NODE_TYPES,
  withDrawableEdgeFields,
  withDrawableLabel,
  withDrawableNodeFields,
  withDrawableType,
} from "@/lib/canvasRenderTypes";
import { persistableCanvasOf } from "@/lib/canvasPersist";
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

/**
 * The canvas as the editor hands it to React Flow (the page's renderNodes and
 * renderEdges): every node through drawableNode and every line through
 * drawableEdge, with the page's fitView and MiniMap, which read every node's
 * position and size.
 */
function draw(nodes: Node[], edges: Edge[] = []) {
  return render(
    <div style={{ width: 800, height: 600 }}>
      <ReactFlowProvider>
        <ReactFlow
          nodes={nodes.map(drawableNode)}
          edges={edges.map(drawableEdge)}
          nodeTypes={CANVAS_NODE_TYPES}
          edgeTypes={CANVAS_EDGE_TYPES}
          fitView
        >
          <MiniMap />
        </ReactFlow>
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

// Issue #1784, the shape-level side: no stored canvas value at any part a node
// or line component reads breaks the render. Cabling stores null or no value
// at every part it names and any value at the parts it does not judge (a
// placeholder's template fields, a line's `members`, the editor-only keys); it
// refuses a wrong type at a part it names, and the cases below draw those too,
// as the second line behind its check. Each registered node and line type is
// drawn here through the real React Flow with the editor's tables: its whole
// `data` as each shape below, and each part it reads as each value below,
// starting from data that draws normally. Every case draws the item with no
// console error (afterEach) and no object turned into text.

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

/** Each type, the data it draws from normally, and the path of every part it reads. */
type ReadsTable = ReadonlyArray<[string, Record<string, unknown>, ReadonlyArray<readonly (string | number)[]>]>;

const NODE_CASES: ReadsTable = [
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

const EDGE_CASES: ReadsTable = [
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

function expectDrawnAsText(element: HTMLElement) {
  expect(element.textContent ?? "").not.toContain("[object");
  expect(element.textContent ?? "").not.toContain("function");
}

/** `[type, shape name, data]`: each type's whole `data` as each of DATA_SHAPES. */
function shapeCases(table: ReadsTable) {
  return table.flatMap(([type]) => DATA_SHAPES.map(([shape, value]) => [type, shape, value] as const));
}

/** `[type, path, value name, data]`: each type's data with each part it reads set to each of FIELD_VALUES. */
function partCases(table: ReadsTable) {
  return table.flatMap(([type, base, paths]) =>
    paths.flatMap((path) =>
      FIELD_VALUES.map(([kind, value]) => [type, path.join("."), kind, withPart(base, path, value)] as const),
    ),
  );
}

const nodeShapeCases = shapeCases(NODE_CASES);
const nodePartCases = partCases(NODE_CASES);
const edgeShapeCases = shapeCases(EDGE_CASES);
const edgePartCases = partCases(EDGE_CASES);

/** Draws one line of `type` between two plain nodes, expands a bundle, and returns the drawn canvas. */
function drawLine(type: string, data: unknown): HTMLElement {
  const edge = { id: "e", source: "a", target: "b", type } as Edge;
  if (data !== MISSING) edge.data = data as Record<string, unknown>;
  const { container } = draw([node("a", "default"), node("b", "default")], [edge]);
  const lines = drawnEdges(container);
  expect(lines).toHaveLength(1);
  const countButton = within(container).queryByRole("button", { name: /connections/ });
  if (countButton) fireEvent.click(countButton);
  return container;
}

describe("a stored node of any shape draws (issue #1784)", () => {
  it.each(nodeShapeCases)("a %s node whose data is %s", (type, _shape, value) => {
    const { container } = draw([shapedNode(type, value === MISSING ? undefined : value)]);
    expectDrawnAsText(drawnNode(container, "a"));
  });

  it.each(nodePartCases)("a %s node whose %s is %s", (type, _path, _kind, data) => {
    const { container } = draw([shapedNode(type, data)]);
    expectDrawnAsText(drawnNode(container, "a"));
  });

  it.each([7, { kind: "x" }, ["deviceNode"], true, ""])("a node whose type is %j draws as React Flow's default", (type) => {
    const { container } = draw([node("a", type)]);
    const drawn = drawnNode(container, "a");
    expect(drawn.classList).toContain("react-flow__node-default");
    expect(drawn.textContent).toBe("label-a");
  });

  it.each(DATA_SHAPES.filter(([, v]) => v === MISSING || typeof v !== "object" || v === null || Array.isArray(v) || Object.keys(v).length === 0))(
    "an element node whose data is %s draws as an element of unknown type with no name",
    (_shape, value) => {
      const { container } = draw([shapedNode("networkElementNode", value === MISSING ? undefined : value)]);
      const drawn = drawnNode(container, "a");
      expect(drawn.textContent).toBe(`${UNKNOWN_ELEMENT_LABEL}${UNNAMED_ELEMENT_LABEL}`);
      expect(drawn.querySelector("svg.lucide-shapes")).not.toBeNull();
    },
  );

  it.each([null, "text", 7, [], ["x"]])("an element node whose element is %j draws as an element of unknown type with no name", (element) => {
    const { container } = draw([shapedNode("networkElementNode", { element })]);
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
    const { container } = draw([shapedNode("networkElementNode", withPart(ELEMENT_DATA, ["element", "label"], label))]);
    expect(drawnNode(container, "a").textContent).toBe(`Subnet${shown}`);
  });

  it.each([MISSING, null, { n: 1 }, ["x"]])("a device name stored as %j draws as the unnamed device", (name) => {
    const { container } = draw([shapedNode("deviceNode", withPart(DEVICE_DATA, ["device", "name"], name))]);
    expect(drawnNode(container, "a").textContent).toContain(UNNAMED_DEVICE_LABEL);
  });

  it.each([null, "text", 7, [], {}])("a placeholder whose data is %j draws the unknown template with no count", (data) => {
    const { container } = draw([shapedNode("dynamicPlaceholderNode", data)]);
    const drawn = drawnNode(container, "a");
    expect(drawn.textContent).toContain(UNKNOWN_TEMPLATE_LABEL);
    expect((drawn.querySelector("input") as HTMLInputElement).value).toBe("");
    expect(drawn.querySelector("img")).toBeNull();
  });

  it.each([{ x: 1 }, [{}], {}])("a label React Flow draws itself, stored as %j, draws as no label", (label) => {
    for (const type of ["bogus_kind", ...REACT_FLOW_NODE_TYPES.filter((t) => t !== "group")]) {
      const { container, unmount } = draw([shapedNode(type, { label })]);
      expect(drawnNode(container, "a").textContent).toBe("");
      unmount();
    }
  });

  it("an element whose stored data is not an object can still be renamed", () => {
    useTopologyStore.setState({ nodes: [shapedNode("networkElementNode", null) as Node<CanvasNodeData>], edges: [] });
    const { container } = draw([shapedNode("networkElementNode", null)]);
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
    const { container } = draw([node("a", "default"), node("b", "default")], [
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

// Issue #1784: what each node and line type draws for the shapes that reach
// the editor from cabling: no `data` at all, and a null name (cabling accepts
// null at every part it names). Exact text, so each fallback is pinned.
describe("what each node and line type draws with no data or a null name (issue #1784)", () => {
  it.each<[string, unknown, string]>([
    ["deviceNode", MISSING, "Unknown deviceNo device on this node"],
    ["deviceNode", { device: { id: "d-1", name: null } }, UNNAMED_DEVICE_LABEL],
    // A device with every drawn field null: the name falls back, the template
    // name and the status (not AVAILABLE, so drawn) are empty, and the
    // topology badge draws nothing.
    [
      "deviceNode",
      { label: "r1", device: { id: "d-1", name: null, template_name: null, status: null, topology_type: null } },
      UNNAMED_DEVICE_LABEL,
    ],
    ["dynamicPlaceholderNode", MISSING, `DYNAMIC${UNKNOWN_TEMPLATE_LABEL}InstancesCreated at activation`],
    [
      "dynamicPlaceholderNode",
      { templateId: "tpl-1", templateName: null, templateIcon: null, count: 2 },
      `DYNAMIC${UNKNOWN_TEMPLATE_LABEL}InstancesCreated at activation`,
    ],
    ["networkElementNode", MISSING, `${UNKNOWN_ELEMENT_LABEL}${UNNAMED_ELEMENT_LABEL}`],
    ["networkElementNode", { element: { id: "e-1", element_type: "subnet", label: null } }, `Subnet${UNNAMED_ELEMENT_LABEL}`],
    ["bogus_kind", MISSING, ""],
    ["bogus_kind", { label: null }, ""],
    ["default", MISSING, ""],
    ["default", { label: null }, ""],
    ["input", MISSING, ""],
    ["input", { label: null }, ""],
    ["output", MISSING, ""],
    ["output", { label: null }, ""],
  ])("a %s node with data %j draws %j", (type, data, shown) => {
    const { container } = draw([shapedNode(type, data === MISSING ? undefined : data)]);
    expect(drawnNode(container, "a").textContent).toBe(shown);
  });

  it.each<[string, unknown, string]>([
    ["layerEdge", MISSING, "L2"],
    ["layerEdge", { layer: "L2", source_port_name: null, target_port_name: null }, "L2"],
    // A hop count with no text shows as 0.
    ["layerEdge", { layer: "L2", portsCabled: true, pathValid: true, pathHopCount: null }, "L20 hops"],
    ["bundledEdge", MISSING, "0 connections"],
    [
      "bundledEdge",
      { members: [{ id: "m-1", data: { layer: "L2", source_port_name: null, target_port_name: null } }] },
      "1 connections? to ?L2",
    ],
  ])("a %s line with data %j draws %j", (type, data, shown) => {
    const container = drawLine(type, data);
    expect(container.querySelector(".react-flow__edgelabel-renderer")?.textContent).toBe(shown);
  });

  it.each([{ i: 1 }, ["/icons/vm.svg"], 7, true])("a placeholder icon stored as %j draws the plain box", (icon) => {
    const { container } = draw([shapedNode("dynamicPlaceholderNode", { ...PLACEHOLDER_DATA, templateIcon: icon })]);
    const drawn = drawnNode(container, "a");
    expect(drawn.querySelector("img")).toBeNull();
    expect(drawn.querySelector("span.bg-gray-300")).not.toBeNull();
  });

  it("a placeholder icon stored as text draws the icon", () => {
    const { container } = draw([shapedNode("dynamicPlaceholderNode", PLACEHOLDER_DATA)]);
    expect(drawnNode(container, "a").querySelector("img")?.getAttribute("src")).toBe("/icons/vm.svg");
  });

  it("a bundle member with no id and one whose id is \"0\" each get their own row", () => {
    const container = drawLine(
      "bundledEdge",
      withPart(BUNDLE_DATA, ["members"], [
        { data: { ...LINE_DATA, source_port_name: "eth7" } },
        { id: "0", data: { ...LINE_DATA, source_port_name: "eth8" } },
        { id: "m-dup", data: { ...LINE_DATA, source_port_name: "eth9" } },
        { id: "m-dup", data: { ...LINE_DATA, source_port_name: "eth10" } },
      ]),
    );
    for (const port of ["eth7", "eth8", "eth9", "eth10"]) {
      expect(within(container).getByText((_c, el) => el?.tagName === "SPAN" && el.textContent === `${port} to eth1`)).toBeInTheDocument();
    }
  });
});

// Issue #1784: a placeholder's count and template name are parts of `data`
// cabling does not judge, so each can hold any JSON value, and a store written
// by code can hold NaN or an infinity. Exact drawn values, so each fallback is
// pinned: the count input shows only a finite number, the name shows text, a
// finite number, or a boolean as its text, and drawing writes nothing back.
//
// Each count: `[name, what the count input shows, stored count]`.
const PLACEHOLDER_COUNTS: ReadonlyArray<[string, string, unknown]> = [
  ["a whole number", "3", 3],
  ["zero", "0", 0],
  ["a fraction", "2.5", 2.5],
  ["a numeric string", "", "3"],
  ["an empty string", "", ""],
  ["NaN", "", Number.NaN],
  ["Infinity", "", Number.POSITIVE_INFINITY],
  ["minus Infinity", "", Number.NEGATIVE_INFINITY],
  ["null", "", null],
  ["absent", "", MISSING],
  ["true", "", true],
  ["false", "", false],
  ["a list", "", [3]],
  ["an object", "", { n: 3 }],
];

describe("what a placeholder draws for each stored count and template name (issue #1784)", () => {
  it.each(PLACEHOLDER_COUNTS)("a count stored as %s draws %j in the input and stays as stored", (_name, shown, count) => {
    const stored = shapedNode("dynamicPlaceholderNode", withPart(PLACEHOLDER_DATA, ["count"], count)) as Node<CanvasNodeData>;
    useTopologyStore.setState({ nodes: [stored], edges: [] });
    const { container } = draw([stored]);
    expect((drawnNode(container, "a").querySelector("input") as HTMLInputElement).value).toBe(shown);
    const [kept] = useTopologyStore.getState().nodes;
    expect(kept).toBe(stored);
    expect(Object.is((kept.data as { count?: unknown }).count, count === MISSING ? undefined : count)).toBe(true);
  });

  it("a save leaves a placeholder out, whatever its stored count (TOPO-UI-7)", () => {
    for (const [, , count] of PLACEHOLDER_COUNTS) {
      const stored = shapedNode("dynamicPlaceholderNode", withPart(PLACEHOLDER_DATA, ["count"], count)) as Node<CanvasNodeData>;
      expect(persistableCanvasOf([stored], [], "L2").nodes).toEqual([]);
    }
  });

  it.each<[string, string, unknown]>([
    ["text", "Ubuntu VM", "Ubuntu VM"],
    ["an empty string", "", ""],
    ["a number", "7", 7],
    ["false", "false", false],
    ["NaN", UNKNOWN_TEMPLATE_LABEL, Number.NaN],
    ["null", UNKNOWN_TEMPLATE_LABEL, null],
    ["absent", UNKNOWN_TEMPLATE_LABEL, MISSING],
    ["a list", UNKNOWN_TEMPLATE_LABEL, ["Ubuntu VM"]],
    ["an object", UNKNOWN_TEMPLATE_LABEL, { name: "Ubuntu VM" }],
  ])("a template name stored as %s draws %j", (_name, shown, templateName) => {
    const { container } = draw([shapedNode("dynamicPlaceholderNode", withPart(PLACEHOLDER_DATA, ["templateName"], templateName))]);
    const drawn = drawnNode(container, "a");
    expect(drawn.textContent).toBe(`DYNAMIC${shown}InstancesCreated at activation`);
    expect(drawn.querySelector("input")?.getAttribute("aria-label")).toBe(`Instance count for ${shown}`);
  });
});

describe("renaming a network element (issue #1784)", () => {
  function seedAndDraw(data: unknown) {
    const stored = shapedNode("networkElementNode", data) as Node<CanvasNodeData>;
    useTopologyStore.setState({ nodes: [stored], edges: [] });
    const { container } = draw([stored]);
    return { stored, container };
  }

  function rename(container: HTMLElement, name: string, typed: string | null) {
    fireEvent.doubleClick(within(drawnNode(container, "a")).getByRole("button", { name: `Edit label for ${name}` }));
    const input = within(drawnNode(container, "a")).getByRole("textbox") as HTMLInputElement;
    if (typed !== null) fireEvent.change(input, { target: { value: typed } });
    fireEvent.blur(input);
    return input;
  }

  it.each(["", "   "])("an empty draft %j changes nothing in the store or in the saved canvas", (typed) => {
    for (const label of ["net a", null]) {
      const { stored, container } = seedAndDraw(withPart(ELEMENT_DATA, ["element", "label"], label));
      const savedBefore = persistableCanvasOf([stored], [], "L2");
      rename(container, label ?? UNNAMED_ELEMENT_LABEL, typed);
      const { nodes } = useTopologyStore.getState();
      expect(nodes[0]).toBe(stored);
      expect(persistableCanvasOf(nodes, [], "L2")).toEqual(savedBefore);
      expect(JSON.stringify(persistableCanvasOf(nodes, [], "L2"))).not.toContain(UNNAMED_ELEMENT_LABEL);
      cleanup();
    }
  });

  it("a stored number label left as it is stays a number", () => {
    const { stored, container } = seedAndDraw(withPart(ELEMENT_DATA, ["element", "label"], 7));
    const input = rename(container, "7", null);
    expect(input.value).toBe("7");
    expect(useTopologyStore.getState().nodes[0]).toBe(stored);
    expect((useTopologyStore.getState().nodes[0].data as { element: { label: unknown } }).element.label).toBe(7);
  });

  it("a draft that differs from the stored text is written, trimmed", () => {
    const { container } = seedAndDraw(ELEMENT_DATA);
    rename(container, "net a", "  core net  ");
    expect(useTopologyStore.getState().nodes[0].data).toEqual({
      ...ELEMENT_DATA,
      element: { ...ELEMENT_DATA.element, label: "core net" },
    });
  });
});

// Issue #1784: React Flow's own top-level node and line fields. Cabling does
// not judge them, and React Flow fails its render on some values of these
// (withDrawableNodeFields and withDrawableEdgeFields hand each over usable).
// Every top-level field React Flow 13 declares on a node (NodeBase and Node)
// and on a line (EdgeBase and Edge) is drawn here with each JSON value: the
// canvas draws with no console error. Not enumerated: `id`, `source`, and
// `target` (cabling holds each to a string or null), `type` and `data`
// (above), and `ariaRole`, `domAttributes`, `interactionWidth`, and
// `labelBgBorderRadius`, which React Flow draws for every value but with a
// React development warning for some (a boolean, or `domAttributes` as text).
const TOP_LEVEL_VALUES: ReadonlyArray<[string, unknown]> = [
  ["null", null],
  ["a string", "x"],
  ["a number", 7],
  ["a boolean", true],
  ["a list", [1]],
  ["an object", { a: 1 }],
  ["an empty object", {}],
];
const NODE_TOP_LEVEL_KEYS = [
  "position",
  "sourcePosition",
  "targetPosition",
  "hidden",
  "selected",
  "dragging",
  "draggable",
  "selectable",
  "connectable",
  "deletable",
  "dragHandle",
  "width",
  "height",
  "initialWidth",
  "initialHeight",
  "parentId",
  "zIndex",
  "extent",
  "expandParent",
  "ariaLabel",
  "origin",
  "handles",
  "measured",
  "resizing",
  "style",
  "className",
  "focusable",
];
const EDGE_TOP_LEVEL_KEYS = [
  "sourceHandle",
  "targetHandle",
  "animated",
  "hidden",
  "deletable",
  "selectable",
  "selected",
  "markerStart",
  "markerEnd",
  "zIndex",
  "ariaLabel",
  "label",
  "labelStyle",
  "labelShowBg",
  "labelBgStyle",
  "labelBgPadding",
  "style",
  "className",
  "reconnectable",
  "focusable",
  "pathOptions",
];
const TOP_LEVEL_NODE_TYPES: ReadonlyArray<[string, Record<string, unknown>]> = [
  ["deviceNode", DEVICE_DATA],
  ["dynamicPlaceholderNode", PLACEHOLDER_DATA],
  ["networkElementNode", ELEMENT_DATA],
  ["bogus_kind", { label: "stored" }],
];
const TOP_LEVEL_EDGE_TYPES: ReadonlyArray<[string, Record<string, unknown>]> = [
  ["layerEdge", LINE_DATA],
  ["bundledEdge", BUNDLE_DATA],
  ["bogus_kind", {}],
  ["smoothstep", {}],
];

describe("a stored top-level node or line field React Flow reads (issue #1784)", () => {
  // jsdom has no SVG layout; React Flow's own line measures its label's box.
  beforeAll(() => {
    (SVGElement.prototype as unknown as { getBBox: () => DOMRect }).getBBox = () =>
      ({ x: 0, y: 0, width: 20, height: 10 }) as DOMRect;
  });
  afterAll(() => {
    delete (SVGElement.prototype as unknown as { getBBox?: unknown }).getBBox;
  });

  const nodeCases = TOP_LEVEL_NODE_TYPES.flatMap(([type, data]) =>
    NODE_TOP_LEVEL_KEYS.flatMap((key) => TOP_LEVEL_VALUES.map(([kind, value]) => [type, key, kind, data, value] as const)),
  );
  it.each(nodeCases)("a %s node whose %s is %s draws", (type, key, _kind, data, value) => {
    const item = { ...shapedNode(type, data), [key]: value } as Node;
    const { container } = draw([item, node("b", "default")]);
    expect(container.querySelector(".react-flow__node[data-id=\"b\"]")).not.toBeNull();
    expectDrawnAsText(container);
  });

  // React Flow sizes a node it has not measured from `width`, `height`,
  // `initialWidth`, and `initialHeight`, so each is drawn on a node without
  // the fixed size the cases above give it.
  const sizeCases = ["width", "height", "initialWidth", "initialHeight"].flatMap((key) =>
    TOP_LEVEL_VALUES.map(([kind, value]) => [key, kind, value] as const),
  );
  it.each(sizeCases)("an unmeasured node whose %s is %s draws", (key, _kind, value) => {
    const item = { id: "a", type: "networkElementNode", position: { x: 0, y: 0 }, data: ELEMENT_DATA, [key]: value } as Node;
    const { container } = draw([item]);
    expectDrawnAsText(drawnNode(container, "a"));
  });

  const edgeCases = TOP_LEVEL_EDGE_TYPES.flatMap(([type, data]) =>
    EDGE_TOP_LEVEL_KEYS.flatMap((key) => TOP_LEVEL_VALUES.map(([kind, value]) => [type, key, kind, data, value] as const)),
  );
  it.each(edgeCases)("a %s line whose %s is %s draws", (type, key, _kind, data, value) => {
    const line = { id: "e", source: "a", target: "b", type, label: "stored", data, [key]: value } as Edge;
    const { container } = draw([node("a", "default"), node("b", "default")], [line]);
    // React Flow leaves out a hidden line and one whose handle it cannot find.
    expect(drawnEdges(container).length).toBeLessThanOrEqual(1);
    expect(drawnNode(container, "a")).not.toBeNull();
    expectDrawnAsText(container);
  });

  /** Where React Flow draws a node stored at `position`. */
  function drawnAt(position: unknown): string {
    const { position: _stored, ...rest } = shapedNode("networkElementNode", ELEMENT_DATA);
    const item = (position === MISSING ? rest : { ...rest, position }) as unknown as Node;
    const { container, unmount } = draw([item]);
    const transform = drawnNode(container, "a").style.transform;
    unmount();
    return transform;
  }

  it.each<[string, unknown]>([
    ["null", null],
    ["text", "x"],
    ["a number", 7],
    ["a list", [0, 0]],
    ["an object without y", { x: 5 }],
    ["text coordinates", { x: "1", y: "2" }],
    ["absent", MISSING],
  ])("a node whose position is %s is drawn at the origin", (_name, position) => {
    expect(drawnAt(position)).toBe(drawnAt({ x: 0, y: 0 }));
  });

  it("a node whose position is usable is drawn there", () => {
    expect(drawnAt({ x: 40, y: 80 })).toBe("translate(40px, 80px)");
  });

  it.each<[string, unknown]>([
    ["an object", { x: 1 }],
    ["a list", ["lbl"]],
    ["a number", 7],
    ["a boolean", true],
  ])("a line label stored as %s is not drawn; a text label is", (_name, label) => {
    const lines: Edge[] = [
      { id: "e1", source: "a", target: "b", label: label as unknown as string },
      { id: "e2", source: "b", target: "a", label: "stored text" },
    ];
    const { container } = draw([node("a", "default"), node("b", "default")], lines);
    const texts = Array.from(container.querySelectorAll(".react-flow__edge-text")).map((t) => t.textContent);
    expect(texts).toEqual(["stored text"]);
  });
});

describe("withDrawableNodeFields and withDrawableEdgeFields (issue #1784)", () => {
  const ORDINARY_NODES: Node[] = [
    // As the editor stores and loads it.
    { id: "n", type: "deviceNode", position: { x: 12.5, y: 40 }, data: DEVICE_DATA },
    // As React Flow hands it back after measuring and a selection.
    {
      id: "n",
      type: "networkElementNode",
      position: { x: 0, y: 0 },
      data: ELEMENT_DATA,
      width: 160,
      height: 110,
      initialWidth: 160,
      initialHeight: 110,
      measured: { width: 160, height: 110 },
      selected: true,
      dragging: false,
      handles: [],
      style: { opacity: 0.5 },
      extent: "parent",
      origin: [0.5, 0.5],
      className: "x",
      zIndex: 2,
    },
    { id: "n", position: { x: 0, y: 0 }, data: {}, extent: [[0, 0], [100, 100]], style: undefined },
  ];
  const ORDINARY_EDGES: Edge[] = [
    { id: "e", source: "a", target: "b", type: "layerEdge", data: LINE_DATA, sourceHandle: "top", targetHandle: null },
    { id: "e", source: "a", target: "b", label: "text", style: { stroke: "red" }, labelStyle: {}, labelBgStyle: {}, labelBgPadding: [2, 4] },
  ];

  it("hands back an ordinary node or line itself", () => {
    for (const item of ORDINARY_NODES) expect(withDrawableNodeFields(item)).toBe(item);
    for (const item of ORDINARY_EDGES) expect(withDrawableEdgeFields(item)).toBe(item);
  });

  it("checks exactly the fields its docstring names", () => {
    expect(NODE_FIELD_CHECKS.map(([key]) => key)).toEqual([
      "style",
      "handles",
      "extent",
      "origin",
      "width",
      "height",
      "initialWidth",
      "initialHeight",
    ]);
    expect(EDGE_FIELD_CHECKS.map(([key]) => key)).toEqual(["label", "style", "labelStyle", "labelBgStyle", "labelBgPadding"]);
  });

  it.each<[string, unknown]>([
    ["style", "color: red"],
    ["style", ["x"]],
    ["style", null],
    ["handles", {}],
    ["handles", null],
    ["extent", "x"],
    ["extent", null],
    ["extent", [0, 0]],
    ["extent", [[0, 0], [1, "1"]]],
    ["origin", "x"],
    ["origin", [0]],
    ["origin", [0, null]],
    ["width", "100"],
    ["height", Number.NaN],
    ["initialWidth", {}],
    ["initialHeight", true],
  ])("leaves out a node's %s stored as %j, and only it", (key, value) => {
    const stored = { id: "n", type: "deviceNode", position: { x: 1, y: 2 }, data: DEVICE_DATA, [key]: value };
    const drawable = withDrawableNodeFields(stored);
    expect(drawable).not.toBe(stored);
    expect(drawable).not.toHaveProperty(key);
    expect({ ...drawable, [key]: value }).toEqual(stored);
    expect(stored).toHaveProperty(key, value);
  });

  it("keeps the stored key order in the copy, the fixed position in its own place", () => {
    const fixed = { id: "n", position: null, type: "deviceNode", data: DEVICE_DATA };
    expect(Object.keys(withDrawableNodeFields(fixed))).toEqual(["id", "position", "type", "data"]);
    // With an unusable field too: that key is gone, the others keep their order.
    const both = { id: "n", position: null, style: "x", type: "deviceNode", data: DEVICE_DATA };
    expect(Object.keys(withDrawableNodeFields(both))).toEqual(["id", "position", "type", "data"]);
  });

  it("hands over a node whose position is not usable at the origin, and only that changes", () => {
    const stored = { id: "n", type: "deviceNode", position: null, data: DEVICE_DATA, style: "x" };
    const drawable = withDrawableNodeFields(stored);
    expect(drawable).toEqual({ id: "n", type: "deviceNode", position: { x: 0, y: 0 }, data: DEVICE_DATA });
    expect(stored.position).toBeNull();
    expect(stored.style).toBe("x");
  });

  it.each<[string, unknown]>([
    ["label", { x: 1 }],
    ["label", 7],
    ["label", null],
    ["style", "stroke: red"],
    ["style", [1]],
    ["labelStyle", "x"],
    ["labelBgStyle", 7],
    ["labelBgPadding", null],
    ["labelBgPadding", [2]],
  ])("leaves out a line's %s stored as %j, and only it", (key, value) => {
    const stored = { id: "e", source: "a", target: "b", data: LINE_DATA, [key]: value };
    const drawable = withDrawableEdgeFields(stored);
    expect(drawable).not.toBe(stored);
    expect(drawable).not.toHaveProperty(key);
    expect({ ...drawable, [key]: value }).toEqual(stored);
  });

  it("keeps a stored key named __proto__ as an own entry of the copy", () => {
    const stored = JSON.parse('{"id": "n", "position": null, "style": "x", "__proto__": {"k": 1}}') as Node;
    const drawable = withDrawableNodeFields(stored);
    expect(Object.prototype.hasOwnProperty.call(drawable, "__proto__")).toBe(true);
    expect(Object.getPrototypeOf(drawable)).toBe(Object.prototype);
    const line = JSON.parse('{"id": "e", "source": "a", "target": "b", "label": {}, "__proto__": {"k": 1}}') as Edge;
    expect(Object.prototype.hasOwnProperty.call(withDrawableEdgeFields(line), "__proto__")).toBe(true);
  });
});
