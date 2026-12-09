import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, act, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

// Pins issue #627's fix to TopologyEditorPage's handlePreviewVersion: a
// parent-topology version preview now routes through hydrateAndLoadCanvas
// (not a raw loadCanvas), and both the eventual loadCanvas call and the
// previewVersion flip are guarded by a request token, so a stale,
// superseded, or exited preview's late hydration can never clobber the
// store or the preview banner.

const { toastError } = vi.hoisted(() => ({
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => msg, {
    error: toastError,
    success: vi.fn(),
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: Record<string, unknown> & { children?: React.ReactNode }) => (
      <div data-testid="react-flow">{props.children as React.ReactNode}</div>
    ),
    Background: () => <div data-testid="rf-background" />,
    Controls: () => <div data-testid="rf-controls" />,
    MiniMap: () => <div data-testid="rf-minimap" />,
  };
});

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

// Mocked directly (not the lower-level hydrateCanvasNodes), so the
// "hydrated" output can be made observably different from the raw ghosted
// canvas handlePreviewVersion builds, and so tests can control exactly when
// a given preview's hydration resolves.
const { hydrateAndLoadCanvasMock } = vi.hoisted(() => ({
  hydrateAndLoadCanvasMock: vi.fn(),
}));
vi.mock("@/lib/canvasHydration", () => ({
  hydrateAndLoadCanvas: hydrateAndLoadCanvasMock,
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import type { CanvasData, CanvasNodeData } from "@/types/topology.types";

const TOPO_ID = "topo-preview-1";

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

// Marks every node as having passed through hydration, so a test can tell
// the store received the hydrated canvas rather than the raw ghosted one.
function markHydrated(canvas: CanvasData): CanvasData {
  return {
    ...canvas,
    nodes: canvas.nodes.map((n) => ({
      ...n,
      data: { ...(n.data as Record<string, unknown>), __hydrated: true },
    })) as unknown as CanvasData["nodes"],
  };
}

function deferred() {
  let resolveFn!: () => void;
  const promise = new Promise<void>((resolve) => {
    resolveFn = resolve;
  });
  return { promise, resolveFn };
}

const PARENT_TOPOLOGY = {
  id: TOPO_ID,
  name: "Parent topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  modified_by: null,
  revision: 3,
  canvas_data: null,
};

const VERSION_1 = {
  id: "v-1",
  topology_id: TOPO_ID,
  version_number: 1,
  name: "Parent topology",
  description: "first save",
  created_by: "u",
  author_name: "u",
  created_at: "2026-05-02T00:00:00Z",
  restored_from_id: null,
};

const VERSION_2 = {
  id: "v-2",
  topology_id: TOPO_ID,
  version_number: 2,
  name: "Parent topology",
  description: "second save",
  created_by: "u",
  author_name: "u",
  created_at: "2026-05-03T00:00:00Z",
  restored_from_id: null,
};

function baseHandlers() {
  return [
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: [VERSION_2, VERSION_1], total: 2, skip: 0, limit: 200 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
      HttpResponse.json({
        ...VERSION_1,
        canvas_data: { nodes: [deviceNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
      }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-2`, () =>
      HttpResponse.json({
        ...VERSION_2,
        canvas_data: { nodes: [deviceNode("v2-node", "d-v2")], edges: [], selectedEdgeLayer: "L2" },
      }),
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

async function openHistory() {
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  await screen.findByText("Version history");
}

async function clickView(label: string) {
  await screen.findByText(label);
  const row = screen.getByText(label).closest("div.px-4") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name: "View" }));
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
  hydrateAndLoadCanvasMock.mockReset();
  hydrateAndLoadCanvasMock.mockImplementation(
    (canvas: CanvasData, cb: (d: CanvasData) => void) => {
      cb(markHydrated(canvas));
      return Promise.resolve();
    },
  );
  toastError.mockClear();
});

afterEach(() => {
  vi.clearAllMocks();
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage parent-topology preview hydration (issue #627)", () => {
  it("previews a version through hydrateAndLoadCanvas: the ghosted canvas goes in, the hydrated canvas lands in the store", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await openHistory();
    await clickView("v1");

    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(1));
    const [ghosted] = hydrateAndLoadCanvasMock.mock.calls[0] as [CanvasData, unknown];
    expect(ghosted.nodes.map((n) => n.id)).toEqual(["v1-node"]);
    expect(
      ghosted.nodes.every((n) => (n.data as { isProposal?: boolean }).isProposal === true),
    ).toBe(true);

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v1-node"),
    );
    // The store holds the HYDRATED canvas (the mock's marker), not the raw
    // ghosted one handlePreviewVersion built.
    expect(
      useTopologyStore
        .getState()
        .nodes.every((n) => (n.data as { __hydrated?: boolean }).__hydrated === true),
    ).toBe(true);
    expect(screen.getByRole("button", { name: /Exit preview \(v1\)/ })).toBeInTheDocument();
  });

  it("discards a late hydration result once Exit preview has already run", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    // Let a first preview complete fully, so its Exit button is on screen
    // while a second preview's hydration is still pending.
    await openHistory();
    await clickView("v1");
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v1-node"),
    );
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });

    const pending = deferred();
    hydrateAndLoadCanvasMock.mockImplementationOnce(
      (canvas: CanvasData, cb: (d: CanvasData) => void) =>
        pending.promise.then(() => cb(markHydrated(canvas))),
    );
    await clickView("v2");
    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(2));

    // Exit while v2's hydration is still in flight. previewVersion still
    // names v1 (it is only flipped to v2 once v2's hydration resolves), so
    // the Exit button is the still-mounted v1 one.
    fireEvent.click(screen.getByRole("button", { name: /Exit preview \(v1\)/ }));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("n-live"),
    );
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();

    // Now let v2's hydration resolve. Its result, and the previewVersion
    // flip that would have followed it, must both be discarded: exit
    // already bumped the request token past it.
    await act(async () => {
      pending.resolveFn();
      await pending.promise;
    });
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("n-live");
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).not.toContain("v2-node");
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
  });

  it("two previews in quick succession: the first's late hydration is ignored, the second's canvas wins", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    const firstPending = deferred();
    hydrateAndLoadCanvasMock.mockImplementationOnce(
      (canvas: CanvasData, cb: (d: CanvasData) => void) =>
        firstPending.promise.then(() => cb(markHydrated(canvas))),
    );
    await openHistory();
    await clickView("v1");
    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(1));

    // Start a second preview before the first's hydration has resolved. Its
    // own hydration is left on the default (immediate) mock implementation,
    // so it resolves first even though it was requested second.
    await clickView("v2");
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v2-node"),
    );
    await screen.findByRole("button", { name: /Exit preview \(v2\)/ });

    // Now the first (superseded) preview's hydration finally resolves.
    await act(async () => {
      firstPending.resolveFn();
      await firstPending.promise;
    });

    // Its result must be ignored: the store still shows v2, and the preview
    // banner still names v2, not v1.
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v2-node");
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).not.toContain("v1-node");
    expect(screen.getByRole("button", { name: /Exit preview \(v2\)/ })).toBeInTheDocument();
  });

  it("a preview asked for while another is on screen keeps the canvas the first kept: Exit puts back the live canvas", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await openHistory();
    await clickView("v1");
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
    await clickView("v2");
    await screen.findByRole("button", { name: /Exit preview \(v2\)/ });
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v2-node"]);

    // Exit puts back the canvas from before the first preview, not the first
    // preview's own canvas (TOPO-UI-33).
    fireEvent.click(screen.getByRole("button", { name: /Exit preview \(v2\)/ }));
    await waitFor(() => expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument());
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
  });
});

function restoreHandler() {
  return http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
    HttpResponse.json({
      ...PARENT_TOPOLOGY,
      canvas_data: { nodes: [deviceNode("restored-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
    }),
  );
}

async function confirmRestoreOfV1() {
  await screen.findByText("v1");
  const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
  fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
  const restoreTitle = await screen.findByText("Restore version v1");
  const restoreDialog = restoreTitle.closest("dialog") as HTMLElement;
  fireEvent.click(within(restoreDialog).getByRole("button", { name: "Restore" }));
}

describe("TopologyEditorPage parent-topology restore hydration (issue #1653)", () => {
  it("a Restore loads its canvas through hydrateAndLoadCanvas: the restore answer goes in, the hydrated canvas lands", async () => {
    server.use(...baseHandlers(), restoreHandler());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await openHistory();
    await confirmRestoreOfV1();

    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(1));
    const [restored] = hydrateAndLoadCanvasMock.mock.calls[0] as [CanvasData, unknown];
    expect(restored.nodes.map((n) => n.id)).toEqual(["restored-node"]);
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["restored-node"]),
    );
    expect((useTopologyStore.getState().nodes[0].data as { __hydrated?: boolean }).__hydrated).toBe(true);
  });

  it("a Restore whose hydration resolves after a later preview writes nothing: the preview stays on screen", async () => {
    server.use(...baseHandlers(), restoreHandler());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    const restorePending = deferred();
    hydrateAndLoadCanvasMock.mockImplementationOnce(
      (canvas: CanvasData, cb: (d: CanvasData) => void) =>
        restorePending.promise.then(() => cb(markHydrated(canvas))),
    );
    await openHistory();
    await confirmRestoreOfV1();
    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(1));

    // A preview started while the restore's hydration is in flight takes the
    // newer request token, so its canvas lands.
    await clickView("v2");
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v2-node"]));
    await screen.findByRole("button", { name: /Exit preview \(v2\)/ });

    await act(async () => {
      restorePending.resolveFn();
      await restorePending.promise;
    });
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v2-node"]);
    expect(screen.getByRole("button", { name: /Exit preview \(v2\)/ })).toBeInTheDocument();
  });

  it("a preview whose hydration resolves after a Restore answered writes nothing: the restored canvas stays, no preview", async () => {
    server.use(...baseHandlers(), restoreHandler());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    const previewPending = deferred();
    hydrateAndLoadCanvasMock.mockImplementationOnce(
      (canvas: CanvasData, cb: (d: CanvasData) => void) =>
        previewPending.promise.then(() => cb(markHydrated(canvas))),
    );
    await openHistory();
    await clickView("v2");
    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(1));

    // The Restore answers while v2's hydration is in flight and takes a newer
    // request token, so its canvas lands ...
    await confirmRestoreOfV1();
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["restored-node"]));
    await waitFor(() => expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument());

    // ... and v2's late hydration is dropped.
    await act(async () => {
      previewPending.resolveFn();
      await previewPending.promise;
    });
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["restored-node"]);
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
  });

  it("a Restore whose hydration resolves after the editor unmounted writes nothing to the store", async () => {
    server.use(...baseHandlers(), restoreHandler());
    const view = await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    const restorePending = deferred();
    hydrateAndLoadCanvasMock.mockImplementationOnce(
      (canvas: CanvasData, cb: (d: CanvasData) => void) =>
        restorePending.promise.then(() => cb(markHydrated(canvas))),
    );
    await openHistory();
    await confirmRestoreOfV1();
    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(1));

    view.unmount();
    expect(useTopologyStore.getState().nodes).toEqual([]);
    await act(async () => {
      restorePending.resolveFn();
      await restorePending.promise;
    });
    expect(useTopologyStore.getState().nodes).toEqual([]);
  });
});

// Yesterday's review finding: a preview kept the canvas Exit puts back from the
// moment it was asked for, so a preview that never loaded (its version fetch
// failed, or the version had no canvas) left it behind with no preview on
// screen, the next preview reused it, and Exit dropped every edit made in
// between.
describe("TopologyEditorPage parent-topology preview that never loads", () => {
  it.each([
    ["the version fetch fails", () => http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-2`, () => new HttpResponse(null, { status: 500 })), "Failed to load version"],
    ["the version has no canvas", () => http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-2`, () => HttpResponse.json({ ...VERSION_2, canvas_data: null })), "Version has no canvas data"],
  ])("%s: an edit made after it survives the next preview's Exit", async (_label, failingVersion, message) => {
    server.use(failingVersion(), ...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await openHistory();
    await clickView("v2");
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(message));
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();

    // An edit made on the live canvas after the failed preview.
    act(() => {
      const state = useTopologyStore.getState();
      useTopologyStore.setState({ nodes: [...state.nodes, deviceNode("n-edit", "d-edit")] });
    });

    await clickView("v1");
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
    fireEvent.click(screen.getByRole("button", { name: /Exit preview \(v1\)/ }));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live", "n-edit"]),
    );
  });

  it("a preview exited before its late hydration lands keeps nothing: an edit made after the Exit survives the next preview's Exit", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await openHistory();
    await clickView("v1");
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });

    // v2 asked for while v1 shows, its hydration held; Exit before it lands.
    const pending = deferred();
    hydrateAndLoadCanvasMock.mockImplementationOnce(
      (canvas: CanvasData, cb: (d: CanvasData) => void) =>
        pending.promise.then(() => cb(markHydrated(canvas))),
    );
    await clickView("v2");
    await waitFor(() => expect(hydrateAndLoadCanvasMock).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: /Exit preview \(v1\)/ }));
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]));

    // v2 lands late and is dropped.
    await act(async () => {
      pending.resolveFn();
      await pending.promise;
    });
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);

    // An edit on the live canvas, then a fresh preview and its Exit.
    act(() => {
      const state = useTopologyStore.getState();
      useTopologyStore.setState({ nodes: [...state.nodes, deviceNode("n-edit", "d-edit")] });
    });
    await clickView("v1");
    fireEvent.click(await screen.findByRole("button", { name: /Exit preview \(v1\)/ }));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live", "n-edit"]),
    );
  });
});

// An edit made while a preview loads (its version fetch or its hydration still
// in flight, the canvas still the live one and still editable) belongs to the
// canvas Exit puts back: the preview keeps that canvas as it is when the
// version lands, not as it was at the click.
describe("TopologyEditorPage parent-topology preview: an edit made while it loads", () => {
  it.each([
    [
      "the version fetch",
      (held: Promise<void>) => {
        server.use(
          http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, async () => {
            await held;
            return HttpResponse.json({
              ...VERSION_1,
              canvas_data: { nodes: [deviceNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
            });
          }),
        );
      },
    ],
    [
      "the hydration",
      (held: Promise<void>) => {
        hydrateAndLoadCanvasMock.mockImplementationOnce(
          (canvas: CanvasData, cb: (d: CanvasData) => void) => held.then(() => cb(markHydrated(canvas))),
        );
      },
    ],
  ])("held in %s: the edit is on the canvas Exit puts back, and the selection at landing comes back with it", async (_label, hold) => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    const pending = deferred();
    hold(pending.promise);
    await openHistory();
    await clickView("v1");
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();

    // While v1 loads: a node added and selected on the live canvas.
    act(() => {
      const state = useTopologyStore.getState();
      useTopologyStore.setState({ nodes: [...state.nodes, { ...deviceNode("n-edit", "d-edit"), selected: true }] });
    });

    await act(async () => {
      pending.resolveFn();
      await pending.promise;
    });
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v1-node"]));

    fireEvent.click(screen.getByRole("button", { name: /Exit preview \(v1\)/ }));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live", "n-edit"]),
    );
    expect(useTopologyStore.getState().nodes.find((n) => n.id === "n-edit")?.selected).toBe(true);
  });
});
