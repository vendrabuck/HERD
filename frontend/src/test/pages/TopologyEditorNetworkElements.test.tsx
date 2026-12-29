import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, act } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

const { toastError, toastSuccess, toastCustom, toastDismiss } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastCustom: vi.fn(),
  toastDismiss: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(
    (msg: string) => toastSuccess(msg),
    { error: toastError, success: toastSuccess, custom: toastCustom, dismiss: toastDismiss },
  ),
}));

// React Flow renders a heavy canvas that does not work in jsdom. Stub the
// visual component but capture its props so tests can drive the page's real
// onDrop/isValidConnection/onConnect handlers, and forward onDrop so drop
// events reach the page. Mirrors TopologyEditorDynamicPlaceholders.test.tsx.
const rfProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: Record<string, unknown> & { children?: React.ReactNode }) => {
      rfProps.current = props;
      return (
        <div
          data-testid="react-flow"
          onDrop={props.onDrop as React.DragEventHandler}
          onDragOver={props.onDragOver as React.DragEventHandler}
        >
          {props.children}
        </div>
      );
    },
    Background: () => <div data-testid="rf-background" />,
    Controls: () => <div data-testid="rf-controls" />,
    MiniMap: () => <div data-testid="rf-minimap" />,
  };
});

vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return { ...actual, hydrateCanvasNodes: (d: unknown) => Promise.resolve(d) };
});

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

// Stub the attach dialog: TopologyEditorPage wiring (which dialog opens, with
// which props) is what this file tests; ElementAttachDialog's own internals
// (port selection, confirm building N edges) are covered by its own test file.
const elementAttachProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/ElementAttachDialog", () => ({
  ElementAttachDialog: (props: Record<string, unknown>) => {
    elementAttachProps.current = props;
    return <div data-testid="element-attach-dialog" />;
  },
}));

// Stub the wiring dialog the same way: the names it is opened with are what
// this file pins.
const wiringProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/WiringDialog", () => ({
  WiringDialog: (props: Record<string, unknown>) => {
    wiringProps.current = props;
    return <div data-testid="wiring-dialog" />;
  },
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import type { CanvasNodeData, NetworkElementNodeData } from "@/types/topology.types";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";
import { UNKNOWN_TEMPLATE_LABEL, UNNAMED_DEVICE_LABEL, UNNAMED_ELEMENT_LABEL } from "@/lib/canvasValues";

const TOPO_ID = "topo-1";

const PARENT_TOPOLOGY = {
  id: TOPO_ID,
  name: "Parent topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  revision: 1,
  canvas_data: null,
};

function deviceNode(id: string, deviceId: string): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id: deviceId, name: deviceId, topology_type: "PHYSICAL", status: "AVAILABLE" },
      label: deviceId,
      topologyType: "PHYSICAL",
    } as CanvasNodeData,
  };
}

function elementNode(id: string, label = "VLAN segment"): Node<CanvasNodeData> {
  return {
    id,
    type: "networkElementNode",
    position: { x: 100, y: 100 },
    data: {
      element: { id: `elem-${id}`, element_type: "vlan_segment", label, attrs: {} },
    } as CanvasNodeData,
  };
}

function placeholderNode(id: string, templateId: string, count: number): Node<CanvasNodeData> {
  return {
    id,
    type: "dynamicPlaceholderNode",
    position: { x: 100, y: 100 },
    data: { templateId, templateName: "Ubuntu VM", templateIcon: null, count } as CanvasNodeData,
  };
}

function baseHandlers() {
  return [
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
  ];
}

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

async function renderPageWithCanvas(nodes: Node<CanvasNodeData>[]) {
  const view = renderPage();
  await screen.findByText("Parent topology");
  // Seeding the store before the load lands would race the load's own clear of
  // the store, and the editor ignores input until then (issue #1588).
  await waitForCanvasReady();
  act(() => {
    useTopologyStore.setState({ nodes, edges: [], selectedEdgeLayer: "L2" });
  });
  return view;
}

function dropNetworkElement(payload: string) {
  fireEvent.drop(screen.getByTestId("react-flow"), {
    dataTransfer: {
      getData: (type: string) => (type === "application/herd-network-element" ? payload : ""),
    },
  });
}

function elementNodes() {
  return useTopologyStore.getState().nodes.filter((n) => n.type === "networkElementNode");
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

beforeEach(() => {
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  rfProps.current = null;
  elementAttachProps.current = null;
  wiringProps.current = null;
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage network elements (ADR 0012 phase 2)", () => {
  it("dropping a network element creates a networkElementNode with a fresh client-minted UUID element id", async () => {
    server.use(...baseHandlers());
    renderPage();
    await screen.findByTestId("react-flow");
    await waitForCanvasReady();

    const payload = JSON.stringify({ element_type: "vlan_segment", label: "VLAN segment" });
    dropNetworkElement(payload);

    await waitFor(() => expect(elementNodes()).toHaveLength(1));
    const data = elementNodes()[0].data as NetworkElementNodeData;
    expect(data.element.element_type).toBe("vlan_segment");
    expect(data.element.label).toBe("VLAN segment");
    // A UUID (crypto.randomUUID shape), not a template-derived or reused id.
    expect(data.element.id).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i);
  });

  it("allows multiple elements of the same type, unlike the one-placeholder-per-template rule", async () => {
    server.use(...baseHandlers());
    renderPage();
    await screen.findByTestId("react-flow");
    await waitForCanvasReady();

    const payload = JSON.stringify({ element_type: "vlan_segment", label: "VLAN segment" });
    dropNetworkElement(payload);
    await waitFor(() => expect(elementNodes()).toHaveLength(1));
    dropNetworkElement(payload);
    await waitFor(() => expect(elementNodes()).toHaveLength(2));

    // Each drop mints its own distinct element id.
    const ids = elementNodes().map((n) => (n.data as NetworkElementNodeData).element.id);
    expect(new Set(ids).size).toBe(2);
  });

  it("isValidConnection accepts a device-to-element connection", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1"), elementNode("n-elem")]);

    const isValidConnection = rfProps.current?.isValidConnection as (c: {
      source: string;
      target: string;
    }) => boolean;
    expect(isValidConnection({ source: "n-dev", target: "n-elem" })).toBe(true);
    expect(isValidConnection({ source: "n-elem", target: "n-dev" })).toBe(true);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("isValidConnection refuses element-to-element with the exact toast text and creates no edge", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([elementNode("n-elem-1", "VLAN A"), elementNode("n-elem-2", "VLAN B")]);

    const fullConnection = {
      source: "n-elem-1",
      target: "n-elem-2",
      sourceHandle: null,
      targetHandle: null,
    };
    const isValidConnection = rfProps.current?.isValidConnection as (
      c: typeof fullConnection,
    ) => boolean;
    expect(isValidConnection(fullConnection)).toBe(false);
    expect(toastError).toHaveBeenCalledWith("Network elements cannot be linked to each other", {
      id: "element-to-element",
    });

    // Even if React Flow invoked onConnect anyway, handleConnect's own guard
    // drops it: no dialog opens and no edge lands in the store.
    (rfProps.current?.onConnect as (c: typeof fullConnection) => void)(fullConnection);
    expect(useTopologyStore.getState().edges).toHaveLength(0);
    expect(screen.queryByTestId("element-attach-dialog")).not.toBeInTheDocument();
  });

  it("connecting a device to an element opens ElementAttachDialog with the right device and element props", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1"), elementNode("n-elem", "Mgmt VLAN")]);

    const connection = { source: "n-dev", target: "n-elem", sourceHandle: null, targetHandle: null };
    act(() => {
      (rfProps.current?.onConnect as (c: typeof connection) => void)(connection);
    });

    expect(await screen.findByTestId("element-attach-dialog")).toBeInTheDocument();
    expect(elementAttachProps.current).toMatchObject({
      open: true,
      deviceId: "d-1",
      deviceName: "d-1",
      elementLabel: "Mgmt VLAN",
      elementType: "vlan_segment",
    });
  });

  it("persistableCanvas KEEPS network element nodes and their edges (the placeholder-opposite rule)", async () => {
    let putBody: Record<string, unknown> | null = null;
    server.use(
      ...baseHandlers(),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        putBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(PARENT_TOPOLOGY);
      }),
    );
    await renderPageWithCanvas([
      deviceNode("n-dev", "d-1"),
      elementNode("n-elem", "Mgmt VLAN"),
      placeholderNode("n-ph", "dt-1", 2),
    ]);
    act(() => {
      useTopologyStore.setState((s) => ({
        edges: [
          {
            id: "e-attach",
            source: "n-dev",
            target: "n-elem",
            type: "layerEdge",
            data: { layer: "L2", source_port_name: "eth0" },
          },
          ...s.edges,
        ],
      }));
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalled());
    const canvas = (putBody as Record<string, unknown> | null)?.canvas_data as {
      nodes: Array<{ id: string }>;
      edges: Array<{ id: string }>;
    };
    // The element node and its attachment edge persist...
    expect(canvas.nodes.map((n) => n.id)).toContain("n-elem");
    expect(canvas.edges.map((e) => e.id)).toContain("e-attach");
    // ...while the placeholder is still stripped, exactly as before ADR 0012.
    expect(canvas.nodes.map((n) => n.id)).not.toContain("n-ph");
  });

  it("allDeviceIds excludes network element nodes (no data.device to read)", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1"), elementNode("n-elem")]);

    // Reserve Topology's device count reads allDeviceIds; an element must not
    // inflate it or throw reading a nonexistent .device.id.
    expect(screen.getByRole("button", { name: /Reserve Topology \(1 device\)/ })).toBeInTheDocument();
  });

});

// Issue #1784: a stored canvas can type a node or an edge with any string
// (cabling does not judge `type`), and React Flow looks the type up in a way
// that finds a member every object inherits. The page hands React Flow such a
// node or edge with no type, which React Flow draws as its default, keeps the
// stored type in the store, and saves it back unchanged. The drawing itself,
// through the real React Flow, is pinned in
// test/components/unknownCanvasTypes.test.tsx.
describe("TopologyEditorPage stored node and edge types it does not register (issue #1784)", () => {
  const NAMES = ["bogus_kind", ...INHERITED_MEMBER_NAMES];

  function storedCanvas() {
    return {
      nodes: [
        elementNode("n-elem"),
        elementNode("n-elem-2"),
        ...NAMES.map((name, i) => ({
          id: `n-${i}`,
          type: name,
          position: { x: 0, y: 40 * i },
          data: { label: `stored ${name}` },
        })),
      ],
      edges: [
        // Its own pair of nodes, so it is not bundled with another edge.
        { id: "e-known", source: "n-elem-2", target: "n-elem", type: "layerEdge", data: { layer: "L2" } },
        ...NAMES.map((name, i) => ({
          id: `e-${i}`,
          source: "n-elem",
          target: `n-${i}`,
          type: name,
          data: { layer: "L2" },
        })),
      ],
    };
  }

  it("hands React Flow each such node and edge with no type, keeps the stored type, and saves it back", async () => {
    let putBody: { canvas_data: ReturnType<typeof storedCanvas> } | null = null;
    server.use(
      // Ahead of baseHandlers, whose topology read has no canvas.
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json({ ...PARENT_TOPOLOGY, canvas_data: storedCanvas() }),
      ),
      ...baseHandlers(),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        putBody = JSON.parse(await request.text()) as { canvas_data: ReturnType<typeof storedCanvas> };
        return HttpResponse.json(PARENT_TOPOLOGY);
      }),
    );
    renderPage();
    await screen.findByText("Parent topology");
    await waitForCanvasReady();
    await waitFor(() => expect(useTopologyStore.getState().nodes).toHaveLength(NAMES.length + 2));

    const drawnNodes = rfProps.current!.nodes as Array<{ id: string; type?: string }>;
    const drawnEdges = rfProps.current!.edges as Array<{ id: string; type?: string }>;
    NAMES.forEach((name, i) => {
      expect(drawnNodes.find((n) => n.id === `n-${i}`)).toHaveProperty("type", undefined);
      expect(drawnEdges.find((e) => e.id === `e-${i}`)).toHaveProperty("type", undefined);
      expect(useTopologyStore.getState().nodes.find((n) => n.id === `n-${i}`)?.type).toBe(name);
      expect(useTopologyStore.getState().edges.find((e) => e.id === `e-${i}`)?.type).toBe(name);
    });
    // The editor's own types pass through as stored.
    expect(drawnNodes.find((n) => n.id === "n-elem")?.type).toBe("networkElementNode");
    expect(drawnEdges.find((e) => e.id === "e-known")?.type).toBe("layerEdge");

    // A change and a Save: the canvas sent carries every stored type unchanged.
    act(() => {
      useTopologyStore.setState((s) => ({ nodes: [...s.nodes, elementNode("n-added")] }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(putBody).not.toBeNull());
    const sent = putBody!.canvas_data;
    NAMES.forEach((name, i) => {
      expect(sent.nodes.find((n) => n.id === `n-${i}`)?.type).toBe(name);
      expect(sent.edges.find((e) => e.id === `e-${i}`)?.type).toBe(name);
    });
  });
});

// Issue #1784, the shape-level side: cabling stores null or no value at every
// part it names, any value at a part of `data` it does not judge, and any value
// at React Flow's top-level node and line fields. The canvas below holds those,
// and also a wrong type at a part cabling names (an object as a label or a
// name), which cabling refuses on write and on read, to pin the second line
// behind its check. The page loads such a canvas, names each node as the
// canvas draws it (the accessible name React Flow puts on the node, built by
// nodeDisplayName), hands React Flow a label its own node can draw, opens the
// attach and wiring dialogs with those names, and saves every stored node and
// line back unchanged. The drawing of each part, through the real React Flow,
// is pinned in test/components/unknownCanvasTypes.test.tsx.
describe("TopologyEditorPage stored nodes and lines of any shape (issue #1784)", () => {
  function storedCanvas() {
    const at = (i: number) => ({ x: 0, y: 60 * i });
    return {
      nodes: [
        { id: "dev-ok", type: "deviceNode", position: at(0), data: { label: "r1", device: { id: "d-1", name: "r1", topology_type: "PHYSICAL", status: "AVAILABLE" } } },
        { id: "dev-odd", type: "deviceNode", position: at(1), data: { label: { x: 1 }, device: { id: "d-2", name: { x: 1 }, topology_type: ["PHYSICAL"], status: 7, template_name: { t: 1 }, template_icon: { i: 1 } } } },
        { id: "dev-null", type: "deviceNode", position: at(2), data: null },
        { id: "el-null-data", type: "networkElementNode", position: at(3), data: null },
        { id: "el-empty-data", type: "networkElementNode", position: at(4), data: {} },
        { id: "el-null-element", type: "networkElementNode", position: at(5), data: { element: null } },
        { id: "el-odd-label", type: "networkElementNode", position: at(6), data: { element: { id: "e-6", element_type: { k: 1 }, label: ["x"], attrs: "a" } } },
        { id: "el-number-label", type: "networkElementNode", position: at(7), data: { element: { id: "e-7", element_type: "subnet", label: 7 } } },
        { id: "ph-null", type: "dynamicPlaceholderNode", position: at(8), data: null },
        { id: "rf-label", type: "bogus_kind", position: at(9), data: { label: { x: 1 } } },
        { id: "type-object", type: { x: 1 }, position: at(10), data: { label: "typed by an object" } },
        // Shapes cabling stores as sent: null at a part it names, and any value
        // at a top-level field it does not judge.
        { id: "dev-null-name", type: "deviceNode", position: null, data: { label: null, device: { id: "d-3", name: null, topology_type: "PHYSICAL", status: null, template_name: null } } },
        { id: "el-frame", type: "networkElementNode", position: { x: "1", y: 2 }, style: "color: red", handles: {}, extent: "x", origin: "x", initialWidth: "x", data: { element: { id: "e-12", element_type: "subnet", label: null } } },
        { id: "rf-frame", type: "default", position: { x: 5, y: 6 }, style: ["x"], handles: null, extent: null, data: { label: null } },
      ],
      edges: [
        { id: "line-odd", source: "dev-ok", target: "el-null-data", type: "layerEdge", data: { layer: { x: 1 }, source_port_name: { p: 1 }, pathHopCount: [] } },
        { id: "line-null", source: "dev-odd", target: "el-empty-data", type: "layerEdge", data: null },
        { id: "line-bundle", source: "el-number-label", target: "el-odd-label", type: "bundledEdge", data: { members: "x" } },
        { id: "line-type", source: "dev-ok", target: "rf-label", type: 7, data: { layer: "L2" } },
        { id: "line-frame", source: "rf-frame", target: "el-frame", type: "bogus_kind", label: { x: 1 }, labelStyle: "x", labelBgStyle: [1], labelBgPadding: null, data: null },
      ],
    };
  }

  const EXPECTED_NAMES: Record<string, string> = {
    "dev-ok": "Device r1",
    "dev-odd": `Device ${UNNAMED_DEVICE_LABEL}`,
    "dev-null": "Unknown device",
    "el-null-data": `Network element ${UNNAMED_ELEMENT_LABEL}`,
    "el-empty-data": `Network element ${UNNAMED_ELEMENT_LABEL}`,
    "el-null-element": `Network element ${UNNAMED_ELEMENT_LABEL}`,
    "el-odd-label": `Network element ${UNNAMED_ELEMENT_LABEL}`,
    "el-number-label": "Network element 7",
    "ph-null": `Dynamic placeholder ${UNKNOWN_TEMPLATE_LABEL}`,
    "rf-label": "Unknown device",
    "type-object": "Unknown device",
    "dev-null-name": `Device ${UNNAMED_DEVICE_LABEL}`,
    "el-frame": `Network element ${UNNAMED_ELEMENT_LABEL}`,
    "rf-frame": "Unknown device",
  };

  async function loadStoredCanvas(onPut?: (body: { canvas_data: ReturnType<typeof storedCanvas> }) => void) {
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json({ ...PARENT_TOPOLOGY, canvas_data: storedCanvas() }),
      ),
      ...baseHandlers(),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        onPut?.(JSON.parse(await request.text()) as { canvas_data: ReturnType<typeof storedCanvas> });
        return HttpResponse.json(PARENT_TOPOLOGY);
      }),
    );
    renderPage();
    await screen.findByText("Parent topology");
    await waitForCanvasReady();
    await waitFor(() => expect(useTopologyStore.getState().nodes).toHaveLength(storedCanvas().nodes.length));
  }

  it("names each node as the canvas draws it and hands React Flow a label it can draw", async () => {
    await loadStoredCanvas();
    const drawnNodes = rfProps.current!.nodes as Array<{ id: string; ariaLabel?: string; data?: unknown }>;
    for (const [id, name] of Object.entries(EXPECTED_NAMES)) {
      expect(drawnNodes.find((n) => n.id === id)?.ariaLabel, id).toBe(name);
    }
    expect(drawnNodes.find((n) => n.id === "rf-label")?.data).toEqual({ label: "" });
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
  });

  it("hands React Flow each top-level field in a shape it can use, and keeps the stored one in the store", async () => {
    await loadStoredCanvas();
    const drawnNodes = rfProps.current!.nodes as Array<Record<string, unknown>>;
    const drawnEdges = rfProps.current!.edges as Array<Record<string, unknown>>;
    const drawn = (id: string) => drawnNodes.find((n) => n.id === id)!;
    const stored = (id: string) => useTopologyStore.getState().nodes.find((n) => n.id === id) as unknown as Record<string, unknown>;

    expect(drawn("dev-null-name").position).toEqual({ x: 0, y: 0 });
    expect(stored("dev-null-name").position).toBeNull();
    expect(drawn("el-frame").position).toEqual({ x: 0, y: 0 });
    for (const key of ["style", "handles", "extent", "origin", "initialWidth"]) {
      expect(drawn("el-frame"), key).not.toHaveProperty(key);
      expect(stored("el-frame")[key], key).toEqual(storedCanvas().nodes.find((n) => n.id === "el-frame")![key as "style"]);
    }
    expect(drawn("rf-frame").position).toEqual({ x: 5, y: 6 });
    for (const key of ["style", "handles", "extent"]) expect(drawn("rf-frame"), key).not.toHaveProperty(key);
    // A usable position is handed over as the stored object.
    expect(drawn("dev-ok").position).toBe(useTopologyStore.getState().nodes.find((n) => n.id === "dev-ok")!.position);

    const line = drawnEdges.find((e) => e.id === "line-frame")!;
    for (const key of ["label", "labelStyle", "labelBgStyle", "labelBgPadding"]) expect(line, key).not.toHaveProperty(key);
    expect(useTopologyStore.getState().edges.find((e) => e.id === "line-frame")).toMatchObject({
      label: { x: 1 },
      labelStyle: "x",
      labelBgStyle: [1],
      labelBgPadding: null,
    });
  });

  it("hands React Flow an ordinary node and line as the same object on every render", async () => {
    await loadStoredCanvas();
    const before = rfProps.current!;
    const ordinaryNode = (before.nodes as Array<{ id: string }>).find((n) => n.id === "dev-ok");
    const ordinaryLine = (before.edges as Array<{ id: string }>).find((e) => e.id === "line-odd");
    // A new node and a new line: the page builds what it hands React Flow again.
    act(() => {
      useTopologyStore.setState((s) => ({
        nodes: [...s.nodes, elementNode("n-added")],
        edges: [...s.edges, { id: "e-added", source: "dev-ok", target: "n-added", type: "layerEdge", data: { layer: "L2" } }],
      }));
    });
    await waitFor(() => expect((rfProps.current!.edges as unknown[]).length).toBe(storedCanvas().edges.length + 1));
    expect((rfProps.current!.nodes as Array<{ id: string }>).find((n) => n.id === "dev-ok")).toBe(ordinaryNode);
    expect((rfProps.current!.edges as Array<{ id: string }>).find((e) => e.id === "line-odd")).toBe(ordinaryLine);
  });

  it.each([
    ["dev-ok", "dev-null-name", "r1", UNNAMED_DEVICE_LABEL],
    ["dev-null-name", "dev-ok", UNNAMED_DEVICE_LABEL, "r1"],
  ])("connecting %s to %s opens the wiring dialog with the names the canvas draws", async (source, target, sourceName, targetName) => {
    await loadStoredCanvas();
    const connection = { source, target, sourceHandle: null, targetHandle: null };
    act(() => {
      (rfProps.current?.onConnect as (c: typeof connection) => void)(connection);
    });
    expect(await screen.findByTestId("wiring-dialog")).toBeInTheDocument();
    expect(wiringProps.current).toMatchObject({ sourceDeviceName: sourceName, targetDeviceName: targetName });
  });

  it.each(["el-null-data", "el-null-element", "el-odd-label"])(
    "connecting a device to the element %s opens the attach dialog with the names the canvas draws",
    async (elementId) => {
      await loadStoredCanvas();
      const connection = { source: "dev-odd", target: elementId, sourceHandle: null, targetHandle: null };
      act(() => {
        (rfProps.current?.onConnect as (c: typeof connection) => void)(connection);
      });
      expect(await screen.findByTestId("element-attach-dialog")).toBeInTheDocument();
      expect(elementAttachProps.current).toMatchObject({
        deviceId: "d-2",
        deviceName: UNNAMED_DEVICE_LABEL,
        deviceTopologyType: "",
        elementLabel: UNNAMED_ELEMENT_LABEL,
      });
    },
  );

  it("saves every stored node and line back unchanged", async () => {
    let putBody: { canvas_data: ReturnType<typeof storedCanvas> } | null = null;
    await loadStoredCanvas((body) => {
      putBody = body;
    });
    act(() => {
      useTopologyStore.setState((s) => ({ nodes: [...s.nodes, elementNode("n-added")] }));
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(putBody).not.toBeNull());
    const sent = putBody!.canvas_data;
    const stored = storedCanvas();
    // A dynamic placeholder is never saved (it stands for instances that do not
    // exist yet), whatever its data; every other stored node is sent as stored.
    for (const node of stored.nodes.filter((n) => n.type !== "dynamicPlaceholderNode")) {
      expect(sent.nodes.find((n) => n.id === node.id), node.id).toEqual(node);
    }
    expect(sent.nodes.map((n) => n.id)).not.toContain("ph-null");
    for (const edge of stored.edges) {
      expect(sent.edges.find((e) => e.id === edge.id), edge.id).toEqual(edge);
    }
  });
});
