import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, act, createEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Routes, Route } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

// Covers TopologyEditorPage.tsx surfaces the other TopologyEditor*.test.tsx
// files leave untouched: handleElementAttachConfirm/Cancel (Network Elements
// mocks ElementAttachDialog but never fires its onConfirm/onCancel), a plain
// device drag-drop (only the dynamic-template and network-element drop
// branches are covered elsewhere), the existingWiredElementDevicePortIds
// derivation with a pre-existing canvas edge, and handleAIProposal's edge
// mapping (role to node id, an edge whose role does not resolve).

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(
    (msg: string) => toastSuccess(msg),
    { error: toastError, success: toastSuccess, custom: vi.fn(), dismiss: vi.fn() },
  ),
}));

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
          {props.children as React.ReactNode}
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

// Stub the attach dialog to drive the page's real onConfirm/onCancel handlers
// directly, mirroring TopologyEditorWiring.test.tsx's stub of the same
// component. This file is about the PAGE's own handlers, not the dialog's
// internal port-selection UI (covered by ElementAttachDialog's own tests).
const elementAttachProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/ElementAttachDialog", () => ({
  ElementAttachDialog: (props: Record<string, unknown>) => {
    elementAttachProps.current = props;
    return <div data-testid="element-attach-dialog" />;
  },
}));

// Stub AIDialog to drive handleAIProposal's edge-mapping branch directly.
const aiDialogProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: Record<string, unknown>) => {
    aiDialogProps.current = props;
    return props.open ? <div data-testid="ai-dialog" /> : null;
  },
}));

import { server } from "../mocks/server";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import type { CanvasNodeData } from "@/types/topology.types";
import type { AIGenerateResponse } from "@/types/ai.types";

const TOPO_ID = "topo-attach-1";

const PARENT_TOPOLOGY = {
  id: TOPO_ID,
  name: "Parent topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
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

function elementNode(id: string, label = "VLAN A"): Node<CanvasNodeData> {
  return {
    id,
    type: "networkElementNode",
    position: { x: 100, y: 100 },
    data: { element: { id: `elem-${id}`, element_type: "vlan_segment", label, attrs: {} } } as CanvasNodeData,
  };
}

function baseHandlers() {
  return [
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
  ];
}

function renderPage() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// Issue #1566: the editor ignores a drop, a connection, and an AI proposal
// until its own canvas load has landed (`canvasReady`, issue #1315). That flag
// flips in a promise callback AFTER the render that first shows the topology's
// name and the canvas, so a test that acts as soon as either appears races the
// flip: on a slow runner the event reaches the handler while it still reads
// false and is dropped, and a later wait for its effect times out. The
// "Loading canvas..." cover is rendered exactly while the flag is false, so its
// removal is the condition to wait for.
async function waitForCanvasReady() {
  await waitFor(() => expect(screen.queryByText("Loading canvas...")).not.toBeInTheDocument());
}

async function renderPageWithCanvas(nodes: Node<CanvasNodeData>[]) {
  const view = renderPage();
  await screen.findByText("Parent topology");
  // Seeding the store before the load lands would also race the load's own
  // clear of the store.
  await waitForCanvasReady();
  act(() => {
    useTopologyStore.setState({ nodes, edges: [], selectedEdgeLayer: "L2" });
  });
  return view;
}

// Every drop lands at the pointer (321, 123). The mocked ReactFlow registers
// no DOM node, so screenToFlowPosition returns the screen point as is, and the
// node's position is exactly the pointer's (TOPO-UI-4: a drop goes where it is
// dropped, never through the keyboard add's free-slot search).
const DROP_POINT = { x: 321, y: 123 };

function dropDevice(payload: string) {
  const target = screen.getByTestId("react-flow");
  const ev = createEvent.drop(target, {
    dataTransfer: {
      getData: (type: string) => (type === "application/herd-device" ? payload : ""),
    },
  });
  // jsdom's DragEvent ignores clientX and clientY in its init dict.
  Object.defineProperty(ev, "clientX", { value: DROP_POINT.x });
  Object.defineProperty(ev, "clientY", { value: DROP_POINT.y });
  fireEvent(target, ev);
}

// A device dropped after a drop that must add nothing: its node is the sign
// that the earlier drop has been handled.
const SENTINEL_DEVICE = JSON.stringify({
  id: "d-sentinel",
  name: "sentinel",
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
});

function nodeDeviceIds(): string[] {
  return useTopologyStore
    .getState()
    .nodes.map((n) => (n.data as { device?: { id?: string } }).device?.id ?? "");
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
  aiDialogProps.current = null;
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage plain device drag-drop", () => {
  it("dropping a device creates a deviceNode at the drop position", async () => {
    server.use(...baseHandlers());
    renderPage();
    await screen.findByTestId("react-flow");
    await waitForCanvasReady();

    const payload = JSON.stringify({
      id: "d-new",
      name: "new-switch",
      topology_type: "PHYSICAL",
      status: "AVAILABLE",
    });
    dropDevice(payload);

    await waitFor(() => {
      const node = useTopologyStore.getState().nodes.find((n) => n.type === "deviceNode");
      expect(node).toBeDefined();
    });
    const node = useTopologyStore.getState().nodes.find((n) => n.type === "deviceNode")!;
    expect((node.data as { label: string }).label).toBe("new-switch");
    expect(node.position).toEqual(DROP_POINT);
  });

  it("a device dropped onto an occupied spot still lands exactly on the pointer", async () => {
    server.use(...baseHandlers());
    const occupant = { ...deviceNode("n-occupant", "d-occupant"), position: { ...DROP_POINT } };
    await renderPageWithCanvas([occupant]);

    dropDevice(SENTINEL_DEVICE);
    await waitFor(() => expect(nodeDeviceIds()).toContain("d-sentinel"));

    const dropped = useTopologyStore
      .getState()
      .nodes.find((n) => (n.data as { device?: { id?: string } }).device?.id === "d-sentinel")!;
    expect(dropped.position).toEqual(DROP_POINT);
  });

  it("dropping a device already on the canvas is a no-op (no duplicate node)", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-existing")]);

    const payload = JSON.stringify({
      id: "d-existing",
      name: "existing",
      topology_type: "PHYSICAL",
      status: "AVAILABLE",
    });
    dropDevice(payload);
    // A drop is handled synchronously and in order, so once a later drop of
    // another device has landed, the duplicate drop above has been handled
    // too; waiting for it replaces a fixed delay that proved nothing.
    dropDevice(SENTINEL_DEVICE);
    await waitFor(() => expect(nodeDeviceIds()).toContain("d-sentinel"));

    expect(nodeDeviceIds()).toEqual(["d-existing", "d-sentinel"]);
  });

  it("a drop with no device/template/element payload is a no-op", async () => {
    server.use(...baseHandlers());
    renderPage();
    await screen.findByTestId("react-flow");
    await waitForCanvasReady();

    fireEvent.drop(screen.getByTestId("react-flow"), {
      dataTransfer: { getData: () => "" },
    });
    dropDevice(SENTINEL_DEVICE);
    await waitFor(() => expect(nodeDeviceIds()).toContain("d-sentinel"));

    expect(nodeDeviceIds()).toEqual(["d-sentinel"]);
  });
});

describe("TopologyEditorPage handleElementAttachConfirm/Cancel", () => {
  it("confirm adds one attachment edge per selected port, device as source, and clears the pending state", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1"), elementNode("n-elem", "Mgmt VLAN")]);

    const connection = { source: "n-dev", target: "n-elem", sourceHandle: null, targetHandle: null };
    act(() => {
      (rfProps.current?.onConnect as (c: typeof connection) => void)(connection);
    });
    await screen.findByTestId("element-attach-dialog");

    const onConfirm = elementAttachProps.current?.onConfirm as (
      selections: Array<{ portId: string; portName: string }>,
    ) => void;
    act(() =>
      onConfirm([
        { portId: "p1", portName: "eth1" },
        { portId: "p2", portName: "eth2" },
      ]),
    );

    await waitFor(() => expect(useTopologyStore.getState().edges).toHaveLength(2));
    const edges = useTopologyStore.getState().edges;
    expect(edges.every((e) => e.source === "n-dev" && e.target === "n-elem")).toBe(true);
    expect(edges.map((e) => e.data?.source_port_name)).toEqual(["eth1", "eth2"]);
    // The pending attach state cleared: the dialog is gone.
    expect(screen.queryByTestId("element-attach-dialog")).not.toBeInTheDocument();
  });

  it("cancel clears the pending attach state and adds no edge", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1"), elementNode("n-elem")]);

    const connection = { source: "n-dev", target: "n-elem", sourceHandle: null, targetHandle: null };
    act(() => {
      (rfProps.current?.onConnect as (c: typeof connection) => void)(connection);
    });
    await screen.findByTestId("element-attach-dialog");

    const onCancel = elementAttachProps.current?.onCancel as () => void;
    act(() => onCancel());

    await waitFor(() =>
      expect(screen.queryByTestId("element-attach-dialog")).not.toBeInTheDocument(),
    );
    expect(useTopologyStore.getState().edges).toHaveLength(0);
  });

  it("existingWiredElementDevicePortIds includes a port already wired to the pending device by an existing edge", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1"), elementNode("n-elem")]);
    act(() => {
      useTopologyStore.setState({
        edges: [
          {
            id: "existing-e1",
            source: "n-dev",
            target: "n-elem",
            type: "layerEdge",
            data: { layer: "L2", source_port_id: "p-already-wired", source_port_name: "eth0" },
          },
        ],
      });
    });

    const connection = { source: "n-dev", target: "n-elem", sourceHandle: null, targetHandle: null };
    act(() => {
      (rfProps.current?.onConnect as (c: typeof connection) => void)(connection);
    });
    await screen.findByTestId("element-attach-dialog");

    const wired = elementAttachProps.current?.existingWiredPortIds as ReadonlySet<string>;
    expect(wired.has("p-already-wired")).toBe(true);
  });
});

describe("TopologyEditorPage handleAIProposal edge mapping", () => {
  it("maps proposal edges by role to the newly created node ids", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([]);

    const response: AIGenerateResponse = {
      purpose: "Two-node proposal",
      devices: [
        { role: "leaf1", device: { id: "d-1", name: "leaf1", topology_type: "PHYSICAL", status: "AVAILABLE" } },
        { role: "leaf2", device: { id: "d-2", name: "leaf2", topology_type: "PHYSICAL", status: "AVAILABLE" } },
      ],
      edges: [{ source_role: "leaf1", target_role: "leaf2", layer: "L2" }],
      notes: "",
      file_summaries: [],
    } as unknown as AIGenerateResponse;

    const onProposal = aiDialogProps.current?.onProposal as (r: AIGenerateResponse) => void;
    act(() => onProposal(response));

    await waitFor(() => expect(useTopologyStore.getState().edges).toHaveLength(1));
    const edge = useTopologyStore.getState().edges[0];
    const nodes = useTopologyStore.getState().nodes;
    const leaf1Node = nodes.find((n) => (n.data as { device?: { id?: string } }).device?.id === "d-1")!;
    const leaf2Node = nodes.find((n) => (n.data as { device?: { id?: string } }).device?.id === "d-2")!;
    expect(edge.source).toBe(leaf1Node.id);
    expect(edge.target).toBe(leaf2Node.id);
    expect(edge.data?.layer).toBe("L2");
    expect(edge.data?.isProposal).toBe(true);
  });

  it("skips an edge whose role does not resolve to a proposed device, without crashing", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([]);

    const response: AIGenerateResponse = {
      purpose: "Dangling role edge",
      devices: [
        { role: "leaf1", device: { id: "d-1", name: "leaf1", topology_type: "PHYSICAL", status: "AVAILABLE" } },
      ],
      edges: [{ source_role: "leaf1", target_role: "does-not-exist", layer: "L2" }],
      notes: "",
      file_summaries: [],
    } as unknown as AIGenerateResponse;

    const onProposal = aiDialogProps.current?.onProposal as (r: AIGenerateResponse) => void;
    expect(() => act(() => onProposal(response))).not.toThrow();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.some((n) => n.type === "deviceNode")).toBe(true),
    );
    // The one proposed device landed; no edge was added for the dangling role.
    expect(useTopologyStore.getState().edges).toHaveLength(0);
  });
});
