import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

// Issue #1323: building a topology from the keyboard alone. The equipment
// browser's "Add to canvas" (placed through the page's handleAddToCanvas) and
// the toolbar's "Connect selected" (opening the same surface a handle drag
// opens), plus the React Flow props that make nodes reachable and nameable.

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
const controlsProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
// The view calls an add makes (lib/canvasReveal.ts), and the viewport it reads.
const flow = vi.hoisted(() => ({
  fitView: vi.fn(),
  setCenter: vi.fn(),
  viewport: { x: 0, y: 0, zoom: 1 },
}));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    useReactFlow: () => ({
      ...actual.useReactFlow(),
      fitView: flow.fitView,
      setCenter: flow.setCenter,
      getViewport: () => flow.viewport,
    }),
    ReactFlow: (props: Record<string, unknown> & { children?: React.ReactNode }) => {
      rfProps.current = props;
      return <div data-testid="react-flow">{props.children as React.ReactNode}</div>;
    },
    Background: () => <div data-testid="rf-background" />,
    Controls: (props: Record<string, unknown>) => {
      controlsProps.current = props;
      return <div data-testid="rf-controls" />;
    },
    MiniMap: () => <div data-testid="rf-minimap" />,
  };
});

// A test that sets `hydrateGate.current` holds the canvas hydration (and so
// the canvas-ready flip) until it resolves that promise.
const hydrateGate = vi.hoisted(() => ({ current: null as Promise<void> | null }));
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (d: unknown) => (hydrateGate.current ? hydrateGate.current.then(() => d) : Promise.resolve(d)),
  };
});

const browserProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: (props: Record<string, unknown>) => {
    browserProps.current = props;
    return <div data-testid="equipment-browser" />;
  },
}));

const wiringProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/WiringDialog", () => ({
  WiringDialog: (props: Record<string, unknown>) => {
    wiringProps.current = props;
    return <div data-testid="wiring-dialog" />;
  },
}));

const quickProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/QuickConnectPopover", () => ({
  QuickConnectPopover: (props: Record<string, unknown>) => {
    quickProps.current = props;
    return <div data-testid="quick-connect" />;
  },
}));

const attachProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/ElementAttachDialog", () => ({
  ElementAttachDialog: (props: Record<string, unknown>) => {
    attachProps.current = props;
    return <div data-testid="element-attach-dialog" />;
  },
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import { NOMINAL_NODE_SIZE, PLACEMENT_GAP } from "@/lib/canvasPlacement";
import { nodeKeyboardHelp } from "@/lib/canvasConnect";
import type { CanvasAddRequest } from "@/lib/canvasAdd";
import type { CanvasNodeData } from "@/types/topology.types";
import type { Device } from "@/types/device.types";

const TOPO_ID = "topo-keyboard-1";

const TOPOLOGY = {
  id: TOPO_ID,
  name: "Keyboard topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  revision: 1,
  canvas_data: null,
};

// The canvas area's box: its centre is (500, 350). The mocked ReactFlow
// registers no DOM node, so screenToFlowPosition returns screen points as is.
const CANVAS_RECT = { left: 100, top: 50, width: 800, height: 600 };
const CENTRED = {
  x: 500 - NOMINAL_NODE_SIZE.width / 2,
  y: 350 - NOMINAL_NODE_SIZE.height / 2,
};

function deviceNode(id: string, topology: "PHYSICAL" | "CLOUD" = "PHYSICAL", selected = false): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    selected,
    data: {
      device: { id: `d-${id}`, name: `dev-${id}`, topology_type: topology, status: "AVAILABLE" },
      label: `dev-${id}`,
      topologyType: topology,
    } as CanvasNodeData,
  };
}

function elementNode(id: string, selected = false): Node<CanvasNodeData> {
  return {
    id,
    type: "networkElementNode",
    position: { x: 300, y: 0 },
    selected,
    data: { element: { id: `elem-${id}`, element_type: "vlan_segment", label: "VLAN A", attrs: {} } } as CanvasNodeData,
  };
}

function device(id: string, name: string): Device {
  return { id, name, topology_type: "PHYSICAL", status: "AVAILABLE" } as Device;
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

async function renderReady(nodes: Node<CanvasNodeData>[] = []) {
  renderPage();
  await screen.findByText("Keyboard topology");
  await waitForCanvasReady();
  if (nodes.length > 0) {
    act(() => {
      useTopologyStore.setState({ nodes, edges: [], selectedEdgeLayer: "L2" });
    });
  }
}

function add(request: CanvasAddRequest): boolean {
  let took = false;
  act(() => {
    took = (browserProps.current!.onAddToCanvas as (r: CanvasAddRequest) => boolean)(request);
  });
  return took;
}

function storeNodes() {
  return useTopologyStore.getState().nodes;
}

function connectButton() {
  return screen.getByRole("button", { name: "Connect selected" });
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

beforeEach(() => {
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
  server.use(
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(TOPOLOGY)),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
  );
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockReturnValue({
    ...CANVAS_RECT,
    x: CANVAS_RECT.left,
    y: CANVAS_RECT.top,
    right: CANVAS_RECT.left + CANVAS_RECT.width,
    bottom: CANVAS_RECT.top + CANVAS_RECT.height,
    toJSON: () => ({}),
  } as DOMRect);
});

afterEach(() => {
  vi.restoreAllMocks();
  vi.clearAllMocks();
  rfProps.current = null;
  controlsProps.current = null;
  browserProps.current = null;
  wiringProps.current = null;
  quickProps.current = null;
  attachProps.current = null;
  hydrateGate.current = null;
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage Add to canvas shows the new node (the newcomer walk)", () => {
  beforeEach(() => {
    flow.viewport = { x: 0, y: 0, zoom: 1 };
  });

  function userMoved() {
    act(() => {
      (rfProps.current!.onMoveEnd as (e: Event | null, v: unknown) => void)(
        new MouseEvent("mouseup"),
        flow.viewport,
      );
    });
  }

  it("fits the whole drawing after each add while the user has not zoomed or panned", async () => {
    await renderReady();
    add({ kind: "device", device: device("d-1", "fw-1") });
    add({ kind: "device", device: device("d-2", "fw-2") });
    expect(flow.fitView).toHaveBeenCalledTimes(2);
    expect(flow.fitView).toHaveBeenLastCalledWith({ padding: "4.545454545454546%" });
    expect(flow.setCenter).not.toHaveBeenCalled();
  });

  it("a move React Flow makes itself (no event) is not a choice: the next add still fits", async () => {
    await renderReady();
    act(() => {
      (rfProps.current!.onMoveEnd as (e: Event | null, v: unknown) => void)(null, flow.viewport);
    });
    add({ kind: "device", device: device("d-1", "fw-1") });
    expect(flow.fitView).toHaveBeenCalledTimes(1);
  });

  it("after the user zooms or pans, keeps that view when the node lands inside it", async () => {
    await renderReady();
    userMoved();
    // The node lands centred on (500, 350): inside x 0 to 800, y 0 to 600.
    add({ kind: "device", device: device("d-1", "fw-1") });
    expect(flow.fitView).not.toHaveBeenCalled();
    expect(flow.setCenter).not.toHaveBeenCalled();
  });

  it("after the user zooms or pans, centres on a node that lands outside the view, at the user's zoom", async () => {
    await renderReady();
    flow.viewport = { x: -4000, y: 0, zoom: 1.5 };
    userMoved();
    add({ kind: "device", device: device("d-1", "fw-1") });
    expect(flow.fitView).not.toHaveBeenCalled();
    expect(flow.setCenter).toHaveBeenCalledWith(500, 350, { zoom: 1.5 });
  });

  it("the Controls' zoom buttons are a choice and their Fit View gives the choice back", async () => {
    await renderReady();
    flow.viewport = { x: -4000, y: 0, zoom: 1.5 };
    act(() => (controlsProps.current!.onZoomIn as () => void)());
    add({ kind: "device", device: device("d-1", "fw-1") });
    expect(flow.setCenter).toHaveBeenCalledTimes(1);
    act(() => (controlsProps.current!.onFitView as () => void)());
    add({ kind: "device", device: device("d-2", "fw-2") });
    expect(flow.fitView).toHaveBeenCalledTimes(1);
    act(() => (controlsProps.current!.onZoomOut as () => void)());
    add({ kind: "device", device: device("d-3", "fw-3") });
    expect(flow.fitView).toHaveBeenCalledTimes(1);
    expect(flow.setCenter).toHaveBeenCalledTimes(2);
  });

  it("an add the canvas refuses moves nothing", async () => {
    await renderReady();
    add({ kind: "device", device: device("d-1", "fw-1") });
    flow.fitView.mockClear();
    expect(add({ kind: "device", device: device("d-1", "fw-1") })).toBe(false);
    expect(flow.fitView).not.toHaveBeenCalled();
    expect(flow.setCenter).not.toHaveBeenCalled();
  });
});

describe("TopologyEditorPage Add to canvas (issue #1323)", () => {
  it("offers the add handler on an editable canvas, enabled once the canvas is ready", async () => {
    await renderReady();
    expect(typeof browserProps.current?.onAddToCanvas).toBe("function");
    expect(browserProps.current?.addDisabled).toBe(false);
  });

  it("Add to canvas places a device centred on the canvas centre", async () => {
    await renderReady();
    expect(add({ kind: "device", device: device("d-1", "fw-1") })).toBe(true);
    const [node] = storeNodes();
    expect(node.type).toBe("deviceNode");
    expect((node.data as { label: string }).label).toBe("fw-1");
    expect(node.position).toEqual(CENTRED);
  });

  it("repeated adds at one centre never stack: each lands on its own free slot", async () => {
    await renderReady();
    add({ kind: "device", device: device("d-1", "fw-1") });
    add({ kind: "device", device: device("d-2", "fw-2") });
    add({ kind: "networkElement", element_type: "subnet", label: "Subnet" });
    const positions = storeNodes().map((n) => n.position);
    expect(positions[0]).toEqual(CENTRED);
    expect(positions[1]).toEqual({ x: CENTRED.x, y: CENTRED.y - NOMINAL_NODE_SIZE.height - PLACEMENT_GAP });
    expect(new Set(positions.map((p) => `${p.x},${p.y}`)).size).toBe(3);
  });

  it("a device already on the canvas is not added twice, and the add says so by returning false", async () => {
    await renderReady();
    expect(add({ kind: "device", device: device("d-1", "fw-1") })).toBe(true);
    expect(add({ kind: "device", device: device("d-1", "fw-1") })).toBe(false);
    expect(storeNodes()).toHaveLength(1);
  });

  it("adds a network element with a fresh element id each time", async () => {
    await renderReady();
    add({ kind: "networkElement", element_type: "vlan_segment", label: "VLAN segment" });
    add({ kind: "networkElement", element_type: "vlan_segment", label: "VLAN segment" });
    const ids = storeNodes().map((n) => (n.data as { element: { id: string } }).element.id);
    expect(storeNodes().map((n) => n.type)).toEqual(["networkElementNode", "networkElementNode"]);
    expect(new Set(ids).size).toBe(2);
  });

  it("a second add of a dynamic template is refused with a toast, unlike the silent re-drop", async () => {
    await renderReady();
    const template = { id: "dyn-1", name: "Ubuntu VM", icon: null };
    expect(add({ kind: "dynamicTemplate", template })).toBe(true);
    expect(add({ kind: "dynamicTemplate", template })).toBe(false);
    expect(storeNodes().filter((n) => n.type === "dynamicPlaceholderNode")).toHaveLength(1);
    expect(toastError).toHaveBeenCalledWith(
      "This template already has a placeholder: change its instance count instead",
      { id: "dynamic-duplicate" },
    );
  });
});

describe("TopologyEditorPage Connect selected (issue #1323)", () => {
  it("with nothing selected the button is aria-disabled, described by its note, and opens nothing", async () => {
    await renderReady([deviceNode("a"), deviceNode("b")]);
    const button = connectButton();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription("Click a device, then Ctrl-click (Cmd-click on a Mac) a second device to connect them");
    await userEvent.click(button);
    expect(wiringProps.current).toBeNull();
  });

  it("the note follows the selection: one, then three", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b"), deviceNode("c")]);
    expect(connectButton()).toHaveAccessibleDescription("Ctrl-click (Cmd-click on a Mac) a second device to connect them");
    act(() => {
      useTopologyStore.setState({
        nodes: [deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true), deviceNode("c", "PHYSICAL", true)],
      });
    });
    expect(connectButton()).toHaveAccessibleDescription("3 selected: select only two to connect");
    expect(connectButton()).toHaveAttribute("aria-disabled", "true");
  });

  it("with two devices selected, Enter on the button opens the wiring dialog for that pair", async () => {
    // b sits where a second add at the same centre lands: directly above a.
    const b = { ...deviceNode("b", "PHYSICAL", true), position: { x: 0, y: -134 } };
    await renderReady([deviceNode("a", "PHYSICAL", true), b]);
    const button = connectButton();
    expect(button).not.toHaveAttribute("aria-disabled");
    expect(button).toHaveAccessibleDescription("Connects dev-a to dev-b");
    button.focus();
    await userEvent.keyboard("{Enter}");

    expect(await screen.findByTestId("wiring-dialog")).toBeInTheDocument();
    expect(wiringProps.current).toMatchObject({
      sourceDeviceId: "d-a",
      sourceDeviceName: "dev-a",
      targetDeviceId: "d-b",
      targetDeviceName: "dev-b",
    });

    // Confirming adds the line between the two selected nodes.
    act(() => {
      (wiringProps.current!.onConfirm as (lines: unknown[]) => void)([
        {
          layer: "L2",
          sourcePortId: "p1",
          sourcePortName: "eth1",
          targetPortId: "p2",
          targetPortName: "eth2",
          portsCabled: true,
        },
      ]);
    });
    const [edge] = useTopologyStore.getState().edges;
    // The line joins the facing sides: a's top to b's bottom.
    expect(edge).toMatchObject({ source: "a", target: "b", sourceHandle: "top", targetHandle: "bottom" });
    expect(edge.data).toMatchObject({ source_port_name: "eth1", target_port_name: "eth2", layer: "L2" });
  });

  it("with Quick connect on, it opens the quick-connect popover instead", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true)]);
    fireEvent.click(screen.getByRole("button", { name: "Quick connect" }));
    fireEvent.click(connectButton());
    expect(await screen.findByTestId("quick-connect")).toBeInTheDocument();
    expect(quickProps.current).toMatchObject({ sourceDeviceName: "dev-a", targetDeviceName: "dev-b" });
    expect(wiringProps.current).toBeNull();
  });

  it("with a device and a network element selected, it opens the attach dialog", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), elementNode("v", true)]);
    fireEvent.click(connectButton());
    expect(await screen.findByTestId("element-attach-dialog")).toBeInTheDocument();
    expect(attachProps.current).toMatchObject({ deviceId: "d-a", elementLabel: "VLAN A" });

    // The element (at x 300) lies right of the device: the device's right
    // handle to the element's one handle.
    act(() => {
      (attachProps.current!.onConfirm as (s: unknown[]) => void)([{ portId: "p1", portName: "eth1" }]);
    });
    const [edge] = useTopologyStore.getState().edges;
    expect(edge).toMatchObject({ source: "a", target: "v", sourceHandle: "right", targetHandle: "element" });
  });

  it("two selected devices the drag would refuse keep it disabled with the drag's reason, and opening nothing", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b", "CLOUD", true)]);
    const button = connectButton();
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(
      "Cannot connect PHYSICAL and CLOUD devices: topology types must match",
    );
    fireEvent.click(button);
    expect(wiringProps.current).toBeNull();
  });

  it("the drag path still refuses a mismatched pair with the same text as a toast", async () => {
    await renderReady([deviceNode("a", "PHYSICAL"), deviceNode("b", "CLOUD")]);
    const isValid = rfProps.current!.isValidConnection as (c: { source: string; target: string }) => boolean;
    expect(isValid({ source: "a", target: "b" })).toBe(false);
    expect(toastError).toHaveBeenCalledWith(
      "Cannot connect PHYSICAL and CLOUD devices: topology types must match",
      { id: "topology-mismatch" },
    );
  });
});

describe("TopologyEditorPage keyboard building waits for the canvas (issue #1323)", () => {
  it("before the canvas is ready the add buttons are disabled and Connect selected is aria-disabled and inert; both open up once it is", async () => {
    let release!: () => void;
    hydrateGate.current = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json({ ...TOPOLOGY, canvas_data: { nodes: [], edges: [], selectedEdgeLayer: "L2" } }),
      ),
    );
    renderPage();
    await screen.findByText("Keyboard topology");
    expect(screen.getByText("Loading canvas...")).toBeInTheDocument();
    expect(browserProps.current?.addDisabled).toBe(true);

    // Two connectable devices selected while the load is still in flight.
    const pair = [deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true)];
    act(() => {
      useTopologyStore.setState({ nodes: pair, edges: [], selectedEdgeLayer: "L2" });
    });
    expect(connectButton()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(connectButton());
    expect(wiringProps.current).toBeNull();
    expect(screen.queryByTestId("wiring-dialog")).not.toBeInTheDocument();

    await act(async () => {
      release();
    });
    await waitForCanvasReady();
    expect(browserProps.current?.addDisabled).toBe(false);
    // The load replaced the store; select the pair again on the ready canvas.
    act(() => {
      useTopologyStore.setState({ nodes: pair, edges: [], selectedEdgeLayer: "L2" });
    });
    expect(connectButton()).not.toHaveAttribute("aria-disabled");
    fireEvent.click(connectButton());
    expect(await screen.findByTestId("wiring-dialog")).toBeInTheDocument();
  });
});

describe("TopologyEditorPage plain version preview takes no adds (issue #1323)", () => {
  const VERSION_1 = {
    id: "v-1",
    topology_id: TOPO_ID,
    version_number: 1,
    name: "Keyboard topology",
    description: "first save",
    created_by: "u",
    author_name: "u",
    created_at: "2026-05-02T00:00:00Z",
    restored_from_id: null,
  };

  function drop(payload: string) {
    act(() => {
      (rfProps.current!.onDrop as (e: unknown) => void)({
        preventDefault: () => {},
        clientX: 321,
        clientY: 123,
        dataTransfer: { getData: (type: string) => (type === "application/herd-device" ? payload : "") },
      });
    });
  }

  it("a version preview withdraws Add to canvas and Connect selected and refuses a drop; Exit preview brings all three back", async () => {
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
        HttpResponse.json({ items: [VERSION_1], total: 1, skip: 0, limit: 200 }),
      ),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({
          ...VERSION_1,
          canvas_data: { nodes: [deviceNode("v1-node")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
    );
    await renderReady([deviceNode("live")]);
    expect(typeof browserProps.current!.onAddToCanvas).toBe("function");
    expect(connectButton()).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });

    expect(browserProps.current!.onAddToCanvas).toBeUndefined();
    expect(screen.queryByRole("button", { name: "Connect selected" })).not.toBeInTheDocument();
    drop(JSON.stringify(device("d-dropped", "dropped")));
    expect(storeNodes().map((n) => n.id)).toEqual(["v1-node"]);

    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await waitFor(() => expect(storeNodes().map((n) => n.id)).toEqual(["live"]));
    expect(typeof browserProps.current!.onAddToCanvas).toBe("function");
    expect(connectButton()).toBeInTheDocument();
    drop(JSON.stringify(device("d-dropped", "dropped")));
    expect(storeNodes().map((n) => (n.data as { label: string }).label)).toEqual(["dev-live", "dropped"]);
  });
});

describe("TopologyEditorPage Connect selected focus return (issue #1323)", () => {
  const LINE = {
    layer: "L2",
    sourcePortId: "p1",
    sourcePortName: "eth1",
    targetPortId: "p2",
    targetPortName: "eth2",
    portsCabled: true,
  };

  async function openFromButton() {
    const button = connectButton();
    button.focus();
    await userEvent.keyboard("{Enter}");
    return button;
  }

  it("confirming the wiring dialog it opened hands focus back to the button", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true)]);
    const button = await openFromButton();
    await screen.findByTestId("wiring-dialog");
    // The real dialog takes focus; the mock does not, so focus leaves here.
    act(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      (wiringProps.current!.onConfirm as (lines: unknown[]) => void)([LINE]);
    });
    expect(screen.queryByTestId("wiring-dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
  });

  it("cancelling the wiring dialog it opened hands focus back to the button", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true)]);
    const button = await openFromButton();
    await screen.findByTestId("wiring-dialog");
    act(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      (wiringProps.current!.onCancel as () => void)();
    });
    expect(screen.queryByTestId("wiring-dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
  });

  it("cancelling the quick-connect popover it opened hands focus back to the button", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true)]);
    fireEvent.click(screen.getByRole("button", { name: "Quick connect" }));
    const button = await openFromButton();
    await screen.findByTestId("quick-connect");
    act(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      (quickProps.current!.onCancel as () => void)();
    });
    expect(screen.queryByTestId("quick-connect")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
  });

  it("closing the attach dialog it opened hands focus back to the button", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), elementNode("v", true)]);
    const button = await openFromButton();
    await screen.findByTestId("element-attach-dialog");
    act(() => {
      (document.activeElement as HTMLElement | null)?.blur();
      (attachProps.current!.onCancel as () => void)();
    });
    expect(screen.queryByTestId("element-attach-dialog")).not.toBeInTheDocument();
    expect(document.activeElement).toBe(button);
  });

  it("a dialog opened by a handle drag leaves focus alone when it closes, even after a Connect selected round", async () => {
    await renderReady([deviceNode("a", "PHYSICAL", true), deviceNode("b", "PHYSICAL", true)]);
    // One full Connect selected round first, so the drag below is not the
    // first dialog this page has opened.
    const button = await openFromButton();
    await screen.findByTestId("wiring-dialog");
    act(() => {
      button.blur();
      (wiringProps.current!.onCancel as () => void)();
    });
    expect(document.activeElement).toBe(button);

    act(() => {
      button.blur();
      (rfProps.current!.onConnect as (c: Record<string, unknown>) => void)({
        source: "a",
        target: "b",
        sourceHandle: null,
        targetHandle: null,
      });
    });
    await screen.findByTestId("wiring-dialog");
    act(() => {
      (wiringProps.current!.onCancel as () => void)();
    });
    expect(screen.queryByTestId("wiring-dialog")).not.toBeInTheDocument();
    expect(document.activeElement).not.toBe(button);
    expect(document.activeElement).toBe(document.body);
  });
});

describe("TopologyEditorPage canvas keyboard support (issue #1323)", () => {
  it("names every rendered node and keeps unchanged nodes as the same objects", async () => {
    // "s" is an L3 switch with a route, so a save validates it; the validate
    // below reports a blocking problem on it, which renders it through the
    // badge-overlay branch of renderNodes.
    const l3Switch: Node<CanvasNodeData> = {
      ...deviceNode("s"),
      data: {
        ...(deviceNode("s").data as object),
        l3: { routes: [{ destination: "10.0.0.0/24", next_hop: null, interface: "eth0", virtual_router: null }] },
      } as CanvasNodeData,
    };
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [{ node_id: "s", device_id: "d-s", index: null, reason: "l3_switch_unattached", detail: null }],
        }),
      ),
    );
    await renderReady([deviceNode("a"), elementNode("v"), l3Switch]);
    const first = rfProps.current!.nodes as Array<Node & { ariaLabel?: string }>;
    expect(first.map((n) => n.ariaLabel)).toEqual(["Device dev-a", "Network element VLAN A", "Device dev-s"]);

    act(() => {
      const [a, v, sw] = useTopologyStore.getState().nodes;
      useTopologyStore.setState({ nodes: [a, { ...v, position: { x: 999, y: 0 } }, sw] });
    });
    const second = rfProps.current!.nodes as Array<Node & { ariaLabel?: string }>;
    expect(second[0]).toBe(first[0]);
    expect(second[1]).not.toBe(first[1]);
    // The label is render-only: the store never carries it.
    expect(storeNodes().some((n) => "ariaLabel" in n)).toBe(false);

    // A node with a blocking route problem keeps its name too.
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      const rendered = rfProps.current!.nodes as Array<Node & { ariaLabel?: string; data: { l3ValidationInvalid?: boolean } }>;
      expect(rendered.find((n) => n.id === "s")?.data.l3ValidationInvalid).toBe(true);
    });
    const third = rfProps.current!.nodes as Array<Node & { ariaLabel?: string }>;
    expect(third.map((n) => n.ariaLabel)).toEqual(["Device dev-a", "Network element VLAN A", "Device dev-s"]);
    expect(storeNodes().some((n) => "ariaLabel" in n)).toBe(false);
  });

  it("passes the multi-selection key and node help that names it to React Flow", async () => {
    await renderReady();
    // jsdom's user agent is not a Mac one.
    expect(rfProps.current!.multiSelectionKeyCode).toBe("Control");
    expect(rfProps.current!.ariaLabelConfig).toEqual({
      "node.a11yDescription.default": nodeKeyboardHelp("Control"),
      "node.a11yDescription.keyboardDisabled": nodeKeyboardHelp("Control"),
    });
  });
});
