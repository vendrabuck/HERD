import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, act } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route, useNavigate } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

// ADR 0014 phase 2 (issue #34): the plain-topology-save half of the Routing
// panel feature (E1 persistence, E5's validate-after-save gating, toast, and
// per-row reason rendering). The fork-save half (l3_intent_invalid/
// l3_intent_malformed/l3_config_unavailable) is covered in
// TopologyEditorForkMode.test.tsx alongside the rest of that file's fork-save
// error branches.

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
      return <div data-testid="react-flow">{props.children as React.ReactNode}</div>;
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

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import type { CanvasNodeData, DeviceNodeData, L3RouteIntent } from "@/types/topology.types";
import { UNNAMED_DEVICE_LABEL } from "@/lib/canvasValues";

const TOPO_ID = "topo-l3-1";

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

function l3Node(
  id: string,
  deviceId: string,
  routes: L3RouteIntent[],
  selected = false,
): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    selected,
    position: { x: 0, y: 0 },
    data: {
      device: {
        id: deviceId,
        name: deviceId,
        topology_type: "PHYSICAL",
        status: "AVAILABLE",
        connection_type: "Layer 3 Switch",
      },
      label: deviceId,
      topologyType: "PHYSICAL",
      l3: { routes },
    } as CanvasNodeData,
  };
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

// Round-2 review G2 (issue #34): a second topology, distinct id, to prove
// routeProblems does not survive an in-place id navigation (this page does
// NOT remount on a param-only route change). Its L3 switch node deliberately
// REUSES the node id "n1" that the stale problem names (issue #1142): the
// badge overlay keys on node id, so only a reused id can show a stale problem
// leaking across the navigation.
const OTHER_TOPO_ID = "topo-l3-2";
const OTHER_TOPOLOGY = {
  id: OTHER_TOPO_ID,
  name: "Other topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  revision: 1,
  canvas_data: {
    nodes: [l3Node("n1", "d-other", [route()])],
    edges: [],
    selectedEdgeLayer: "L2",
  },
};

function baseHandlers() {
  return [
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 200 }),
    ),
    // A device's config-version list, hit by the Routing panel's Import
    // button whenever it mounts for a selected L3 switch; not under test
    // here, so an empty page is enough to keep it quiet.
    http.get("/api/inventory/devices/:deviceId/config-versions", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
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
          <Route path="/topology" element={<div>topology list page</div>} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

// Round-2 review G2 (issue #34): a plain `<Link>`/history.push would still
// let React Router REMOUNT the page if the route pattern changed, which
// would not exercise the leak (TopologyEditorPage does NOT remount on a
// param-only change, per the review). A real useNavigate call to a sibling
// path matching the SAME "/topology/:id" route pattern is what genuinely
// reproduces an in-place id swap.
function NavButton({ to }: { to: string }) {
  const navigate = useNavigate();
  return (
    <button type="button" onClick={() => navigate(to)}>
      go to other topology
    </button>
  );
}

function renderPageWithNav() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <NavButton to={`/topology/${OTHER_TOPO_ID}`} />
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
          <Route path="/topology" element={<div>topology list page</div>} />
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

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

beforeEach(() => {
  server.use(...baseHandlers());
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  rfProps.current = null;
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage plain save: L3 routing intent (ADR 0014 phase 2, issue #34)", () => {
  it("persists data.l3 through the save PUT unchanged (E1 persistableCanvas round-trip)", async () => {
    let sentCanvas: { nodes?: Array<{ data?: { l3?: unknown } }> } | undefined;
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as { canvas_data?: typeof sentCanvas };
        sentCanvas = body.canvas_data;
        return HttpResponse.json(PARENT_TOPOLOGY);
      }),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route()])]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sentCanvas).toBeDefined());

    expect(sentCanvas?.nodes?.[0]?.data?.l3).toEqual({ routes: [route()] });
  });

  it("does not call validate after a save when the canvas carries no data.l3", async () => {
    let validateHit = false;
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () => {
        validateHit = true;
        return HttpResponse.json({ valid: true, invalid_edges: [], device_ids: [], invalid_routes: [] });
      }),
    );
    await renderPageWithCanvas([deviceNode("n1", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));

    expect(validateHit).toBe(false);
  });

  it("calls validate after a save when the canvas carries data.l3, and toasts the problem count with device[index] reason labels", async () => {
    let validateHit = false;
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () => {
        validateHit = true;
        return HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_bad_destination", detail: null },
          ],
        });
      }),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route()])]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(validateHit).toBe(true));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Routing intent has 1 problem: \u2068d-1\u2069[0] l3_bad_destination",
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
  });

  it("names the first three problems of four and counts all four in the toast (issue #1854)", async () => {
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [0, 1, 2, 3].map((index) => ({
            node_id: "n1",
            device_id: "d-1",
            index,
            reason: "l3_bad_destination",
            detail: null,
          })),
        }),
      ),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route(), route(), route(), route()])]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    // The count is every blocking problem; the list names only the first three.
    expect(toastError.mock.calls).toEqual([
      [
        "Routing intent has 4 problems: \u2068d-1\u2069[0] l3_bad_destination, \u2068d-1\u2069[1] l3_bad_destination, \u2068d-1\u2069[2] l3_bad_destination",
        { className: "[overflow-wrap:anywhere]" },
      ],
    ]);
  });

  it("the problem toast holds a device name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_bad_destination", detail: null },
          ],
        }),
      ),
    );
    const node = l3Node("n1", "d-1", [route()]);
    await renderPageWithCanvas([{ ...node, data: { ...node.data, label: "sw\u2069\u202E-1\u2029\u2067x" } }]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Routing intent has 1 problem: \u2068sw\u202E-1 \u2067x\u2069\u2069[0] l3_bad_destination",
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
  });

  it("marks the invalid node's l3ValidationInvalid render flag after a validate finds a problem (E4 badge overlay)", async () => {
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n1", device_id: "d-1", index: null, reason: "l3_switch_unattached", detail: null },
          ],
        }),
      ),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route()])]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());

    const renderedNodes = rfProps.current?.nodes as Array<{ id: string; data: DeviceNodeData }>;
    const renderedNode = renderedNodes.find((n) => n.id === "n1");
    expect(renderedNode?.data.l3ValidationInvalid).toBe(true);
  });

  it("keeps the badge while a later check fails, naming an inventory outage, and drops it with the last route", async () => {
    let answer = () =>
      HttpResponse.json({
        valid: false,
        invalid_edges: [],
        device_ids: [],
        invalid_routes: [{ node_id: "n1", device_id: "d-1", index: null, reason: "l3_switch_unattached", detail: null }],
      } as object);
    let checks = 0;
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () => {
        checks += 1;
        return answer();
      }),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route()])]);
    const isMarked = () =>
      (rfProps.current?.nodes as Array<{ data: DeviceNodeData }>).some((n) => n.data.l3ValidationInvalid);
    const save = () => fireEvent.click(screen.getByRole("button", { name: "Save" }));
    save();
    await waitFor(() => expect(isMarked()).toBe(true));

    toastError.mockClear();
    answer = () => HttpResponse.json({ detail: { error: "l3_config_unavailable", message: "x" } }, { status: 503 });
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeEnabled());
    save();
    await waitFor(() =>
      expect(toastError.mock.calls).toEqual([["Could not verify routing intent: inventory unavailable"]]),
    );
    expect(isMarked()).toBe(true);

    act(() => useTopologyStore.getState().setNodeL3Routes("n1", []));
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeEnabled());
    save();
    await waitFor(() => expect(isMarked()).toBe(false));
    expect(checks).toBe(2);
  });

  it("marks a node with a blocking route problem and hands React Flow a usable copy of its stored fields (issue #1784)", async () => {
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n-pos", device_id: "d-1", index: null, reason: "l3_switch_unattached", detail: null },
            { node_id: "n-style", device_id: "d-2", index: null, reason: "l3_switch_unattached", detail: null },
          ],
        }),
      ),
    );
    // Cabling does not judge a node's top-level fields: one stored with a null
    // position, one with a style that is text.
    const stored: Record<string, Record<string, unknown>> = {
      "n-pos": { position: null },
      "n-style": { position: { x: 300, y: 0 }, style: "color: red" },
    };
    await renderPageWithCanvas([
      { ...l3Node("n-pos", "d-1", [route()]), ...stored["n-pos"] } as Node<CanvasNodeData>,
      { ...l3Node("n-style", "d-2", [route()]), ...stored["n-style"] } as Node<CanvasNodeData>,
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());

    const rendered = (id: string) =>
      (rfProps.current!.nodes as Array<Record<string, unknown>>).find((n) => n.id === id)!;
    const inStore = (id: string) =>
      useTopologyStore.getState().nodes.find((n) => n.id === id) as unknown as Record<string, unknown>;
    for (const [id, deviceId] of [["n-pos", "d-1"], ["n-style", "d-2"]]) {
      expect((rendered(id).data as DeviceNodeData).l3ValidationInvalid, id).toBe(true);
      expect(rendered(id).ariaLabel, id).toBe(`Device ${deviceId}`);
      expect((inStore(id).data as DeviceNodeData).l3ValidationInvalid, id).toBeUndefined();
      for (const [key, value] of Object.entries(stored[id])) expect(inStore(id)[key], `${id} ${key}`).toEqual(value);
    }
    expect(rendered("n-pos").position).toEqual({ x: 0, y: 0 });
    expect(rendered("n-style").position).toEqual({ x: 300, y: 0 });
    expect(rendered("n-style")).not.toHaveProperty("style");
  });

  it("opens the Routing panel only for a single-selected Layer 3 Switch node, and shows the per-row reason line (E3/E5)", async () => {
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_unknown_interface", detail: null },
          ],
        }),
      ),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route()], true)]);
    // No panel for a non-L3 device even when selected.
    act(() => {
      useTopologyStore.setState({
        nodes: [deviceNode("n2", "d-2"), l3Node("n1", "d-1", [route()])],
        edges: [],
        selectedEdgeLayer: "L2",
      });
      useTopologyStore.setState((state) => ({
        nodes: state.nodes.map((n) => (n.id === "n2" ? { ...n, selected: true } : n)),
      }));
    });
    expect(screen.queryByText("Routing")).toBeNull();

    // Selecting the L3 switch node opens it.
    act(() => {
      useTopologyStore.setState((state) => ({
        nodes: state.nodes.map((n) => ({ ...n, selected: n.id === "n1" })),
      }));
    });
    expect(await screen.findByText("Routing")).toBeTruthy();
    expect(screen.getByText("d-1")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(await screen.findByText("l3_unknown_interface")).toBeTruthy();
  });

  it("the Routing panel names a device stored with no name as the canvas draws it (issue #1784)", async () => {
    const nameless = l3Node("n1", "d-1", [route()], true);
    const data = nameless.data as DeviceNodeData;
    nameless.data = { ...data, label: null, device: { ...data.device, name: null } } as unknown as CanvasNodeData;
    await renderPageWithCanvas([nameless]);
    expect(await screen.findByText("Routing")).toBeTruthy();
    expect(screen.getByText(UNNAMED_DEVICE_LABEL)).toBeTruthy();
    expect((rfProps.current!.nodes as Array<{ ariaLabel?: string }>)[0].ariaLabel).toBe(`Device ${UNNAMED_DEVICE_LABEL}`);
  });

  // Review fix F1 (issue #34): l3_duplicate_route is informational, not a
  // problem cabling's own save-gate refuses on; a validate result naming
  // only that reason must not toast an error or turn the badge red.
  it("does not toast an error or mark the badge invalid for a duplicate-only validate result", async () => {
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: true,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_duplicate_route", detail: null },
          ],
        }),
      ),
    );
    await renderPageWithCanvas([l3Node("n1", "d-1", [route(), route()])]);

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));

    expect(toastError).not.toHaveBeenCalled();
    const renderedNodes = rfProps.current?.nodes as Array<{ id: string; data: DeviceNodeData }>;
    const renderedNode = renderedNodes.find((n) => n.id === "n1");
    expect(renderedNode?.data.l3ValidationInvalid).toBeUndefined();
  });

  // Round-2 review G2 (issue #34): routeProblems (and the red badge it
  // drives) must not survive a topology id navigation. This page does NOT
  // remount on a param-only route change (both routes match the same
  // "/topology/:id" pattern), so a stale useState value genuinely persists
  // unless the id-change path clears it.
  it("clears a stale routing problem set when the topology id changes", async () => {
    server.use(
      http.get(`/api/cabling/topologies/${OTHER_TOPO_ID}`, () => HttpResponse.json(OTHER_TOPOLOGY)),
      http.get(`/api/cabling/topologies/${OTHER_TOPO_ID}/versions`, () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 200 }),
      ),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () =>
        HttpResponse.json({
          valid: false,
          invalid_edges: [],
          device_ids: [],
          invalid_routes: [
            { node_id: "n1", device_id: "d-1", index: 0, reason: "l3_bad_destination", detail: null },
          ],
        }),
      ),
    );
    renderPageWithNav();
    await screen.findByText("Parent topology");
    await waitForCanvasReady();
    act(() => {
      useTopologyStore.setState({
        nodes: [l3Node("n1", "d-1", [route()])],
        edges: [],
        selectedEdgeLayer: "L2",
      });
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    const nodesBeforeNav = rfProps.current?.nodes as Array<{ id: string; data: DeviceNodeData }>;
    expect(nodesBeforeNav.find((n) => n.id === "n1")?.data.l3ValidationInvalid).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "go to other topology" }));
    await screen.findByText("Other topology");
    // The store now holds the OTHER topology's "n1" (device d-other), not the
    // parent's (device d-1).
    await waitFor(() => {
      const n1 = useTopologyStore.getState().nodes.find((n) => n.id === "n1");
      expect((n1?.data as DeviceNodeData | undefined)?.device?.id).toBe("d-other");
    });

    await waitFor(() => {
      const nodesAfterNav = rfProps.current?.nodes as Array<{ id: string; data: DeviceNodeData }>;
      const n1 = nodesAfterNav.find((n) => n.id === "n1");
      expect(n1?.data.device?.id).toBe("d-other");
      expect(n1?.data.l3ValidationInvalid).not.toBe(true);
    });
  });
});
