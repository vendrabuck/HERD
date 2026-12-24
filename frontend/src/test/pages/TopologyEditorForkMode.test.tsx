import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeChangeset, type Node } from "@xyflow/react";
import type { CanvasNodeData } from "@/types/topology.types";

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

// Round-2 review G2 (issue #34): captures the props ReactFlow was last
// rendered with, the same pattern TopologyEditorPage.L3Routing.test.tsx
// uses, so a test can read `l3ValidationInvalid` off the derived `nodes`
// prop directly without needing DeviceNode's own DOM (still mocked away
// below, for every other test in this file).
const rfProps = { current: null as Record<string, unknown> | null };

// React Flow renders a heavy canvas that does not work in jsdom. Stub the visual
// components but keep the provider/hooks and the store's graph helpers real.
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

// Skip the inventory device re-fetch: hydrate is identity here.
// Hydration is the identity here, except in a test that sets `real` to run the
// real batch (issue #1659).
const hydration = vi.hoisted(() => ({ real: false }));
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (d: Parameters<typeof actual.hydrateCanvasNodes>[0]) =>
      hydration.real ? actual.hydrateCanvasNodes(d) : Promise.resolve(d),
  };
});

// Issue #1323: captures the browser's props so a test can see whether the
// page offers "Add to canvas" (onAddToCanvas) in each fork state.
const browserProps = { current: null as Record<string, unknown> | null };
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: (props: Record<string, unknown>) => {
    browserProps.current = props;
    return <div data-testid="equipment-browser" />;
  },
}));

vi.mock("@/components/topology-editor/nodes/DeviceNode", () => ({ DeviceNode: () => null }));
vi.mock("@/components/topology-editor/edges/LayerEdge", () => ({ LayerEdge: () => null }));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { NODE_KEYBOARD_HELP_READ_ONLY, nodeKeyboardHelp } from "@/lib/canvasConnect";
import { HYDRATION_TIMEOUT_MS } from "@/api/inventory";
import { UNNAMED_DEVICE_LABEL } from "@/lib/canvasValues";
import { NOT_STARTED_TEXT, NO_AS_BUILT_RECORD_TEXT } from "@/lib/forkLoad";
import { FORK_AUTOSAVE_DELAY_MS } from "@/hooks/useForkAutosave";
import { COMMIT_WITHOUT_NEW_DEVICES_TEXT, NO_DEVICE_COMMIT_TEXT } from "@/lib/deviceSetAfterSave";
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import { toastText } from "../toastText";

// The real setTimeout, captured before any test fakes the timers (issue #1659).
const realSetTimeout = globalThis.setTimeout;

const errorTexts = () => toastError.mock.calls.map(([message]) => toastText(message));

const TOPO_ID = "topo-1";
const RES_ID = "res-1";

function forkNode(id: string, deviceId: string) {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: { device: { id: deviceId, name: deviceId, topology_type: "PHYSICAL" }, label: deviceId, topologyType: "PHYSICAL" },
  };
}

// A device whose name on the canvas differs from its id (issue #2152).
const FORK_NODE_NAME = "core-1";
function makeNamedFork() {
  const node = forkNode("fork-node", "d-fork");
  node.data.device.name = FORK_NODE_NAME;
  node.data.label = FORK_NODE_NAME;
  return makeFork({ canvas_data: { nodes: [node], edges: [], selectedEdgeLayer: "L2" } });
}

function makeFork(overrides: Record<string, unknown> = {}) {
  return {
    id: "fork-1",
    reservation_id: RES_ID,
    parent_topology_id: TOPO_ID,
    parent_version_id: null,
    status: "ACTIVE",
    canvas_data: { nodes: [forkNode("fork-node", "d-fork")], edges: [], selectedEdgeLayer: "L2" },
    created_at: "2026-06-01T00:00:00Z",
    updated_at: "2026-06-01T00:00:00Z",
    connections: [],
    versions: [
      { id: "fv-1", fork_id: "fork-1", version_number: 1, restored_from_id: null, created_at: "2026-06-01T00:00:00Z" },
    ],
    // null except while the draft holds a restored-but-unsaved snapshot
    // (issue #622 contract, revised 2026-08-28).
    draft_restored_from_id: null,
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
  canvas_data: { nodes: [forkNode("parent-node", "d-parent")], edges: [], selectedEdgeLayer: "L2" },
};

const RESERVATION = {
  id: RES_ID,
  user_id: "u",
  owner_name: "u",
  device_ids: ["d-fork"],
  topology_id: TOPO_ID,
  topology_type: "PHYSICAL",
  purpose: "fork test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-01T00:00:00Z",
};

function baseHandlers(fork: Record<string, unknown>, reservation: Record<string, unknown> = RESERVATION) {
  return [
    http.get(`/api/reservations/${RES_ID}/fork`, () => HttpResponse.json(fork)),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
    http.get(`/api/reservations/${RES_ID}`, () => HttpResponse.json(reservation)),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
  ];
}

function renderPage() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}?reservationId=${RES_ID}`]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
          <Route path="/reservations" element={<div>reservations page</div>} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

beforeEach(() => {
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  hydration.real = false;
  rfProps.current = null;
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

// Issue #2067: View as-built on a reservation that ended without a fork read a
// 404 the editor had no path for, and it stayed on "Loading canvas..." under
// the live edit bar. A failed fork read now shows the reason and the way back.
describe("TopologyEditorPage live edit when the fork read fails (issue #2067)", () => {
  function serveForkFailure(
    answer: () => Response,
    reservation: Record<string, unknown> | null,
  ) {
    let forkReads = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, () => {
        forkReads += 1;
        return answer();
      }),
      ...(reservation === null
        ? [
            http.get(`/api/reservations/${RES_ID}`, () =>
              HttpResponse.json({ detail: "Reservation not found" }, { status: 404 }),
            ),
          ]
        : []),
      ...baseHandlers(makeFork(), reservation ?? RESERVATION),
    );
    return () => forkReads;
  }

  function expectNoEditor() {
    expect(screen.queryByText("Loading canvas...")).not.toBeInTheDocument();
    expect(screen.queryByText("EDITING LIVE RESERVATION")).not.toBeInTheDocument();
    expect(screen.queryByText(/Editing reservation/)).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Loading fork..." })).not.toBeInTheDocument();
    expect(screen.queryByTestId("react-flow")).not.toBeInTheDocument();
  }

  it.each(["CANCELLED", "FAILED", "COMPLETED"])(
    "says a %s reservation with no fork has no as-built record, and offers the way back",
    async (status) => {
      serveForkFailure(
        () => HttpResponse.json({ detail: "Fork not found" }, { status: 404 }),
        { ...RESERVATION, status },
      );
      renderPage();
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        /^This reservation has no as-built record: it ended before its topology was set up\.$/,
      );
      expect(NO_AS_BUILT_RECORD_TEXT).toBe(
        "This reservation has no as-built record: it ended before its topology was set up.",
      );
      expectNoEditor();
      fireEvent.click(screen.getByRole("button", { name: "Back to reservations" }));
      expect(await screen.findByText("reservations page")).toBeInTheDocument();
    },
  );

  it.each(["PENDING", "PENDING_PROVISION"])(
    "says a %s reservation has not started, never that it ended, and offers Retry",
    async (status) => {
      let activated = false;
      const forkReads = serveForkFailure(
        () =>
          activated
            ? HttpResponse.json(makeFork())
            : HttpResponse.json({ detail: "Fork not found" }, { status: 404 }),
        { ...RESERVATION, status },
      );
      renderPage();
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        "Could not load this reservation's topology. Fork not found",
      );
      expect(screen.getByText(NOT_STARTED_TEXT)).toBeInTheDocument();
      expect(NOT_STARTED_TEXT).toBe(
        "This reservation has not started, so its topology is not set up yet. Retry once it is active.",
      );
      expect(screen.queryByText(NO_AS_BUILT_RECORD_TEXT)).not.toBeInTheDocument();
      expect(screen.queryByText(/ended/)).not.toBeInTheDocument();
      expectNoEditor();

      activated = true;
      const reads = forkReads();
      fireEvent.click(
        screen.getByRole("button", { name: "Retry loading this reservation's topology" }),
      );
      await waitForCanvasReady();
      expect(forkReads()).toBe(reads + 1);
      expect(screen.queryByText(NOT_STARTED_TEXT)).not.toBeInTheDocument();
    },
  );

  it("shows a load error with the server's reason and Retry for a 503, and loads the fork when Retry succeeds", async () => {
    let fail = true;
    const forkReads = serveForkFailure(
      () =>
        fail
          ? HttpResponse.json({ detail: "Cabling service is unavailable" }, { status: 503 })
          : HttpResponse.json(makeFork()),
      RESERVATION,
    );
    renderPage();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Could not load this reservation's topology. Cabling service is unavailable",
    );
    expect(screen.queryByText(NO_AS_BUILT_RECORD_TEXT)).not.toBeInTheDocument();
    expectNoEditor();
    expect(screen.getByRole("button", { name: "Back to reservations" })).toBeInTheDocument();

    fail = false;
    const reads = forkReads();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this reservation's topology" }));
    await waitForCanvasReady();
    expect(forkReads()).toBe(reads + 1);
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["fork-node"]);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("calls a 404 on an ACTIVE reservation a load error, not a missing as-built record", async () => {
    serveForkFailure(
      () => HttpResponse.json({ detail: "Reservation not found" }, { status: 404 }),
      RESERVATION,
    );
    renderPage();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(
      "Could not load this reservation's topology. Reservation not found",
    );
    expect(screen.queryByText(NO_AS_BUILT_RECORD_TEXT)).not.toBeInTheDocument();
    expectNoEditor();
  });

  it("calls a 404 a load error when the reservation itself cannot be read", async () => {
    serveForkFailure(
      () => HttpResponse.json({ detail: "Fork not found" }, { status: 404 }),
      null,
    );
    renderPage();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not load this reservation's topology. Fork not found");
    expect(screen.queryByText(NO_AS_BUILT_RECORD_TEXT)).not.toBeInTheDocument();
    expectNoEditor();
  });
});

describe("TopologyEditorPage live-edit fork mode", () => {
  // Issue #1659: the fork's own load waits on the inventory batch too.
  it("with an inventory batch that never answers, the fork loads at the hydration bound with its stored data and Commit is enabled", async () => {
    let batchRequests = 0;
    server.use(
      ...baseHandlers(makeFork()),
      http.post("/api/inventory/devices/batch", () => {
        batchRequests += 1;
        return new Promise<never>(() => {});
      }),
    );
    hydration.real = true;
    // Only setTimeout and clearTimeout are faked, and the clock moves only
    // when the test moves it, so nothing but the bound can end the wait.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderPage();
      for (let i = 0; i < 500 && batchRequests === 0; i++) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
          await new Promise((resolve) => realSetTimeout(resolve, 0));
        });
      }
      expect(batchRequests).toBe(1);
      await act(() => vi.advanceTimersByTimeAsync(HYDRATION_TIMEOUT_MS - 1));
      expect(screen.getByRole("button", { name: "Loading fork..." })).toBeDisabled();
      expect(useTopologyStore.getState().nodes).toEqual([]);
      await act(() => vi.advanceTimersByTimeAsync(1));
      await act(() => vi.advanceTimersByTimeAsync(50));
    } finally {
      vi.useRealTimers();
    }
    await waitForCanvasReady();
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["fork-node"]);
    expect(useTopologyStore.getState().nodes[0].data).toMatchObject({ label: "d-fork" });
    expect(await screen.findByRole("button", { name: "Commit to reservation" })).toBeEnabled();
  });

  it("loads the reservation fork canvas, not the parent topology canvas", async () => {
    server.use(...baseHandlers(makeFork()));
    renderPage();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();
    // The parent topology's node must never reach the canvas in live-edit mode.
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).not.toContain("parent-node");
    // The live-edit bar is shown for an editable (ACTIVE) fork.
    expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
  });

  it("disables Commit and reads 'Loading fork...' until the fork hydrates; a click during that window issues no fork save or device PATCH", async () => {
    // The fork GET is held open deliberately, reproducing the window between
    // the reservation query resolving (isLoading flips false, the canvas and
    // LiveEditBar render) and hydrateAndLoadCanvas finishing: before this
    // fix, the store held no nodes and the Commit button was fully enabled
    // in that window, so a click there saved an empty canvas as a new fork
    // version and then PATCHed an empty device_ids (422 from the
    // reservations schema).
    let resolveFork: (value: unknown) => void = () => {};
    const forkGate = new Promise((resolve) => {
      resolveFork = resolve;
    });
    let forkSaveHit = false;
    let devicePatchHit = false;

    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, async () => {
        await forkGate;
        return HttpResponse.json(makeFork());
      }),
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
      http.get(`/api/reservations/${RES_ID}`, () => HttpResponse.json(RESERVATION)),
      http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        forkSaveHit = true;
        return HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [],
          built: [],
          unchanged_count: 0,
        });
      }),
      http.patch(`/api/reservations/${RES_ID}`, () => {
        devicePatchHit = true;
        return HttpResponse.json(RESERVATION);
      }),
    );

    renderPage();

    const loadingCommit = await screen.findByRole("button", { name: "Loading fork..." });
    expect(loadingCommit).toBeDisabled();

    // A disabled button dispatches no click handler, in jsdom as in a real
    // browser; this is the one reachable way a user could try to commit
    // during hydration, and it must reach neither endpoint.
    fireEvent.click(loadingCommit);
    expect(forkSaveHit).toBe(false);
    expect(devicePatchHit).toBe(false);

    // Once the fork resolves and the canvas hydrates, the button flips to
    // its normal enabled state and a real click behaves as the existing
    // happy-path test expects.
    resolveFork(undefined);
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();
    const readyCommit = await screen.findByRole("button", { name: "Commit to reservation" });
    expect(readyCommit).toBeEnabled();

    fireEvent.click(readyCommit);
    await waitFor(() => expect(forkSaveHit).toBe(true));
  });

  it("commit calls the fork save and the device PATCH, never the parent topology PUT", async () => {
    let forkSaveHit = false;
    let parentPutHit = false;
    let devicePatchHit = false;

    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        forkSaveHit = true;
        return HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [],
          built: [{ device_a_id: "d-fork", port_a: "1", device_b_id: "d-x", port_b: "2", layer: "L2" }],
          unchanged_count: 0,
        });
      }),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => {
        parentPutHit = true;
        return HttpResponse.json(PARENT_TOPOLOGY);
      }),
      http.patch(`/api/reservations/${RES_ID}`, () => {
        devicePatchHit = true;
        return HttpResponse.json(RESERVATION);
      }),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() => expect(forkSaveHit).toBe(true));
    await waitFor(() => expect(devicePatchHit).toBe(true));
    // The core promise of the epic: the parent topology PUT is gone from this path.
    expect(parentPutHit).toBe(false);
    // The save result is surfaced as a toast.
    await waitFor(() => expect(toastCustom).toHaveBeenCalled());
  });

  it("the save toast names each device as the canvas draws it, one stored with no name included (issue #1784)", async () => {
    const nameless = forkNode("nameless-node", "d-nameless");
    nameless.data.device.name = null as unknown as string;
    nameless.data.label = null as unknown as string;
    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: { nodes: [forkNode("fork-node", "d-fork"), nameless], edges: [], selectedEdgeLayer: "L2" },
        }),
        { ...RESERVATION, device_ids: ["d-fork", "d-nameless"] },
      ),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [],
          built: [],
          unchanged_count: 0,
          constrained_edges_skipped: [
            {
              edge_id: null,
              source_device_id: "d-fork",
              source_port_name: "eth0",
              target_device_id: "d-nameless",
              target_port_name: "eth1",
            },
          ],
        }),
      ),
      http.patch(`/api/reservations/${RES_ID}`, () => HttpResponse.json(RESERVATION)),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("nameless-node"),
    );
    await waitForCanvasReady();
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() => expect(toastCustom).toHaveBeenCalled());
    const renderToast = toastCustom.mock.calls[0][0] as (t: { id: string }) => React.ReactElement<{
      deviceLabels: Record<string, string>;
    }>;
    expect(renderToast({ id: "t" }).props.deviceLabels).toEqual({
      "d-fork": "d-fork",
      "d-nameless": UNNAMED_DEVICE_LABEL,
    });
  });

  it("the fork autosave and the fork save send no React Flow view field on a node or a line (issue #1655)", async () => {
    const draftBodies: Array<{ nodes: Record<string, unknown>[]; edges: Record<string, unknown>[] }> = [];
    const saveBodies: Array<{ nodes: Record<string, unknown>[]; edges: Record<string, unknown>[] }> = [];
    const otherNode = forkNode("fork-node-2", "d-fork-2");
    const line = {
      id: "e-1",
      source: "fork-node",
      target: "fork-node-2",
      type: "layerEdge",
      data: { layer: "L1", source_port_name: "eth1", target_port_name: "eth2", pathValid: true, pathHopCount: 1 },
    };
    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: { nodes: [forkNode("fork-node", "d-fork"), otherNode], edges: [line], selectedEdgeLayer: "L2" },
        }),
        { ...RESERVATION, device_ids: ["d-fork", "d-fork-2"] },
      ),
      http.post("/api/cabling/pathfind/batch", () =>
        HttpResponse.json({ results: [{ reachable: true, hop_count: 1, paths: [] }] }),
      ),
      http.put(`/api/reservations/${RES_ID}/fork/canvas`, async ({ request }) => {
        draftBodies.push(((await request.json()) as { canvas_data: (typeof draftBodies)[number] }).canvas_data);
        return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: null });
      }),
      http.post(`/api/reservations/${RES_ID}/fork/save`, async ({ request }) => {
        saveBodies.push(((await request.json()) as { canvas_data: (typeof saveBodies)[number] }).canvas_data);
        return HttpResponse.json({ fork_id: "fork-1", version_number: 2, released: [], built: [], unchanged_count: 1 });
      }),
    );

    renderPage();
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node-2"));
    await waitForCanvasReady();

    // A real edit (a move) so the autosave fires, plus React Flow's view
    // state on both nodes and the line.
    act(() =>
      useTopologyStore.getState().onNodesChange(
        new NodeChangeset<Node<CanvasNodeData>>([
          { id: "fork-node", type: "select", selected: true },
          { id: "fork-node-2", type: "dimensions", dimensions: { width: 150, height: 70 }, setAttributes: true },
          { id: "fork-node", type: "position", position: { x: 40, y: 40 }, dragging: false },
        ]),
      ),
    );
    act(() =>
      useTopologyStore.setState((state) => ({ edges: state.edges.map((e) => ({ ...e, selected: true, animated: true })) })),
    );
    expect(useTopologyStore.getState().nodes.find((n) => n.id === "fork-node")).toMatchObject({ selected: true, dragging: false });
    expect(useTopologyStore.getState().nodes.find((n) => n.id === "fork-node-2")).toMatchObject({ width: 150, measured: { width: 150, height: 70 } });

    await waitFor(() => expect(draftBodies).toHaveLength(1), { timeout: 5000 });
    await waitFor(() => expect(screen.getByRole("button", { name: "Commit to reservation" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
    await waitFor(() => expect(saveBodies).toHaveLength(1));

    for (const body of [draftBodies[0], saveBodies[0]]) {
      expect(body.nodes.map((n) => n.id)).toEqual(["fork-node", "fork-node-2"]);
      expect(body.nodes[0].position).toEqual({ x: 40, y: 40 });
      for (const n of body.nodes) {
        for (const key of ["selected", "dragging", "measured", "width", "height", "resizing"]) {
          expect(n).not.toHaveProperty(key);
        }
      }
      expect(body.edges).toHaveLength(1);
      for (const key of ["selected", "animated", "style", "zIndex"]) expect(body.edges[0]).not.toHaveProperty(key);
    }
  });

  // Opening live edit writes nothing: the pathfind answer the page stores on
  // each line after the load is not an edit, so no draft PUT follows it, and
  // the first PUT is the one a real edit sends. The stored line is in the
  // shape a seed writes it (no `type`, no path answer), so the canvas the
  // editor holds after the load differs from the stored one.
  function seededLineFork() {
    const line = {
      id: "e-seeded",
      source: "fork-node",
      target: "fork-node-2",
      data: { layer: "L1", source_port_name: "eth1", target_port_name: "eth2" },
    };
    return makeFork({
      canvas_data: {
        nodes: [forkNode("fork-node", "d-fork"), forkNode("fork-node-2", "d-fork-2")],
        edges: [line],
        selectedEdgeLayer: "L2",
      },
    });
  }

  function seededLineHandlers(draftBodies: Array<{ edges: Record<string, unknown>[] }>) {
    return [
      ...baseHandlers(seededLineFork(), { ...RESERVATION, device_ids: ["d-fork", "d-fork-2"] }),
      http.post("/api/cabling/pathfind/batch", () =>
        HttpResponse.json({ results: [{ reachable: true, hop_count: 3, paths: [] }] }),
      ),
      http.put(`/api/reservations/${RES_ID}/fork/canvas`, async ({ request }) => {
        draftBodies.push(((await request.json()) as { canvas_data: (typeof draftBodies)[number] }).canvas_data);
        return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: null });
      }),
    ];
  }

  async function waitForPathAnswer() {
    await waitFor(() =>
      expect(useTopologyStore.getState().edges.find((e) => e.id === "e-seeded")?.data).toMatchObject({
        pathValid: true,
        pathHopCount: 3,
      }),
    );
  }

  it("opening live edit sends no draft PUT past the autosave delay; the first edit sends exactly one", async () => {
    const draftBodies: Array<{ edges: Record<string, unknown>[] }> = [];
    server.use(...seededLineHandlers(draftBodies));

    renderPage();
    await waitForCanvasReady();
    await waitForPathAnswer();
    await act(() => new Promise((resolve) => realSetTimeout(resolve, FORK_AUTOSAVE_DELAY_MS + 500)));
    expect(draftBodies).toHaveLength(0);

    act(() =>
      useTopologyStore.getState().onNodesChange(
        new NodeChangeset<Node<CanvasNodeData>>([
          { id: "fork-node", type: "position", position: { x: 40, y: 40 }, dragging: false },
        ]),
      ),
    );
    await waitFor(() => expect(draftBodies).toHaveLength(1), { timeout: FORK_AUTOSAVE_DELAY_MS + 3000 });
    await act(() => new Promise((resolve) => realSetTimeout(resolve, FORK_AUTOSAVE_DELAY_MS + 500)));
    expect(draftBodies).toHaveLength(1);
    // The PUT carries the canvas whole, the line's path answer included.
    expect(draftBodies[0].edges).toEqual([
      expect.objectContaining({ id: "e-seeded", data: expect.objectContaining({ pathValid: true, pathHopCount: 3 }) }),
    ]);
  }, 15000);

  it("leaving live edit after the path answers landed, with no edit, sends no draft PUT", async () => {
    const draftBodies: Array<{ edges: Record<string, unknown>[] }> = [];
    server.use(...seededLineHandlers(draftBodies));

    const { unmount } = renderPage();
    await waitForCanvasReady();
    await waitForPathAnswer();
    unmount();
    await act(() => new Promise((resolve) => realSetTimeout(resolve, 200)));
    expect(draftBodies).toHaveLength(0);
  });

  it("PATCH-adds a newly drawn device to the reservation BEFORE saving the fork (issue #701)", async () => {
    // d-new is on the canvas but not yet in the reservation's device_ids: the
    // membership check on save would 409 unless the device joins the
    // reservation first.
    const calls: string[] = [];
    const patchBodies: unknown[] = [];
    let patchCount = 0;

    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: {
            nodes: [forkNode("fork-node", "d-fork"), forkNode("new-node", "d-new")],
            edges: [],
            selectedEdgeLayer: "L2",
          },
        }),
      ),
      http.patch(`/api/reservations/${RES_ID}`, async ({ request }) => {
        calls.push("patch");
        patchCount += 1;
        patchBodies.push(await request.json());
        return HttpResponse.json(RESERVATION);
      }),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        calls.push("save");
        return HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [],
          built: [],
          unchanged_count: 0,
        });
      }),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("new-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() => expect(calls).toEqual(["patch", "save"]));
    const body = patchBodies[0] as { device_ids: string[] };
    expect(new Set(body.device_ids)).toEqual(new Set(["d-fork", "d-new"]));

    // Nothing was removed, so the pre-save add already left the reservation's
    // device set at exactly the canvas's: no redundant settle-PATCH after save.
    await waitFor(() => expect(toastCustom).toHaveBeenCalled());
    expect(patchCount).toBe(1);
  });

  it("a failed device-set PATCH blocks the fork save entirely (issue #701)", async () => {
    let forkSaveHit = false;

    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: {
            nodes: [forkNode("fork-node", "d-fork"), forkNode("new-node", "d-new")],
            edges: [],
            selectedEdgeLayer: "L2",
          },
        }),
      ),
      http.patch(`/api/reservations/${RES_ID}`, () =>
        HttpResponse.json({ detail: "Cannot add device to a full reservation" }, { status: 409 }),
      ),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        forkSaveHit = true;
        return HttpResponse.json({});
      }),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("new-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Cannot add device to a full reservation"),
    );
    // The fork save must never be attempted once the device-set PATCH failed:
    // saving now would still 409 on membership.
    expect(forkSaveHit).toBe(false);
  });

  it("a device-set PATCH refused for the window names each busy device by its canvas name and when it frees (issue #1939)", async () => {
    const sentence = "Time conflict: devices ['d-new'] already reserved in the requested window";
    let forkSaveHit = false;
    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: {
            nodes: [forkNode("fork-node", "d-fork"), forkNode("new-node", "d-new")],
            edges: [],
            selectedEdgeLayer: "L2",
          },
        }),
      ),
      http.patch(`/api/reservations/${RES_ID}`, () =>
        HttpResponse.json(
          {
            detail: sentence,
            conflicts: [
              {
                device_id: "d-new",
                free_at: "2030-01-07T12:00:00Z",
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2030-01-07T10:00:00Z", end_time: "2030-01-07T12:00:00Z" }],
              },
            ],
          },
          { status: 409 },
        ),
      ),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        forkSaveHit = true;
        return HttpResponse.json({});
      }),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("new-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `Update refused: 1 device is booked in this window\n⁨d-new⁩: busy in this window, free from ${new Date("2030-01-07T12:00:00Z").toLocaleString()}`,
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
    // Issue #2140: the server's id sentence is left to machine readers.
    expect(String(toastError.mock.calls.at(-1)?.[0])).not.toContain(sentence);
    expect(forkSaveHit).toBe(false);
  });

  // Issue #2140: the PATCH asks for the union of the reservation's devices and
  // the canvas's, so a refused device can be one the user already took off the
  // canvas. The canvas holds no name for it; the toast says so in words.
  it("a device-set PATCH refused for a device the canvas no longer holds names it Unknown device, never by its id (issue #2140)", async () => {
    const OFF_CANVAS = "5d1c7d62-0000-4000-8000-00000000000f";
    const asked: string[][] = [];
    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: {
            nodes: [forkNode("fork-node", "d-fork"), forkNode("new-node", "d-new")],
            edges: [],
            selectedEdgeLayer: "L2",
          },
        }),
        { ...RESERVATION, device_ids: ["d-fork", OFF_CANVAS] },
      ),
      http.patch(`/api/reservations/${RES_ID}`, async ({ request }) => {
        asked.push(((await request.json()) as { device_ids: string[] }).device_ids);
        return HttpResponse.json(
          {
            detail: `Time conflict: devices ['${OFF_CANVAS}'] already reserved in the requested window`,
            conflicts: [
              {
                device_id: OFF_CANVAS,
                free_at: "2030-01-07T12:00:00Z",
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2030-01-07T10:00:00Z", end_time: "2030-01-07T12:00:00Z" }],
              },
            ],
          },
          { status: 409 },
        );
      }),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("new-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `Update refused: 1 device is booked in this window\nUnknown device: busy in this window, free from ${new Date("2030-01-07T12:00:00Z").toLocaleString()}`,
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
    expect(asked.at(-1)).toContain(OFF_CANVAS);
    expect(String(toastError.mock.calls.at(-1)?.[0])).not.toContain(OFF_CANVAS.slice(0, 8));
  });

  it("the save toast names a device the save took off the canvas by its stored name (issue #2140)", async () => {
    const gone = forkNode("gone-node", "d-gone");
    gone.data.device.name = "spine-gone";
    server.use(
      ...baseHandlers(
        makeFork({
          canvas_data: { nodes: [forkNode("fork-node", "d-fork"), gone], edges: [], selectedEdgeLayer: "L2" },
        }),
        { ...RESERVATION, device_ids: ["d-fork", "d-gone"] },
      ),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [
            { device_a_id: "d-fork", port_a: "eth0", device_b_id: "d-gone", port_b: "eth1", layer: "L2",
              physical_connection_id: null, edge_key: null },
          ],
          built: [],
          unchanged_count: 0,
        }),
      ),
      http.patch(`/api/reservations/${RES_ID}`, () => HttpResponse.json(RESERVATION)),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("gone-node"),
    );
    await waitForCanvasReady();
    act(() =>
      useTopologyStore.getState().onNodesChange(
        new NodeChangeset<Node<CanvasNodeData>>([{ id: "gone-node", type: "remove" }]),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() => expect(toastCustom).toHaveBeenCalled());
    const renderToast = toastCustom.mock.calls[0][0] as (t: { id: string }) => React.ReactElement<{
      deviceLabels: Record<string, string>;
    }>;
    expect(renderToast({ id: "t" }).props.deviceLabels).toEqual({
      "d-fork": "d-fork",
      "d-gone": "spine-gone",
    });
  });

  it("PATCH-removes a device from the reservation only AFTER the fork save succeeds (issue #701)", async () => {
    // The reservation still holds d-other, but it has been removed from the
    // canvas: the prune semantics require the settle-PATCH to run after the
    // save, never before, since it prunes wiring off the SAVED intended set.
    const calls: string[] = [];
    const patchBodies: unknown[] = [];
    let patchCount = 0;
    const reservationWithExtraDevice = { ...RESERVATION, device_ids: ["d-fork", "d-other"] };

    server.use(
      ...baseHandlers(makeFork(), reservationWithExtraDevice),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        calls.push("save");
        return HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [],
          built: [],
          unchanged_count: 0,
        });
      }),
      http.patch(`/api/reservations/${RES_ID}`, async ({ request }) => {
        calls.push("patch");
        patchCount += 1;
        patchBodies.push(await request.json());
        return HttpResponse.json(reservationWithExtraDevice);
      }),
    );

    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() => expect(calls).toEqual(["save", "patch"]));
    const body = patchBodies[0] as { device_ids: string[] };
    expect(body.device_ids).toEqual(["d-fork"]);
    expect(patchCount).toBe(1);
  });

  it("renders read-only when the fork is archived (ended reservation as-built)", async () => {
    server.use(...baseHandlers(makeFork({ status: "ARCHIVED" })));
    renderPage();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    // The read-only as-built bar and toolbar badge are shown, and the editable
    // commit affordance is absent.
    expect(screen.getByText("AS-BUILT RECORD (READ-ONLY)")).toBeInTheDocument();
    expect(screen.getByText(/As-built \(read-only\)/)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Commit to reservation" }),
    ).not.toBeInTheDocument();
  });

  // Issue #1854: the header chip names the reservation's purpose in its own
  // <bdi>, and a reservation with no purpose adds no parenthesis.
  describe("the header chip's purpose (issue #1854)", () => {
    const chip = (text: string) => (_content: string, element: Element | null) =>
      element?.tagName === "SPAN" && element.textContent === text;

    async function loaded(status: string, purpose: string | null) {
      server.use(...baseHandlers(makeFork({ status }), { ...RESERVATION, purpose }));
      renderPage();
      await waitFor(() =>
        expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
      );
      await waitForCanvasReady();
    }

    it("holds a purpose with a stray U+2069, an open U+2067, and a separator in its <bdi>, the words around it in order", async () => {
      await loaded("ACTIVE", "lab\u2069\u202E-1\u2029\u2067x");
      const shown = await screen.findByText(chip("Editing reservation (lab\u202E-1 \u2067x\u2069)"));
      const bdis = Array.from(shown.querySelectorAll("bdi"));
      expect(bdis.map((b) => b.textContent)).toEqual(["lab\u202E-1 \u2067x\u2069"]);
      expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    });

    it("reads a plain purpose unchanged, the text the Playwright smoke test matches", async () => {
      await loaded("ACTIVE", "fork test");
      expect(await screen.findByText(chip("Editing reservation (fork test)"))).toBeInTheDocument();
    });

    it("adds no parenthesis for a reservation with no purpose", async () => {
      await loaded("ACTIVE", null);
      const shown = await screen.findByText(chip("Editing reservation"));
      expect(shown.querySelector("bdi")).toBeNull();
    });

    it("the as-built chip holds the purpose the same way, and adds nothing for no purpose", async () => {
      await loaded("ARCHIVED", "lab\u202E1");
      const shown = await screen.findByText(chip("As-built (read-only) (lab\u202E1)"));
      expect(Array.from(shown.querySelectorAll("bdi")).map((b) => b.textContent)).toEqual(["lab\u202E1"]);
    });

    it("the as-built chip adds no parenthesis for a reservation with no purpose", async () => {
      await loaded("ARCHIVED", null);
      const shown = await screen.findByText(chip("As-built (read-only)"));
      expect(shown.querySelector("bdi")).toBeNull();
    });
  });

  // The node help React Flow shows (its keyboardDisabled string while
  // keyboard support is on; the editor sets both to the same text).
  function nodeHelp(): string | undefined {
    const config = rfProps.current?.ariaLabelConfig as Record<string, string> | undefined;
    expect(config?.["node.a11yDescription.default"]).toBe(config?.["node.a11yDescription.keyboardDisabled"]);
    return config?.["node.a11yDescription.keyboardDisabled"];
  }

  it("an archived fork offers no Add to canvas and no Connect selected (issue #1323)", async () => {
    server.use(...baseHandlers(makeFork({ status: "ARCHIVED" })));
    renderPage();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await screen.findByText("AS-BUILT RECORD (READ-ONLY)");
    expect(browserProps.current).not.toBeNull();
    expect(browserProps.current!.onAddToCanvas).toBeUndefined();
    expect(screen.queryByRole("button", { name: "Connect selected" })).not.toBeInTheDocument();
    expect(nodeHelp()).toBe(NODE_KEYBOARD_HELP_READ_ONLY);
  });

  it("an editable fork offers both, a fork history preview withdraws them, and exiting brings them back (issue #1323)", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.get(`/api/reservations/${RES_ID}/fork/versions/fv-1`, () =>
        HttpResponse.json({
          id: "fv-1",
          fork_id: "fork-1",
          version_number: 1,
          restored_from_id: null,
          created_at: "2026-06-01T00:00:00Z",
          canvas_data: { nodes: [forkNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
    );
    renderPage();
    await screen.findByText("EDITING LIVE RESERVATION");
    await waitForCanvasReady();
    expect(typeof browserProps.current!.onAddToCanvas).toBe("function");
    expect(screen.getByRole("button", { name: "Connect selected" })).toBeInTheDocument();
    expect(nodeHelp()).toBe(nodeKeyboardHelp("Control"));

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await screen.findByText(/Previewing version 1/);
    expect(browserProps.current!.onAddToCanvas).toBeUndefined();
    expect(screen.queryByRole("button", { name: "Connect selected" })).not.toBeInTheDocument();
    expect(nodeHelp()).toBe(NODE_KEYBOARD_HELP_READ_ONLY);

    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await screen.findByText("EDITING LIVE RESERVATION");
    expect(typeof browserProps.current!.onAddToCanvas).toBe("function");
    expect(screen.getByRole("button", { name: "Connect selected" })).toBeInTheDocument();
    expect(nodeHelp()).toBe(nodeKeyboardHelp("Control"));
  });

  it("Add to canvas of a dynamic template in live edit is refused with the drop's toast (issue #1323)", async () => {
    server.use(...baseHandlers(makeFork()));
    renderPage();
    await screen.findByText("EDITING LIVE RESERVATION");
    await waitFor(() => expect(browserProps.current!.addDisabled).toBe(false));
    const add = browserProps.current!.onAddToCanvas as (r: unknown) => boolean;
    let took = true;
    act(() => {
      took = add({ kind: "dynamicTemplate", template: { id: "dyn-1", name: "Ubuntu VM", icon: null } });
    });
    expect(took).toBe(false);
    expect(toastError).toHaveBeenCalledWith("Dynamic instances are set when the reservation is created", {
      id: "dynamic-live-edit",
    });
    expect(useTopologyStore.getState().nodes.some((n) => n.type === "dynamicPlaceholderNode")).toBe(false);
  });

  it("previewing a fork version shows the history banner and locks editing (issue #622)", async () => {
    const fork = makeFork();
    server.use(
      ...baseHandlers(fork),
      http.get(`/api/reservations/${RES_ID}/fork/versions/fv-1`, () =>
        HttpResponse.json({
          id: "fv-1",
          fork_id: "fork-1",
          version_number: 1,
          restored_from_id: null,
          created_at: "2026-06-01T00:00:00Z",
          canvas_data: { nodes: [forkNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
    );
    renderPage();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    // The fork's nodes reach the store before the editor accepts input (#1588).
    await waitForCanvasReady();

    // Editable before entering preview.
    expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v1-node"),
    );
    // Read-only history banner is up, and the live-edit commit affordance
    // (and thus Save/commit) is gone while it is.
    expect(screen.getByText(/Previewing version 1/)).toBeInTheDocument();
    expect(screen.queryByText("EDITING LIVE RESERVATION")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Commit to reservation" }),
    ).not.toBeInTheDocument();

    // Exiting restores the live draft the user was editing.
    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
  });

  it("closing the history panel while previewing also exits the preview (issue #622 review)", async () => {
    const fork = makeFork();
    server.use(
      ...baseHandlers(fork),
      http.get(`/api/reservations/${RES_ID}/fork/versions/fv-1`, () =>
        HttpResponse.json({
          id: "fv-1",
          fork_id: "fork-1",
          version_number: 1,
          restored_from_id: null,
          created_at: "2026-06-01T00:00:00Z",
          canvas_data: { nodes: [forkNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
    );
    renderPage();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    // The fork's nodes reach the store before the editor accepts input (#1588).
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v1-node"),
    );
    expect(screen.getByText(/Previewing version 1/)).toBeInTheDocument();

    // Close the panel via its own close control, NOT the banner's Exit
    // button: this must also exit the preview, not just hide the panel.
    fireEvent.click(screen.getByRole("button", { name: "Close history panel" }));

    await waitFor(() => expect(screen.queryByText(/Previewing version 1/)).not.toBeInTheDocument());
    expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
  });

  // Issue #1908: with the panel below the toolbar, the toolbar's History button
  // is reachable while the panel is open, so closing through it must end a
  // history view the same way the panel's close button does.
  it.each([
    { view: "preview", route: "the toolbar's History button" },
    { view: "preview", route: "the panel's close button" },
    { view: "diff", route: "the toolbar's History button" },
    { view: "diff", route: "the panel's close button" },
  ] as const)(
    "closing the history panel by $route while a $view is up ends it and unlocks the canvas (issue #1908)",
    async ({ view, route }) => {
      const fork = makeFork();
      server.use(
        ...baseHandlers(fork),
        http.get(`/api/reservations/${RES_ID}/fork/versions/fv-1`, () =>
          HttpResponse.json({
            id: "fv-1",
            fork_id: "fork-1",
            version_number: 1,
            restored_from_id: null,
            created_at: "2026-06-01T00:00:00Z",
            canvas_data: { nodes: [forkNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
          }),
        ),
      );
      renderPage();
      await waitFor(() =>
        expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
      );
      await waitForCanvasReady();
      expect(rfProps.current?.nodesDraggable).toBe(true);

      fireEvent.click(screen.getByRole("button", { name: "History" }));
      if (view === "preview") {
        fireEvent.click(screen.getByRole("button", { name: "Preview" }));
      } else {
        fireEvent.click(screen.getByRole("button", { name: "Diff" }));
        fireEvent.click(screen.getByRole("button", { name: "Compare" }));
      }
      // A diff of v1 against the current draft draws the draft's own nodes
      // (it annotates edges only), so only a preview changes the nodes.
      const banner = view === "preview" ? "HISTORY PREVIEW" : "COMPARING VERSIONS";
      await screen.findByText(banner);
      if (view === "preview") {
        await waitFor(() =>
          expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v1-node"]),
        );
      }
      expect(rfProps.current?.nodesDraggable).toBe(false);

      fireEvent.click(
        route === "the toolbar's History button"
          ? screen.getByRole("button", { name: "History" })
          : screen.getByRole("button", { name: "Close history panel" }),
      );

      expect(
        screen.queryByRole("complementary", { name: "Fork version history panel" }),
      ).not.toBeInTheDocument();
      await waitFor(() => expect(screen.queryByText(banner)).not.toBeInTheDocument());
      expect(screen.queryByRole("button", { name: /Exit (preview|diff)/ })).not.toBeInTheDocument();
      expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
      await waitFor(() =>
        expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["fork-node"]),
      );
      expect(rfProps.current?.nodesDraggable).toBe(true);
      expect(rfProps.current?.nodesConnectable).toBe(true);
    },
  );

  it("a diff overlay's removed-edge annotation never fires a pathfind request for that pair (issue #622 review)", async () => {
    // The current draft has two devices and NO edge between them; v1 (the
    // diff base) had an edge between the same two devices. Diffing v1 to
    // current therefore overlays a diffStatus:"removed" annotation edge for
    // that pair onto the canvas: a pair with no real committed wire.
    const secondNode = forkNode("other-node", "d-other");
    const fork = makeFork({
      canvas_data: {
        nodes: [forkNode("fork-node", "d-fork"), secondNode],
        edges: [],
        selectedEdgeLayer: "L2",
      },
    });
    const pathfindBodies: unknown[] = [];
    server.use(
      ...baseHandlers(fork),
      http.get(`/api/reservations/${RES_ID}/fork/versions/fv-1`, () =>
        HttpResponse.json({
          id: "fv-1",
          fork_id: "fork-1",
          version_number: 1,
          restored_from_id: null,
          created_at: "2026-06-01T00:00:00Z",
          canvas_data: {
            nodes: [forkNode("fork-node", "d-fork"), secondNode],
            edges: [
              {
                id: "e-v1",
                source: "fork-node",
                target: "other-node",
                type: "layerEdge",
                data: { layer: "L1", source_port_name: "eth1", target_port_name: "eth1" },
              },
            ],
            selectedEdgeLayer: "L2",
          },
        }),
      ),
      http.post("/api/cabling/pathfind/batch", async ({ request }) => {
        const body = await request.json();
        pathfindBodies.push(body);
        return HttpResponse.json({ results: [] });
      }),
    );
    renderPage();

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    // The fork's nodes reach the store before the editor accepts input (#1588).
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Diff" }));
    fireEvent.click(screen.getByRole("button", { name: "Compare" }));

    await waitFor(() => expect(screen.getByText(/Diff: v1/)).toBeInTheDocument());
    await waitFor(() =>
      expect(useTopologyStore.getState().edges.some((e) => e.data?.diffStatus === "removed")).toBe(
        true,
      ),
    );

    // No pathfind request, across the whole diff-mode session, ever asked
    // about the d-fork/d-other pair: the diff overlay's removed-edge
    // annotation must never be treated as a real wire needing validation.
    const askedAboutPair = pathfindBodies.some((body) =>
      (body as { pairs: { source_device_id: string; target_device_id: string }[] }).pairs.some(
        (p) =>
          (p.source_device_id === "d-fork" && p.target_device_id === "d-other") ||
          (p.source_device_id === "d-other" && p.target_device_id === "d-fork"),
      ),
    );
    expect(askedAboutPair).toBe(false);
  });
});

describe("TopologyEditorPage handleCommitToReservation error branches", () => {
  it("disables the Commit button with the invalid-edge count when an edge has no physical path, and never calls the fork save", async () => {
    // LiveEditBar itself disables the Commit button under the identical
    // invalidEdgeCount > 0 condition handleCommitToReservation guards
    // against, so this scenario is unreachable via a real click; the
    // page-level check is defense in depth. This test pins the reachable,
    // user-visible half of that guard: the button is disabled and titled
    // with the exact count, and the fork-save endpoint is never hit.
    let forkSaveHit = false;
    const fork = makeFork({
      canvas_data: {
        nodes: [forkNode("fork-node", "d-fork"), forkNode("other-node", "d-other")],
        edges: [
          {
            id: "e-bad",
            source: "fork-node",
            target: "other-node",
            type: "layerEdge",
            data: { layer: "L1", pathValid: false },
          },
        ],
        selectedEdgeLayer: "L2",
      },
    });
    server.use(
      ...baseHandlers(fork),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        forkSaveHit = true;
        return HttpResponse.json({});
      }),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    const commitButton = await screen.findByRole("button", { name: "Commit to reservation" });
    expect(commitButton).toBeDisabled();
    expect(commitButton).toHaveAttribute("title", "Cannot commit: 1 edge have no physical path");

    fireEvent.click(commitButton);
    expect(forkSaveHit).toBe(false);
  });

  it("a structured 409 port-claim conflict opens the conflict dialog and keeps the drawing", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json(
          {
            detail: {
              message: "Ports already claimed by another reservation",
              conflicts: [{ reservation_id: "res-x", device_id: "d-x", port: "eth1" }],
            },
          },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    const conflictHeading = await screen.findByText("Ports already claimed by another reservation");
    expect(
      screen.getByText((_, el) => el?.tagName === "SPAN" && el.textContent === "port eth1"),
    ).toBeInTheDocument();
    // The canvas is untouched: the fork node is still there for the user to rework.
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node");

    // Its own close button clears the conflict state.
    const conflictDialog = conflictHeading.closest("dialog") as HTMLDialogElement;
    fireEvent.click(
      within(conflictDialog).getByRole("button", { name: "Back to editing", hidden: true }),
    );
    await waitFor(() => expect(conflictDialog.open).toBe(false));
  });

  it("a plain 409 with a string detail toasts that string verbatim", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json({ detail: "Fork is not ACTIVE" }, { status: 409 }),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Fork is not ACTIVE"));
  });

  // Issue #1406: the conflict dialog renders the 409's message and each
  // conflict's ids. A body whose fields are not in that shape used to reach it
  // anyway and throw mid-render, which replaced the editor with the error page
  // and lost the unsaved drawing. Now such a body never opens the dialog: the
  // save shows a plain toast, and the editor and its canvas stay as they were.
  const GOOD_CONFLICT = { reservation_id: "res-x", device_id: "d-x", port: "eth1" };
  const SAVE_FAILED = "Failed to save the reservation fork";
  const malformedConflictBodies: Array<{
    name: string;
    respond: () => Response;
    toast: string;
  }> = [
    {
      name: "an object message",
      respond: () =>
        HttpResponse.json(
          { detail: { message: { text: "claimed" }, conflicts: [GOOD_CONFLICT] } },
          { status: 409 },
        ),
      toast: SAVE_FAILED,
    },
    {
      name: "a list message",
      respond: () =>
        HttpResponse.json(
          { detail: { message: ["a"], conflicts: [GOOD_CONFLICT] } },
          { status: 409 },
        ),
      toast: SAVE_FAILED,
    },
    {
      name: "a numeric device id",
      respond: () =>
        HttpResponse.json(
          { detail: { message: "Ports claimed", conflicts: [{ ...GOOD_CONFLICT, device_id: 7 }] } },
          { status: 409 },
        ),
      toast: "Ports claimed",
    },
    {
      name: "a null reservation id",
      respond: () =>
        HttpResponse.json(
          {
            detail: {
              message: "Ports claimed",
              conflicts: [{ ...GOOD_CONFLICT, reservation_id: null }],
            },
          },
          { status: 409 },
        ),
      toast: "Ports claimed",
    },
    {
      name: "an object port",
      respond: () =>
        HttpResponse.json(
          {
            detail: {
              message: "Ports claimed",
              conflicts: [{ ...GOOD_CONFLICT, port: { name: "eth1" } }],
            },
          },
          { status: 409 },
        ),
      toast: "Ports claimed",
    },
    {
      name: "a null conflict entry",
      respond: () =>
        HttpResponse.json(
          { detail: { message: "Ports claimed", conflicts: [GOOD_CONFLICT, null] } },
          { status: 409 },
        ),
      toast: "Ports claimed",
    },
    {
      name: "a very long message and a bad entry",
      respond: () =>
        HttpResponse.json(
          { detail: { message: "y".repeat(2000), conflicts: [{ ...GOOD_CONFLICT, port: 1 }] } },
          { status: 409 },
        ),
      // Cut to the shared 1000-character detail bound, like any other detail.
      toast: "y".repeat(997) + "...",
    },
    {
      name: "a detail that is a list",
      respond: () =>
        HttpResponse.json({ detail: [{ conflicts: [GOOD_CONFLICT] }] }, { status: 409 }),
      toast: SAVE_FAILED,
    },
    {
      name: "an HTML page instead of JSON",
      respond: () =>
        new HttpResponse("<html><body><h1>409 Conflict</h1></body></html>", {
          status: 409,
          headers: { "Content-Type": "text/html" },
        }),
      toast: SAVE_FAILED,
    },
  ];

  describe("a port-claim 409 whose fields are not in shape keeps the editor and its drawing (issue #1406)", () => {
    it.each(malformedConflictBodies)(
      "a 409 with $name shows a plain toast and keeps the editor and its drawing",
      async ({ respond, toast }) => {
        const fork = makeFork({
          canvas_data: {
            nodes: [forkNode("fork-node", "d-fork"), forkNode("other-node", "d-other")],
            edges: [
              {
                id: "e-kept",
                source: "fork-node",
                target: "other-node",
                type: "layerEdge",
                data: { layer: "L2" },
              },
            ],
            selectedEdgeLayer: "L2",
          },
        });
        server.use(
          ...baseHandlers(fork, { ...RESERVATION, device_ids: ["d-fork", "d-other"] }),
          http.post(`/api/reservations/${RES_ID}/fork/save`, respond),
        );
        renderPage();
        const commit = await screen.findByRole("button", { name: "Commit to reservation" });
        await waitFor(() => expect(commit).toBeEnabled());

        fireEvent.click(commit);

        await waitFor(() => expect(toastError).toHaveBeenCalledWith(toast));
        expect(toastError).toHaveBeenCalledTimes(1);
        // The editor is still mounted, not replaced by an error page, also
        // after the render that ends the commit, which follows the toast.
        await waitFor(() => expect(screen.getByRole("button", { name: "Commit to reservation" })).toBeEnabled());
        expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
        expect(screen.getByTestId("react-flow")).toBeInTheDocument();
        // The conflict dialog lists nothing: it was never handed the body.
        expect(screen.queryByText(/port eth1/)).not.toBeInTheDocument();
        // The drawing is exactly as it was.
        expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual([
          "fork-node",
          "other-node",
        ]);
        expect(useTopologyStore.getState().edges.map((e) => e.id)).toEqual(["e-kept"]);
      },
    );
  });

  it("a fork_device_not_member 409 names the offending devices in plain words (issue #701)", async () => {
    // The canvas only names d-fork, already a reservation member, so this
    // pins the save-time refusal (a device the PATCH could not add, or a
    // race with a concurrent removal), not the pre-save PATCH path.
    server.use(
      ...baseHandlers(makeNamedFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json(
          { detail: { error: "fork_device_not_member", device_ids: ["d-fork", "d-y"] } },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `These devices are not part of the reservation: \u2068${FORK_NODE_NAME}\u2069, Unknown device`,
        { className: BREAK_ANYWHERE_CLASS },
      ),
    );
  });

  // ADR 0014 phase 2 (issue #34): a fork save's L3 gate 409 renders a toast
  // naming the problem count and feeds invalid_routes into the same page
  // state the Routing panel's red badge and per-row reasons read (E4/E5).
  it("an l3_intent_invalid 409 toasts the problem count", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json(
          {
            detail: {
              error: "l3_intent_invalid",
              invalid_routes: [
                { node_id: "fork-node", device_id: "d-fork", index: 0, reason: "l3_bad_destination", detail: null },
                { node_id: "fork-node", device_id: "d-fork", index: 1, reason: "l3_unknown_interface", detail: null },
              ],
            },
          },
          { status: 409 },
        ),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Routing intent refused: 2 problems"),
    );
  });

  // Round-2 review G2 (issue #34): routeProblems (and the red badge it
  // drives) must be cleared on every wholesale canvas swap, not just the
  // three L3 outcome branches. Reproduces the review's exact failure
  // scenario: a fork-save 409 paints a red badge on "fork-node", then
  // Preview loads an older version WHOSE CANVAS REUSES THE SAME NODE ID
  // (the common case: routing edits on one node do not regenerate other
  // nodes' ids, and often not even that node's own). Before the fix, the
  // stale badge survived onto the read-only preview node, which was never
  // itself validated.
  it("a stale red badge does not survive onto a fork-history preview reusing the same node id", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json(
          {
            detail: {
              error: "l3_intent_invalid",
              invalid_routes: [
                { node_id: "fork-node", device_id: "d-fork", index: 0, reason: "l3_bad_destination", detail: null },
              ],
            },
          },
          { status: 409 },
        ),
      ),
      http.get(`/api/reservations/${RES_ID}/fork/versions/fv-1`, () =>
        HttpResponse.json({
          id: "fv-1",
          fork_id: "fork-1",
          version_number: 1,
          restored_from_id: null,
          created_at: "2026-06-01T00:00:00Z",
          // Same node id as the live draft's "fork-node": the reuse the
          // review's failure scenario depends on.
          canvas_data: { nodes: [forkNode("fork-node", "d-fork")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    // The fork's nodes reach the store before the editor accepts input (#1588).
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Routing intent refused: 1 problem"),
    );
    // Confirm the badge is genuinely red before Preview, or clearing it
    // would prove nothing.
    const nodesBeforePreview = rfProps.current?.nodes as Array<{ id: string; data: Record<string, unknown> }>;
    expect(nodesBeforePreview.find((n) => n.id === "fork-node")?.data.l3ValidationInvalid).toBe(true);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    // "Previewing version 1" flips synchronously on click, BEFORE the
    // version fetch and the subsequent async hydrate+loadCanvas swap the
    // store's nodes; wait for the actual canvas swap (the ghosted preview
    // node's isPreview flag) instead, or this assertion races the fix it
    // means to prove.
    await waitFor(() => {
      const nodes = rfProps.current?.nodes as Array<{ id: string; data: Record<string, unknown> }>;
      expect(nodes.find((n) => n.id === "fork-node")?.data.isPreview).toBe(true);
    });

    const nodesDuringPreview = rfProps.current?.nodes as Array<{ id: string; data: Record<string, unknown> }>;
    const previewNode = nodesDuringPreview.find((n) => n.id === "fork-node");
    expect(previewNode).toBeDefined();
    expect(previewNode?.data.l3ValidationInvalid).not.toBe(true);
  });

  // ADR 0014 phase 2 addendum (issue #34): a malformed data.l3 shape 422s
  // rather than being silently dropped, since the Routing panel should make
  // this shape impossible to produce in the first place.
  it("an l3_intent_malformed 422 toasts the parser's message", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json(
          {
            detail: {
              error: "l3_intent_malformed",
              node_id: "fork-node",
              message: "'l3' must be an object with exactly one key: 'routes'",
            },
          },
          { status: 422 },
        ),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Routing intent malformed: 'l3' must be an object with exactly one key: 'routes'",
        { className: BREAK_ANYWHERE_CLASS },
      ),
    );
  });

  it("a route-limit refusal names the switch as the canvas does, never by its id (issue #2152)", async () => {
    server.use(
      ...baseHandlers(makeNamedFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json(
          {
            detail: {
              error: "l3_intent_malformed",
              node_id: "fork-node",
              message:
                "switch 3f2b9c1e-1111-4222-8333-444455556666 has 1001 distinct routes; a switch carries at most 1000",
            },
          },
          { status: 422 },
        ),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        `Routing intent malformed: switch \u2068${FORK_NODE_NAME}\u2069 has 1001 distinct routes; a switch carries at most 1000`,
        { className: BREAK_ANYWHERE_CLASS },
      ),
    );
  });

  // Issue #1406: the toast reads the parser's message only as text. An
  // object message no longer matches the narrower (plain fallback); a blank
  // one keeps the routing wording with a fixed reason.
  describe("an l3_intent_malformed 422 whose message is not usable text toasts fixed text (issue #1406)", () => {
    it.each([
      ["an object message", { text: "bad" }, ["Failed to save the reservation fork"]],
      [
        "a blank message",
        "  ",
        ["Routing intent malformed: no reason given", { className: BREAK_ANYWHERE_CLASS }],
      ],
    ])("with %s", async (_name, message, expected) => {
      server.use(
        ...baseHandlers(makeFork()),
        http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
          HttpResponse.json(
            { detail: { error: "l3_intent_malformed", node_id: "fork-node", message } },
            { status: 422 },
          ),
        ),
      );
      renderPage();
      const commit = await screen.findByRole("button", { name: "Commit to reservation" });
      await waitFor(() => expect(commit).toBeEnabled());

      fireEvent.click(commit);

      await waitFor(() => expect(toastError).toHaveBeenCalledWith(...expected));
      // Read after the render that ends the commit, which follows the toast.
      await waitFor(() => expect(screen.getByRole("button", { name: "Commit to reservation" })).toBeEnabled());
      expect(screen.getByText("EDITING LIVE RESERVATION")).toBeInTheDocument();
  });
  });

  // ADR 0014 Decision 5 (issue #34): the L3 pass fails closed on an
  // inventory outage rather than passing unverified.
  it("an l3_config_unavailable 503 toasts that inventory could not be reached", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json({ detail: { error: "l3_config_unavailable" } }, { status: 503 }),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Could not verify routing intent: inventory unavailable",
      ),
    );
  });

  it("a transport failure with no detail falls back to the default save-failed message", async () => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json({}, { status: 500 }),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Failed to save the reservation fork"),
    );
  });

  it.each([
    [500, "confirmed"],
    [503, "updated"],
  ])("a %i for the device set after a successful fork save gets its own toast, distinct from a save failure", async (status, word) => {
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () =>
        HttpResponse.json({
          fork_id: "fork-1",
          version_number: 2,
          released: [],
          built: [],
          unchanged_count: 0,
        }),
      ),
      http.patch(`/api/reservations/${RES_ID}`, () => HttpResponse.json({ detail: "boom" }, { status })),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));

    // The canvas took no device off, so the message names none.
    await waitFor(() =>
      expect(errorTexts()).toEqual([
        `Canvas saved, but the reservation's devices were not ${word}. boom. Commit again to retry.`,
      ]),
    );
    // The fork-save toast still fired: the two failures are reported distinctly.
    expect(toastCustom).toHaveBeenCalled();
  });

  describe("a device taken off whose removal is refused after the save (issue #2240)", () => {
    // The reservation holds d-other as well. The fork, as it was read, draws it by name,
    // draws it with no name of its own (a canvas stored through the API), or does not
    // draw it; without a name from the fork, inventory's batch names it.
    type Drawn = "by name" | "without a name" | "not";
    async function commitWithout(refusal: () => Response, drawnAs: Drawn) {
      const drawn = drawnAs !== "not";
      const node = forkNode("other-node", "d-other");
      if (drawnAs === "by name") node.data.device.name = "leaf-other";
      else delete (node.data.device as { name?: string }).name;
      const batches: string[][] = [];
      const saves: unknown[] = [];
      const fork = makeFork({
        canvas_data: {
          nodes: [forkNode("fork-node", "d-fork"), ...(drawn ? [node] : [])],
          edges: [],
          selectedEdgeLayer: "L2",
        },
      });
      server.use(
        // The fork comes after the reservation: no name is asked for until it is here.
        http.get(`/api/reservations/${RES_ID}/fork`, async () => {
          await new Promise((resolve) => realSetTimeout(resolve, 100));
          return HttpResponse.json(fork);
        }),
        ...baseHandlers(fork, { ...RESERVATION, device_ids: ["d-fork", "d-other"] }),
        http.post("/api/inventory/devices/batch", async ({ request }) => {
          batches.push(((await request.json()) as { device_ids: string[] }).device_ids);
          return HttpResponse.json({ items: [{ id: "d-other", name: "leaf-other" }] });
        }),
        http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
          saves.push(1);
          return HttpResponse.json({ fork_id: "fork-1", version_number: 2, released: [], built: [], unchanged_count: 0 });
        }),
        http.patch(`/api/reservations/${RES_ID}`, refusal),
      );
      renderPage();
      await waitFor(() =>
        expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
      );
      await waitForCanvasReady();
      if (drawn) {
        act(() =>
          useTopologyStore.setState((state) => ({
            nodes: state.nodes.filter((n) => n.id !== "other-node"),
          })),
        );
      }
      if (drawnAs !== "by name") {
        await waitFor(() => expect(batches).toEqual([["d-other"]]));
        // The answer is read before the click below.
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 50)));
      }
      fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
      await waitFor(() => expect(toastError).toHaveBeenCalled());
      expect(saves).toHaveLength(1);
      if (drawnAs === "by name") expect(batches).toEqual([]);
      // The save toast's released lines name it the same way.
      const saved = toastCustom.mock.calls[0][0] as (t: { id: string }) => React.ReactElement<{
        deviceLabels: Record<string, string>;
      }>;
      expect(saved({ id: "t" }).props.deviceLabels["d-other"]).toBe("leaf-other");
    }

    it.each<[string, Drawn]>([
      ["the canvas drew it when it opened", "by name"],
      ["the stored canvas holds only its id", "without a name"],
      ["an earlier Commit already took it off", "not"],
    ])("names the device and the reason, and offers no retry that cannot succeed: %s", async (_name, drawn) => {
      await commitWithout(
        () => HttpResponse.json({ detail: "Cannot update a COMPLETED reservation" }, { status: 400 }),
        drawn,
      );
      expect(errorTexts()).toEqual([
        "Canvas saved, but 1 device is still on the reservation: \u2068leaf-other\u2069. " +
          "Cannot update a COMPLETED reservation. Reload the page to see the reservation as it is now.",
      ]);
      // It stays until dismissed, and the next Commit takes it down.
      const options = toastError.mock.calls[0][1] as { id: string; duration: number };
      expect(options.duration).toBe(Infinity);
      toastDismiss.mockClear();
      fireEvent.click(await screen.findByRole("button", { name: "Commit to reservation" }));
      expect(toastDismiss).toHaveBeenCalledWith(options.id);
      // The second Commit's own answer, so nothing of it is left for the next test.
      await waitFor(() => expect(toastError).toHaveBeenCalledTimes(2));
    });

    it("offers a retry when no answer came, and does not say the device is still on", async () => {
      await commitWithout(() => HttpResponse.error(), "by name");
      expect(errorTexts()).toEqual([
        "Canvas saved, but taking 1 device off the reservation was not confirmed: \u2068leaf-other\u2069. " +
          "The server did not answer. Commit again to retry.",
      ]);
    });
  });

  it("a canvas with no device is refused before anything is sent (issue #2240)", async () => {
    const sent: string[] = [];
    server.use(
      ...baseHandlers(makeFork()),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        sent.push("save");
        return HttpResponse.json({});
      }),
      http.patch(`/api/reservations/${RES_ID}`, () => {
        sent.push("patch");
        return HttpResponse.json(RESERVATION);
      }),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();
    act(() => useTopologyStore.setState({ nodes: [] }));
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
    expect(errorTexts()).toEqual([NO_DEVICE_COMMIT_TEXT]);
    expect(sent).toEqual([]);
  });

  it("an add refused for a line of the last committed canvas says to commit without it first (issue #2240)", async () => {
    const saves: unknown[] = [];
    server.use(
      ...baseHandlers(makeNamedFork(), { ...RESERVATION, device_ids: ["d-old"] }),
      http.post("/api/inventory/devices/batch", () =>
        HttpResponse.json({ items: [{ id: "d-old", name: "leaf-old" }] }),
      ),
      http.post(`/api/reservations/${RES_ID}/fork/save`, () => {
        saves.push(1);
        return HttpResponse.json({});
      }),
      http.patch(`/api/reservations/${RES_ID}`, () =>
        HttpResponse.json(
          {
            detail: "The reservation's wiring has unreachable edges in the cabling graph: e1 (no_path)",
            unreachable_edges: [{ source_device_id: "d-fork", target_device_id: "d-old", reason: "no_path" }],
            wiring_of: "reservation",
          },
          { status: 400 },
        ),
      ),
    );
    renderPage();
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("fork-node"),
    );
    await waitForCanvasReady();
    await act(() => new Promise((resolve) => realSetTimeout(resolve, 100)));
    fireEvent.click(screen.getByRole("button", { name: "Commit to reservation" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(errorTexts()).toEqual([
      "Update refused: 1 line of the reservation's wiring cannot be wired\n" +
        `\u2068${FORK_NODE_NAME}\u2069 to \u2068leaf-old\u2069: ${invalidEdgeReasonText("no_path")}\n` +
        COMMIT_WITHOUT_NEW_DEVICES_TEXT,
    ]);
    expect(saves).toEqual([]);
  });
});
