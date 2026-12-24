import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Link, Route, Routes } from "react-router-dom";
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeChangeset, type Node } from "@xyflow/react";

/**
 * Issue #1342, the guard against the REAL canvas: unlike the other editor
 * suites, this file does not mock React Flow or the canvas hydration. The
 * editor loads a stored canvas through its own load path (inventory batch
 * hydration, then React Flow, then pathfind writing each line's status), and
 * the guard must read that freshly loaded canvas as clean, though the load has
 * rewritten device labels, node types, and line status fields. Then every kind
 * of edit Save stores that the diff of nodes and lines alone missed (a move, a
 * rename, a line's layer) must read as unsaved, an edit put back must read as
 * clean, and a Save must leave nothing unsaved.
 *
 * Issues #1653 and #1655 on the same real load path: a version Restore puts
 * the canvas a reload would show on screen and leaves the page clean, the
 * Reserve question reads an untyped stored switch's routes the same way before
 * and after the load, a Save sends no React Flow view state, and a stored row
 * that holds some opens without it.
 *
 * Issue #1659 on the same path: with an inventory batch that never answers,
 * the first load and a Restore each reach their end state once the hydration
 * bound passes, and a restore superseded in that time says so.
 */

// The plain `toast()` has its own spy, so a neutral toast turned into a
// success toast fails (issue #1659).
const { toastPlain, toastSuccess, toastError } = vi.hoisted(() => ({
  toastPlain: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastPlain(msg), {
    error: toastError,
    success: toastSuccess,
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { MemoryDataRouter } from "../dataRouter";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import { useAuthStore } from "@/stores/authStore";
import { HYDRATION_TIMEOUT_MS } from "@/api/inventory";
import type { CanvasData, CanvasNodeData, LayerEdgeData } from "@/types/topology.types";

// The real setTimeout, captured before any test fakes the timers (issue #1659).
const realSetTimeout = globalThis.setTimeout;

const TOPO_ID = "topo-unsaved-canvas";
const QUESTION = { name: "Leave without saving?" };

// The stored canvas as an older save left it: thin device nodes (one with no
// `type`, as a pre-seed-fix save has), the device names it had then, float
// positions, a network element attached to a device, a device-to-device line
// with stale status fields, and a switch with routing intent.
const STORED: CanvasData = {
  nodes: [
    {
      id: "n-a",
      type: "deviceNode",
      position: { x: 10.125, y: 20.5 },
      data: {
        device: { id: "d-a", name: "old-a", topology_type: "PHYSICAL" },
        label: "old-a",
        topologyType: "PHYSICAL",
      },
    } as Node<CanvasNodeData>,
    {
      id: "n-b",
      position: { x: 300.333, y: 40 },
      data: {
        device: { id: "d-b", name: "old-b", topology_type: "PHYSICAL" },
        label: "old-b",
        topologyType: "PHYSICAL",
        l3: { routes: [{ destination: "10.0.0.0/24", interface: "eth1", next_hop: null, virtual_router: null }] },
      },
    } as Node<CanvasNodeData>,
    {
      id: "n-v",
      type: "networkElementNode",
      position: { x: 150, y: 260.75 },
      data: { element: { id: "el-v", element_type: "vlan_segment", label: "VLAN 10", attrs: {} } },
    },
  ],
  edges: [
    {
      id: "e-ab",
      source: "n-a",
      target: "n-b",
      sourceHandle: "right",
      targetHandle: "left",
      type: "layerEdge",
      data: {
        layer: "L1",
        source_port_name: "eth1",
        target_port_name: "eth2",
        source_port_id: "p-a1",
        target_port_id: "p-b2",
        pathValid: true,
        pathHopCount: 1,
        portsCabled: true,
      },
    },
    {
      id: "e-av",
      source: "n-a",
      target: "n-v",
      sourceHandle: "bottom",
      targetHandle: "element",
      type: "layerEdge",
      data: { layer: "L2", source_port_name: "eth3", source_port_id: "p-a3" },
    },
  ],
  selectedEdgeLayer: "L1",
};

// Inventory today: both devices renamed since the save, with every field a
// full device read carries.
function inventoryDevice(id: string, name: string, deviceType: string) {
  return {
    id,
    name,
    template_name: deviceType,
    role: null,
    status: "AVAILABLE",
    topology_type: "PHYSICAL",
    template_icon: null,
    connection_type: deviceType === "Layer 3 Switch" ? "Layer 3 Switch" : null,
    serial_number: `SN-${id}`,
    created_at: "2026-05-01T00:00:00Z",
  };
}

const TOPOLOGY = {
  id: TOPO_ID,
  name: "Real canvas topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  modified_by: null,
  revision: 3,
};

let stored: CanvasData = STORED;
let puts: CanvasData[] = [];
// What a version Restore answers (TOPO-VER-4): the version's canvas as cabling
// stored it.
let restoreAnswer: CanvasData = STORED;

const VERSION_1 = {
  id: "v-1",
  topology_id: TOPO_ID,
  version_number: 1,
  name: "Real canvas topology",
  description: "first save",
  created_by: "u",
  author_name: "u",
  created_at: "2026-05-02T00:00:00Z",
  restored_from_id: null,
};

function handlers() {
  return [
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
      HttpResponse.json({ ...TOPOLOGY, canvas_data: stored }),
    ),
    http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
      const body = (await request.json()) as { canvas_data: CanvasData };
      puts.push(body.canvas_data);
      stored = body.canvas_data;
      return HttpResponse.json({ ...TOPOLOGY, canvas_data: body.canvas_data });
    }),
    http.post("/api/inventory/devices/batch", () =>
      HttpResponse.json({
        items: [inventoryDevice("d-a", "leaf-a", "Switch"), inventoryDevice("d-b", "spine-b", "Layer 3 Switch")],
      }),
    ),
    // Pathfind answers differently from the stored status, so the load writes
    // new status fields onto the line.
    http.post("/api/cabling/pathfind/batch", () =>
      HttpResponse.json({ results: [{ reachable: false, hop_count: 0, paths: [] }] }),
    ),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: [VERSION_1], total: 1, skip: 0, limit: 500 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
      HttpResponse.json({ ...VERSION_1, canvas_data: restoreAnswer }),
    ),
    http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
      stored = restoreAnswer;
      return HttpResponse.json({ ...TOPOLOGY, canvas_data: restoreAnswer });
    }),
  ];
}

// Pathfind finds a path for every line, so no line is invalid and Reserve is
// enabled.
function pathsFound() {
  server.use(
    http.post("/api/cabling/pathfind/batch", () =>
      HttpResponse.json({ results: [{ reachable: true, hop_count: 1, paths: [] }] }),
    ),
  );
}

function renderEditor() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <Link to="/reservations">Reservations nav</Link>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
          <Route path="/reservations" element={<p>reservations page</p>} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

const storeNode = (id: string) => useTopologyStore.getState().nodes.find((n) => n.id === id)!;
const storeEdge = (id: string) => useTopologyStore.getState().edges.find((e) => e.id === id);

// Opens the editor and waits for the whole load path: hydration (the label
// from inventory), React Flow's render of the stored nodes, and pathfind's
// status written onto the line.
async function openLoaded(pathValid = false) {
  const view = renderEditor();
  await screen.findByText("Real canvas topology");
  await waitForCanvasReady();
  await waitFor(() => expect((storeNode("n-a").data as { label: string }).label).toBe("leaf-a"));
  await waitFor(() => expect((storeEdge("e-ab")?.data as LayerEdgeData).pathValid).toBe(pathValid));
  await waitFor(() =>
    expect(useTopologyStore.getState().nodes.every((n) => n.measured?.width === 120)).toBe(true),
  );
  return view;
}

function save() {
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
}

function moveNode(id: string, position: { x: number; y: number }) {
  act(() =>
    useTopologyStore
      .getState()
      .onNodesChange(new NodeChangeset<Node<CanvasNodeData>>([{ id, type: "position", position, dragging: false }])),
  );
}

async function renameElement(from: string, to: string) {
  fireEvent.doubleClick(await screen.findByRole("button", { name: `Edit label for ${from}` }));
  const input = await screen.findByRole("textbox", { name: "Label for VLAN segment" });
  fireEvent.change(input, { target: { value: to } });
  fireEvent.keyDown(input, { key: "Enter" });
  await screen.findByRole("button", { name: `Edit label for ${to}` });
}

// jsdom lays nothing out, has no DOMMatrixReadOnly, and the shared setup's
// ResizeObserver never calls back, so React Flow would leave every node
// unmeasured and hidden. Here every element measures 120 by 60, an observed
// element is reported at once as a browser does after layout, and the
// viewport's zoom is read from its transform: React Flow then measures each
// node, writes `measured` through the editor's own change handler, fits the
// view, and shows the nodes.
const realResizeObserver = globalThis.ResizeObserver;
const realDomMatrix = (globalThis as { DOMMatrixReadOnly?: unknown }).DOMMatrixReadOnly;
class ScaleOnlyMatrix {
  m22: number;
  constructor(transform?: string) {
    const scale = /scale\(([^)]+)\)/.exec(transform ?? "");
    this.m22 = scale ? Number(scale[1]) : 1;
  }
}
const sizeDescriptors = {
  offsetWidth: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "offsetWidth"),
  offsetHeight: Object.getOwnPropertyDescriptor(HTMLElement.prototype, "offsetHeight"),
};
class ReportingResizeObserver {
  constructor(private readonly callback: ResizeObserverCallback) {}
  observe(target: Element) {
    queueMicrotask(() =>
      this.callback([{ target } as unknown as ResizeObserverEntry], this as unknown as ResizeObserver),
    );
  }
  unobserve() {}
  disconnect() {}
}

beforeAll(() => {
  Object.defineProperty(HTMLElement.prototype, "offsetWidth", { configurable: true, get: () => 120 });
  Object.defineProperty(HTMLElement.prototype, "offsetHeight", { configurable: true, get: () => 60 });
  globalThis.ResizeObserver = ReportingResizeObserver as unknown as typeof ResizeObserver;
  (globalThis as { DOMMatrixReadOnly?: unknown }).DOMMatrixReadOnly = ScaleOnlyMatrix;
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

afterAll(() => {
  globalThis.ResizeObserver = realResizeObserver;
  (globalThis as { DOMMatrixReadOnly?: unknown }).DOMMatrixReadOnly = realDomMatrix;
  for (const [key, descriptor] of Object.entries(sizeDescriptors)) {
    if (descriptor) Object.defineProperty(HTMLElement.prototype, key, descriptor);
  }
});

beforeEach(() => {
  stored = STORED;
  restoreAnswer = STORED;
  puts = [];
  server.use(...handlers());
  act(() => useAuthStore.getState().setTokens("access-1", "refresh-1"));
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  act(() => useAuthStore.getState().clearAuth());
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage unsaved changes on the real canvas: clean on load (issue #1342)", () => {
  it("a stored canvas the load rewrote (labels, node type, line status) and React Flow rendered is clean", async () => {
    await openLoaded();
    // The load path changed what the store holds against what is stored ...
    const a = storeNode("n-a");
    const b = storeNode("n-b");
    expect(a.data).toMatchObject({ label: "leaf-a", device: { serial_number: "SN-d-a" } });
    expect(b.type).toBe("deviceNode");
    expect(storeEdge("e-ab")?.data).toMatchObject({ pathValid: false, pathHopCount: 0 });
    // ... kept every position and element label as stored ...
    expect(useTopologyStore.getState().nodes.map((n) => [n.id, n.position])).toEqual(
      STORED.nodes.map((n) => [n.id, n.position]),
    );
    // ... and React Flow drew the stored nodes and the element's label.
    const flow = screen.getByTestId("rf__wrapper");
    expect(flow.querySelector('[data-id="n-a"]')).not.toBeNull();
    expect(within(flow).getByRole("button", { name: "Edit label for VLAN 10" })).toBeInTheDocument();

    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }));
    expect(await screen.findByText("reservations page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument();
  });

  it("React Flow's own view changes (select, measure, a drag that ends where it began) are not edits", async () => {
    await openLoaded();
    act(() =>
      useTopologyStore.getState().onNodesChange(
        new NodeChangeset<Node<CanvasNodeData>>([
          { id: "n-a", type: "select", selected: true },
          { id: "n-b", type: "dimensions", dimensions: { width: 180, height: 90 }, setAttributes: true },
          { id: "n-v", type: "position", position: { x: 150, y: 260.75 }, dragging: true },
        ]),
      ),
    );
    act(() =>
      useTopologyStore
        .getState()
        .onNodesChange(new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-v", type: "position", dragging: false }])),
    );
    expect(storeNode("n-b").measured).toEqual({ width: 180, height: 90 });
    expect(storeNode("n-a").selected).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "L3: IP routing" }));
    expect(useTopologyStore.getState().selectedEdgeLayer).toBe("L3");
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("a Save sends no React Flow view field on any node or line, and the saved canvas reads clean when opened again (issue #1655)", async () => {
    const first = await openLoaded();
    act(() =>
      useTopologyStore.getState().onNodesChange(
        new NodeChangeset<Node<CanvasNodeData>>([
          { id: "n-a", type: "select", selected: true },
          { id: "n-b", type: "dimensions", dimensions: { width: 180, height: 90 }, setAttributes: true },
          { id: "n-v", type: "position", position: { x: 150, y: 260.75 }, dragging: true },
        ]),
      ),
    );
    act(() =>
      useTopologyStore
        .getState()
        .onNodesChange(new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-v", type: "position", dragging: false }])),
    );
    // The store holds React Flow's fields ...
    expect(storeNode("n-a").selected).toBe(true);
    expect(storeNode("n-b")).toMatchObject({ width: 180, measured: { width: 180, height: 90 } });
    expect(storeNode("n-v").dragging).toBe(false);
    save();
    await waitFor(() => expect(puts).toHaveLength(1));
    // ... and the PUT carries none of them, on any node or line.
    expect(puts[0].nodes).toHaveLength(3);
    for (const n of puts[0].nodes) {
      for (const key of ["selected", "dragging", "measured", "width", "height", "resizing"]) {
        expect(n).not.toHaveProperty(key);
      }
    }
    for (const e of puts[0].edges) {
      for (const key of ["selected", "animated", "style", "zIndex"]) expect(e).not.toHaveProperty(key);
    }
    // Everything Save keeps is still there.
    expect(puts[0].nodes.find((n) => n.id === "n-b")).toMatchObject({
      type: "deviceNode",
      position: { x: 300.333, y: 40 },
      data: { label: "spine-b", l3: STORED.nodes[1].data.l3 },
    });
    first.unmount();
    useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });

    await openLoaded();
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("a Save after only selecting, dragging a node back, and a re-measure sends the same canvas as the Save before it (issue #1655)", async () => {
    await openLoaded();
    save();
    await waitFor(() => expect(puts).toHaveLength(1));
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));

    act(() =>
      useTopologyStore.getState().onNodesChange(
        new NodeChangeset<Node<CanvasNodeData>>([
          { id: "n-b", type: "select", selected: true },
          { id: "n-a", type: "dimensions", dimensions: { width: 181.5, height: 77 }, setAttributes: true },
          { id: "n-v", type: "position", position: { x: 400, y: 10 }, dragging: true },
        ]),
      ),
    );
    moveNode("n-v", { x: 150, y: 260.75 });
    save();
    await waitFor(() => expect(puts).toHaveLength(2));
    // Byte-equal, so cabling's update_topology sees no canvas change and
    // appends no version (TOPO-TVER-1).
    expect(JSON.stringify(puts[1])).toBe(JSON.stringify(puts[0]));
  });

  it("a stored canvas that holds React Flow's view state opens with nothing selected (issue #1655)", async () => {
    stored = {
      ...STORED,
      nodes: STORED.nodes.map((n) => ({ ...n, selected: true, measured: { width: 999, height: 999 }, dragging: false })),
      edges: STORED.edges.map((e) => ({ ...e, selected: true })),
    };
    await openLoaded();
    expect(useTopologyStore.getState().nodes.some((n) => n.selected)).toBe(false);
    expect(useTopologyStore.getState().edges.some((e) => e.selected)).toBe(false);
    // React Flow measured each node again (120 by 60 here), not the stored size.
    expect(storeNode("n-b").measured).toEqual({ width: 120, height: 60 });
    expect(screen.getByText("Click a device, then Ctrl-click (Cmd-click on a Mac) a second device to connect them")).toBeInTheDocument();
    expect(screen.queryByRole("textbox", { name: "New destination" })).not.toBeInTheDocument();
    expect(beforeUnloadPrevented()).toBe(false);

    // The control: the switch selected on the live canvas opens its Routing panel.
    act(() =>
      useTopologyStore
        .getState()
        .onNodesChange(new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-b", type: "select", selected: true }])),
    );
    expect(await screen.findByRole("textbox", { name: "New destination" })).toBeInTheDocument();
  });

  it("Exit preview puts back the selection the live canvas had (the load's view-state drop does not reach it)", async () => {
    await openLoaded();
    act(() =>
      useTopologyStore
        .getState()
        .onNodesChange(new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-a", type: "select", selected: true }])),
    );
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const v1Row = (await screen.findByText("v1")).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));
    const exit = await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
    expect(useTopologyStore.getState().nodes.some((n) => n.selected)).toBe(false);

    fireEvent.click(exit);
    await waitFor(() => expect(storeNode("n-a").selected).toBe(true));
  });
});

describe("TopologyEditorPage unsaved changes on the real canvas: edits Save stores (issue #1342)", () => {
  it("a node moved with the arrow keys is unsaved; moved back it is clean; moved and saved it is clean", async () => {
    await openLoaded();
    // React Flow's own keyboard path: Enter selects the focused node, and an
    // arrow key moves a selected node by 5 through the editor's change handler.
    const nodeA = document.querySelector('[data-id="n-a"]') as HTMLElement;
    act(() => nodeA.focus());
    fireEvent.keyDown(nodeA, { key: "Enter" });
    fireEvent.keyDown(nodeA, { key: "ArrowRight" });
    expect(storeNode("n-a").position).toEqual({ x: 15.125, y: 20.5 });
    expect(beforeUnloadPrevented()).toBe(true);
    fireEvent.keyDown(nodeA, { key: "ArrowLeft" });
    expect(storeNode("n-a").position).toEqual({ x: 10.125, y: 20.5 });
    expect(beforeUnloadPrevented()).toBe(false);

    // A drag lands through the same change handler.
    moveNode("n-a", { x: 90, y: 60 });
    fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }));
    const dialog = await screen.findByRole("dialog", QUESTION);
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));

    save();
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].nodes.find((n) => n.id === "n-a")?.position).toEqual({ x: 90, y: 60 });
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
    fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }));
    expect(await screen.findByText("reservations page")).toBeInTheDocument();
    expect(screen.queryByRole("dialog", QUESTION)).not.toBeInTheDocument();
  });

  it("a network element renamed on the canvas is unsaved; renamed back it is clean; renamed and saved it is clean", async () => {
    await openLoaded();
    await renameElement("VLAN 10", "VLAN 20");
    expect(beforeUnloadPrevented()).toBe(true);
    await renameElement("VLAN 20", "VLAN 10");
    expect(beforeUnloadPrevented()).toBe(false);

    await renameElement("VLAN 10", "VLAN 30");
    save();
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].nodes.find((n) => n.id === "n-v")?.data).toMatchObject({ element: { label: "VLAN 30" } });
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
  });

  it("a line deleted and redrawn on the same ports with another layer is unsaved; redrawn with its old layer it is clean", async () => {
    await openLoaded();
    const old = storeEdge("e-ab")!;
    const redraw = (layer: "L1" | "L3") =>
      act(() => {
        const state = useTopologyStore.getState();
        state.removeEdge(state.edges.find((e) => e.source === "n-a" && e.target === "n-b")!.id);
        state.addEnrichedEdges([
          {
            connection: { source: "n-a", target: "n-b", sourceHandle: "right", targetHandle: "left" },
            data: { ...(old.data as LayerEdgeData), layer },
          },
        ]);
      });
    redraw("L3");
    expect(storeEdge("e-ab")).toBeUndefined();
    expect(beforeUnloadPrevented()).toBe(true);
    redraw("L1");
    expect(beforeUnloadPrevented()).toBe(false);
  });
});

// The store's nodes without React Flow's view fields, which it writes on its
// own after any load.
function storeNodesWithoutViewState() {
  return useTopologyStore
    .getState()
    .nodes.map(({ selected: _s, dragging: _d, measured: _m, width: _w, height: _h, resizing: _r, ...rest }) => rest);
}

const RESERVE_QUESTION = { name: "Save before you reserve?" };

function reserve() {
  fireEvent.click(screen.getByRole("button", { name: /Reserve Topology/ }));
}

describe("TopologyEditorPage on the real canvas: a stored canvas and its loaded form are the same canvas (issue #1653)", () => {
  it("Reserve on an untouched canvas with an untyped switch that carries routes does not ask; after a route edit it does", async () => {
    pathsFound();
    await openLoaded(true);
    expect(STORED.nodes[1].type).toBeUndefined();
    expect(storeNode("n-b").type).toBe("deviceNode");

    reserve();
    expect(await screen.findByLabelText("Purpose (optional)")).toBeInTheDocument();
    expect(screen.queryByRole("heading", RESERVE_QUESTION)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByLabelText("Purpose (optional)")).not.toBeInTheDocument());

    act(() =>
      useTopologyStore
        .getState()
        .setNodeL3Routes("n-b", [{ destination: "10.0.0.0/24", interface: "eth9", next_hop: null, virtual_router: null }]),
    );
    reserve();
    expect(await screen.findByRole("heading", RESERVE_QUESTION)).toBeInTheDocument();
    expect(screen.queryByLabelText("Purpose (optional)")).toBeNull();
  });

  it("a Restore puts on screen the canvas a reload shows, and leaves the page clean, with no question on Reserve", async () => {
    pathsFound();
    // The version: the switch saved with no type and the names the devices had.
    restoreAnswer = {
      ...STORED,
      nodes: STORED.nodes.map((n) => (n.id === "n-a" ? { ...n, position: { x: 50, y: 70 } } : n)),
    };
    const first = await openLoaded(true);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const v1Row = (await screen.findByText("v1")).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    const restoreDialog = (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
    fireEvent.click(within(restoreDialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    await waitFor(() => expect(storeNode("n-a").position).toEqual({ x: 50, y: 70 }));

    // Hydrated: the untyped switch is a device node with inventory's name.
    expect(storeNode("n-b").type).toBe("deviceNode");
    expect(storeNode("n-b").data).toMatchObject({ label: "spine-b", device: { name: "spine-b", serial_number: "SN-d-b" } });
    expect(storeNode("n-a").data).toMatchObject({ label: "leaf-a" });
    const afterRestore = storeNodesWithoutViewState();

    // Clean: no unsaved edit, and Reserve does not ask.
    expect(beforeUnloadPrevented()).toBe(false);
    reserve();
    expect(await screen.findByLabelText("Purpose (optional)")).toBeInTheDocument();
    expect(screen.queryByRole("heading", RESERVE_QUESTION)).toBeNull();

    // The same canvas opened fresh (a reload) loads to the same nodes.
    first.unmount();
    useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
    renderEditor();
    await screen.findByText("Real canvas topology");
    await waitForCanvasReady();
    await waitFor(() => expect(storeNode("n-a").position).toEqual({ x: 50, y: 70 }));
    await waitFor(() => expect((storeNode("n-a").data as { label: string }).label).toBe("leaf-a"));
    expect(storeNodesWithoutViewState()).toEqual(afterRestore);
  });
});

// A Restore answers, then its canvas waits on the inventory batch before it is
// on screen. Through that window the dialog must keep reading as working, and
// nothing may send a second restore: the mutation's own pending flag is false
// by then, so it alone left the button enabled.
describe("TopologyEditorPage version Restore on the real canvas: one restore per confirm (issue #1653)", () => {
  const RESTORED_AT = { x: 50, y: 70 };
  let restores = 0;
  let batchRequests = 0;
  let releaseBatch: () => void = () => {};

  // The restore answer moves n-a, so its landing is visible in the store; the
  // inventory batch the restore's load makes is held until releaseBatch.
  function holdRestoreLoad() {
    restoreAnswer = {
      ...STORED,
      nodes: STORED.nodes.map((n) => (n.id === "n-a" ? { ...n, position: RESTORED_AT } : n)),
    };
    restores = 0;
    batchRequests = 0;
    const held = new Promise<void>((resolve) => {
      releaseBatch = resolve;
    });
    server.use(
      http.post("/api/inventory/devices/batch", async () => {
        batchRequests += 1;
        await held;
        return HttpResponse.json({
          items: [inventoryDevice("d-a", "leaf-a", "Switch"), inventoryDevice("d-b", "spine-b", "Layer 3 Switch")],
        });
      }),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
        restores += 1;
        stored = restoreAnswer;
        return HttpResponse.json({ ...TOPOLOGY, canvas_data: restoreAnswer });
      }),
    );
  }

  async function openRestoreDialog(): Promise<HTMLElement> {
    const v1Row = (await screen.findByText("v1")).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    return (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
  }

  // Confirms the restore and waits until its answer is in and its load has
  // asked inventory: the window this describe is about. With `doubleClick`
  // the confirm is two clicks dispatched before React re-renders the dialog,
  // so the second one still finds the button enabled.
  async function confirmIntoTheWindow({ doubleClick = false } = {}): Promise<HTMLElement> {
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const dialog = await openRestoreDialog();
    const confirm = within(dialog).getByRole("button", { name: "Restore" });
    act(() => {
      confirm.click();
      if (doubleClick) confirm.click();
    });
    await waitFor(() => expect(batchRequests).toBe(1));
    expect(restores).toBe(1);
    return dialog;
  }

  const restoredToasts = () => toastSuccess.mock.calls.filter(([msg]) => msg === "Restored v1").length;

  it("until the restored canvas is on screen the dialog reads Restoring... and is disabled, and no second click sends a second restore", async () => {
    pathsFound();
    await openLoaded(true);
    holdRestoreLoad();
    // A double click on the confirm: the second click lands before React
    // re-renders the dialog.
    const dialog = await confirmIntoTheWindow({ doubleClick: true });

    const button = within(dialog).getByRole("button", { name: "Restoring..." });
    expect(button).toBeDisabled();
    expect(restoredToasts()).toBe(0);
    expect(storeNode("n-a").position).toEqual({ x: 10.125, y: 20.5 });

    // A click in the window (Enter or Space on the focused button reaches the
    // page as a click too).
    fireEvent.click(button);

    await act(async () => {
      releaseBatch();
    });
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    await waitFor(() => expect(restoredToasts()).toBe(1));
    expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
    expect(restores).toBe(1);
  });

  it("Cancel or Escape in the window closes the dialog, a dialog opened again still reads Restoring..., and once the canvas lands Restore is offered again", async () => {
    pathsFound();
    await openLoaded(true);
    holdRestoreLoad();
    let dialog = await confirmIntoTheWindow();

    // Cancel closes the dialog; the restore already sent carries on.
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument());

    // Opened again in the window: still working, so it cannot send a restore.
    dialog = await openRestoreDialog();
    expect(within(dialog).getByRole("button", { name: "Restoring..." })).toBeDisabled();
    // Escape (the dialog's cancel event) closes it the same way.
    fireEvent(dialog, new Event("cancel", { cancelable: true }));
    await waitFor(() => expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument());

    await act(async () => {
      releaseBatch();
    });
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    await waitFor(() => expect(restoredToasts()).toBe(1));
    expect(restores).toBe(1);

    // Nothing is left stuck: the next dialog offers Restore, and it restores.
    dialog = await openRestoreDialog();
    const again = within(dialog).getByRole("button", { name: "Restore" });
    expect(again).toBeEnabled();
    fireEvent.click(again);
    await waitFor(() => expect(restoredToasts()).toBe(2));
    expect(restores).toBe(2);
  });

  // A booking made in the window already gets the restored topology, so Reserve compares
  // the canvas on screen with that one, not with the canvas from before the Restore
  // (issue #2343, TOPO-UI-9).
  async function reserveInTheWindow(): Promise<HTMLElement> {
    pathsFound();
    await openLoaded(true);
    holdRestoreLoad();
    restoreAnswer = { ...restoreAnswer, edges: STORED.edges.slice(1) };
    const dialog = await confirmIntoTheWindow();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    reserve();
    expect(screen.queryByLabelText("Purpose (optional)")).toBeNull();
    return screen.findByRole("dialog", RESERVE_QUESTION);
  }

  it("Reserve in the window asks, and with the restored canvas on screen opens the form and saves nothing", async () => {
    const question = await reserveInTheWindow();
    await act(async () => {
      releaseBatch();
    });
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    fireEvent.click(within(question).getByRole("button", { name: "Save and reserve" }));
    expect(await screen.findByLabelText("Purpose (optional)")).toBeInTheDocument();
    expect(puts).toEqual([]);
  });

  it("Save and reserve in the window opens no form once the restored canvas landed before the save was answered", async () => {
    const question = await reserveInTheWindow();
    let answerSave: () => void = () => {};
    const answered = new Promise<void>((resolve) => {
      answerSave = resolve;
    });
    let saves = 0;
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async () => {
        saves += 1;
        await answered;
        return HttpResponse.json({ ...TOPOLOGY, revision: 9, canvas_data: STORED });
      }),
    );
    fireEvent.click(within(question).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(saves).toBe(1));
    await act(async () => {
      releaseBatch();
    });
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    await act(async () => answerSave());
    await waitFor(() => expect(screen.queryByRole("dialog", RESERVE_QUESTION)).toBeNull());
    expect(screen.queryByLabelText("Purpose (optional)")).toBeNull();
  });

  it("an editor unmounted in the window writes nothing when the load lands and logs no React error", async () => {
    const consoleError = vi.spyOn(console, "error");
    try {
      pathsFound();
      const view = await openLoaded(true);
      holdRestoreLoad();
      await confirmIntoTheWindow();

      view.unmount();
      expect(useTopologyStore.getState().nodes).toEqual([]);
      await act(async () => {
        releaseBatch();
      });
      // The load and the handler's tail have run: the success toast is the
      // last thing the handler does.
      await waitFor(() => expect(restoredToasts()).toBe(1));
      expect(useTopologyStore.getState().nodes).toEqual([]);
      expect(restores).toBe(1);
      expect(consoleError).not.toHaveBeenCalled();
    } finally {
      consoleError.mockRestore();
    }
  });
});

// Issue #1659: nothing between the browser and inventory sets a timeout, so the
// hydration batch carries its own bound. With the
// batch never answering, every load reaches its end state once
// HYDRATION_TIMEOUT_MS passes, with the stored data (TOPO-UI-1), and not a
// millisecond before.
describe("TopologyEditorPage on the real canvas: an inventory batch that never answers (issue #1659)", () => {
  const RESTORED_AT = { x: 50, y: 70 };
  const STORED_AT = { x: 10.125, y: 20.5 };
  const SUPERSEDED =
    "Restored v1, but View or Exit preview was clicked before its canvas loaded; the canvas on screen is not the restored one";
  let batchRequests = 0;
  let restores = 0;

  function batchNeverAnswers() {
    batchRequests = 0;
    server.use(
      http.post("/api/inventory/devices/batch", () => {
        batchRequests += 1;
        return new Promise<never>(() => {});
      }),
    );
  }

  // The restore answer moves n-a, so its landing is visible in the store.
  function restoreMovesNodeA() {
    restoreAnswer = {
      ...STORED,
      nodes: STORED.nodes.map((n) => (n.id === "n-a" ? { ...n, position: RESTORED_AT } : n)),
    };
    restores = 0;
    server.use(
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
        restores += 1;
        stored = restoreAnswer;
        return HttpResponse.json({ ...TOPOLOGY, canvas_data: restoreAnswer });
      }),
    );
  }

  // Only setTimeout and clearTimeout are faked, and the clock moves only when
  // the test moves it, so nothing but the bound can end a wait. Testing
  // Library's waits use a zero-delay timer, so none is used until the real
  // timers are back; this runs the work already due instead.
  async function flushUntil(done: () => boolean) {
    for (let i = 0; i < 500 && !done(); i++) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
        await new Promise((resolve) => realSetTimeout(resolve, 0));
      });
    }
    expect(done()).toBe(true);
  }

  async function advance(ms: number) {
    await act(() => vi.advanceTimersByTimeAsync(ms));
  }

  // Moves the clock to one millisecond before the bound, runs `before` there,
  // then past it, and lets the zero-delay work it starts run.
  async function passTheBound(before: () => void, from = 0) {
    await advance(HYDRATION_TIMEOUT_MS - 1 - from);
    before();
    await advance(1);
    await advance(50);
  }

  async function openDialog(): Promise<HTMLElement> {
    const v1Row = (await screen.findByText("v1")).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    return (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
  }

  const restoredToasts = () => toastSuccess.mock.calls.filter(([msg]) => msg === "Restored v1").length;

  it("the first load clears Loading canvas... at the bound with every node's stored data, and Save and History work", async () => {
    batchNeverAnswers();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderEditor();
      await flushUntil(() => batchRequests === 1);
      expect(screen.getByText("Loading canvas...")).toBeInTheDocument();
      await passTheBound(() => {
        expect(screen.getByText("Loading canvas...")).toBeInTheDocument();
        expect(screen.getByRole("button", { name: "History" })).toBeDisabled();
        expect(useTopologyStore.getState().nodes).toEqual([]);
      });
    } finally {
      vi.useRealTimers();
    }
    await waitForCanvasReady();
    expect(screen.queryByText("Loading canvas...")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
    // The stored data, not inventory's: the batch counted as failed.
    expect(storeNode("n-a").data).toMatchObject({ label: "old-a" });
    expect(storeNode("n-b").type).toBe("deviceNode");
    expect(storeNode("n-b").data).toMatchObject({ label: "old-b" });
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.every((n) => n.measured?.width === 120)).toBe(true),
    );
    expect(beforeUnloadPrevented()).toBe(false);

    // Save works from there and leaves nothing unsaved.
    moveNode("n-a", { x: 400, y: 400 });
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));
    save();
    await waitFor(() => expect(puts).toHaveLength(1));
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
  });

  it("an editor unmounted while its first load waits writes nothing when the bound passes and logs no React error", async () => {
    const consoleError = vi.spyOn(console, "error");
    batchNeverAnswers();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const view = renderEditor();
      await flushUntil(() => batchRequests === 1);
      view.unmount();
      await passTheBound(() => expect(useTopologyStore.getState().nodes).toEqual([]));
      expect(useTopologyStore.getState().nodes).toEqual([]);
      expect(consoleError).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
      consoleError.mockRestore();
    }
  });

  it("a Restore puts the restored canvas on screen at the bound, toasts once, closes its dialog, and the next dialog offers Restore", async () => {
    pathsFound();
    await openLoaded(true);
    restoreMovesNodeA();
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const dialog = await openDialog();
    batchNeverAnswers();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await flushUntil(() => batchRequests === 1);
      expect(restores).toBe(1);
      await passTheBound(() => {
        expect(within(dialog).getByRole("button", { name: "Restoring..." })).toBeDisabled();
        expect(storeNode("n-a").position).toEqual(STORED_AT);
        expect(restoredToasts()).toBe(0);
      });
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    await waitFor(() => expect(restoredToasts()).toBe(1));
    expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
    // The restored canvas with its stored data, and clean against it.
    expect(storeNode("n-a").data).toMatchObject({ label: "old-a" });
    expect(storeNode("n-b").type).toBe("deviceNode");
    expect(beforeUnloadPrevented()).toBe(false);

    const next = await openDialog();
    expect(within(next).getByRole("button", { name: "Restore" })).toBeEnabled();
    expect(restores).toBe(1);
    expect(restoredToasts()).toBe(1);
  });

  it("a Restore cancelled, with its dialog opened again, lands at the bound and leaves that dialog open offering Restore", async () => {
    pathsFound();
    await openLoaded(true);
    restoreMovesNodeA();
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    let dialog = await openDialog();
    batchNeverAnswers();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await flushUntil(() => batchRequests === 1);
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await flushUntil(() => screen.queryByText("Restore version v1") === null);
      const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
      fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
      await flushUntil(() => screen.queryByText("Restore version v1") !== null);
      dialog = screen.getByText("Restore version v1").closest("dialog") as HTMLElement;
      await passTheBound(() => {
        expect(within(dialog).getByRole("button", { name: "Restoring..." })).toBeDisabled();
        expect(storeNode("n-a").position).toEqual(STORED_AT);
      });
    } finally {
      vi.useRealTimers();
    }
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    await waitFor(() => expect(restoredToasts()).toBe(1));
    expect(screen.getByText("Restore version v1")).toBeInTheDocument();
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Restore" })).toBeEnabled());
    expect(restores).toBe(1);
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("a Restore cancelled and then superseded by a preview drops its landing at the bound and says so; the preview lands at its own bound", async () => {
    pathsFound();
    await openLoaded(true);
    restoreMovesNodeA();
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const dialog = await openDialog();
    batchNeverAnswers();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await flushUntil(() => batchRequests === 1);
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      await advance(1000);
      // A preview of v1 started while the restore's canvas still waits.
      const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
      fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));
      await flushUntil(() => batchRequests === 2);

      // The restore's bound: its landing is dropped, and the toast says what
      // is on screen.
      await passTheBound(() => {
        expect(toastPlain).not.toHaveBeenCalled();
        expect(toastSuccess).not.toHaveBeenCalled();
      }, 1000);
      await flushUntil(() => toastPlain.mock.calls.length > 0);
      expect(toastPlain).toHaveBeenCalledWith(SUPERSEDED);
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(restoredToasts()).toBe(0);
      expect(storeNode("n-a").position).toEqual(STORED_AT);
      expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();

      // The preview's own bound, 1000 ms later.
      await advance(1000);
    } finally {
      vi.useRealTimers();
    }
    expect(await screen.findByRole("button", { name: /Exit preview \(v1\)/ })).toBeInTheDocument();
    await waitFor(() => expect(storeNode("n-a").position).toEqual(RESTORED_AT));
    expect(storeNode("n-a").data).toMatchObject({ label: "old-a", isPreview: true });
    expect(toastPlain).toHaveBeenCalledTimes(1);
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(restores).toBe(1);

    // Exit puts back the canvas from before the restore, which now differs
    // from the stored (restored) one: that is unsaved, as the toast warned.
    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await waitFor(() => expect(storeNode("n-a").position).toEqual(STORED_AT));
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));
  });
});
