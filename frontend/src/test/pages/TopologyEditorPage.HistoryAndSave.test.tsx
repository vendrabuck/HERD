import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, act, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

// Covers TopologyEditorPage.tsx surfaces not exercised by the other four
// TopologyEditor*.test.tsx files: save-as-template, version history
// preview/restore/diff/close, the pathfind path-status reconcile effect,
// isValidConnection's missing-node and topology-type-mismatch branches, the
// reserve modal's initialDynamicEntries prefill-on-mount behavior, and a
// handful of toolbar handlers (edge layer select, quick-connect toggle,
// description input, back navigation, MiniMap nodeColor).

// The plain `toast()` has its own spy, so a neutral toast turned into a
// success toast fails (issue #1659).
const { toastError, toastSuccess, toastPlain } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastPlain: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(
    (msg: string) => toastPlain(msg),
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
    MiniMap: (props: { nodeColor?: (node: { type?: string; data?: unknown }) => string }) => {
      // Exercise the MiniMap nodeColor callback directly, the way React Flow
      // itself would call it once per rendered node, for each node kind the
      // page's own nodeColor implementation branches on.
      props.nodeColor?.({ type: "dynamicPlaceholderNode" });
      props.nodeColor?.({ type: "networkElementNode" });
      props.nodeColor?.({ type: "deviceNode", data: { device: { topology_type: "CLOUD" } } });
      props.nodeColor?.({ type: "deviceNode", data: { device: { topology_type: "PHYSICAL" } } });
      return <div data-testid="rf-minimap" />;
    },
  };
});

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

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import { HYDRATION_TIMEOUT_MS } from "@/api/inventory";
import type { CanvasNodeData } from "@/types/topology.types";

// The real setTimeout, captured before any test fakes the timers (issue #1659).
const realSetTimeout = globalThis.setTimeout;

const TOPO_ID = "topo-hist-1";

function deviceNode(
  id: string,
  deviceId: string,
  topologyType: "PHYSICAL" | "CLOUD" = "PHYSICAL",
): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id: deviceId, name: deviceId, topology_type: topologyType, status: "AVAILABLE" },
      label: deviceId,
      topologyType,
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

const PARENT_TOPOLOGY = {
  id: TOPO_ID,
  name: "Parent topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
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
      HttpResponse.json({
        items: [{ id: "dt-1", name: "Ubuntu VM", template_type: "dynamic", icon: null }],
        total: 1,
        skip: 0,
        limit: 500,
      }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: [VERSION_2, VERSION_1], total: 2, skip: 0, limit: 200 }),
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

// The Save-as-Template modal's submit button also reads "Save", same as the
// toolbar's own Save button, so every query for it is scoped to the modal's
// own form via the Template name input's ancestor.
function templateForm(): HTMLElement {
  return screen.getByLabelText("Template name").closest("form") as HTMLElement;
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
  hydration.real = false;
  rfProps.current = null;
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage save as template", () => {
  it("submitting creates a template, closes the modal, and clears the name field", async () => {
    let postBody: Record<string, unknown> | null = null;
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/templates/from-topology/${TOPO_ID}`, async ({ request }) => {
        postBody = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ id: "tpl-1", name: "My template" });
      }),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    const nameInput = await screen.findByLabelText("Template name");
    fireEvent.change(nameInput, { target: { value: "My template" } });
    fireEvent.click(within(templateForm()).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(postBody).toEqual({ name: "My template" }));
    // The dialog element stays mounted (Modal calls the native .close()
    // rather than unmounting), so assert on its own open state, not on
    // whether the input is still findable in the DOM.
    await waitFor(() =>
      expect(screen.getByLabelText("Template name").closest("dialog")).not.toHaveAttribute("open"),
    );
  });

  it("a successful save toasts the template's name with a link to the topology templates page (issue #1328)", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/templates/from-topology/${TOPO_ID}`, () =>
        HttpResponse.json({ id: "tpl-1", name: "Spine pair" }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    fireEvent.change(await screen.findByLabelText("Template name"), {
      target: { value: "  Spine pair  " },
    });
    fireEvent.click(within(templateForm()).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledTimes(1));
    // It carries a link, so it stays 6 s rather than the 2 s default.
    expect(toastSuccess.mock.calls[0][1]).toEqual({ duration: 6000, className: "[overflow-wrap:anywhere]" });
    // The toast body is an element; render it where a router can resolve the
    // link and follow it, as a user would from the toast.
    const body = toastSuccess.mock.calls[0][0] as React.ReactElement;
    const toastView = render(
      <MemoryDataRouter initialEntries={["/topology/x"]}>
        <div data-testid="toast-body">{body}</div>
        <Routes>
          <Route path="/topology/x" element={null} />
          <Route path="/topology-templates" element={<div>topology templates page</div>} />
        </Routes>
      </MemoryDataRouter>,
    );
    const toastBody = within(toastView.getByTestId("toast-body"));
    expect(toastView.getByTestId("toast-body")).toHaveTextContent(
      'Template "\u2068Spine pair\u2069" saved. View topology templates',
    );
    const link = toastBody.getByRole("link", { name: "View topology templates" });
    expect(link).toHaveAttribute("href", "/topology-templates");
    fireEvent.click(link);
    expect(await toastView.findByText("topology templates page")).toBeInTheDocument();
  });

  it("the saved toast holds a name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/templates/from-topology/${TOPO_ID}`, () =>
        HttpResponse.json({ id: "tpl-1", name: "x" }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    fireEvent.change(await screen.findByLabelText("Template name"), {
      target: { value: "spine\u2069\u202E-1\u2029\u2067x" },
    });
    fireEvent.click(within(templateForm()).getByRole("button", { name: "Save" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledTimes(1));
    const toastView = render(
      <MemoryDataRouter initialEntries={["/topology/x"]}>
        <div data-testid="toast-body">{toastSuccess.mock.calls[0][0] as React.ReactElement}</div>
      </MemoryDataRouter>,
    );
    expect(toastView.getByTestId("toast-body").textContent).toBe(
      'Template "\u2068spine\u202E-1 \u2067x\u2069\u2069" saved. View topology templates',
    );
  });

  it("a failed submit shows the server's detail message and keeps the modal open", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/templates/from-topology/${TOPO_ID}`, () =>
        HttpResponse.json({ detail: "Name already in use" }, { status: 409 }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    const nameInput = await screen.findByLabelText("Template name");
    fireEvent.change(nameInput, { target: { value: "Dup" } });
    fireEvent.click(within(templateForm()).getByRole("button", { name: "Save" }));

    expect(await screen.findByText("Name already in use")).toBeInTheDocument();
    // The modal stayed open with the entered name intact.
    expect(screen.getByLabelText("Template name")).toHaveValue("Dup");
    // Issue #1328: a refusal stays inside the dialog; no success toast.
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("Cancel closes the modal and clears the name and error", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    const nameInput = await screen.findByLabelText("Template name");
    fireEvent.change(nameInput, { target: { value: "Draft name" } });
    fireEvent.click(within(templateForm()).getByRole("button", { name: "Cancel" }));

    await waitFor(() =>
      expect(screen.getByLabelText("Template name").closest("dialog")).not.toHaveAttribute("open"),
    );
    // Reopening shows a fresh blank field, proving state was cleared on cancel.
    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    expect(await screen.findByLabelText("Template name")).toHaveValue("");
  });
});

describe("TopologyEditorPage version history", () => {
  it("Preview loads a version's canvas as ghost nodes and Exit preview restores the live draft", async () => {
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({
          ...VERSION_1,
          canvas_data: {
            nodes: [deviceNode("v1-node", "d-v1")],
            edges: [],
            selectedEdgeLayer: "L2",
          },
        }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("v1-node"),
    );
    expect(
      useTopologyStore.getState().nodes.every((n) => (n.data as { isProposal?: boolean }).isProposal),
    ).toBe(true);
    expect(screen.getByRole("button", { name: /Exit preview \(v1\)/ })).toBeInTheDocument();
    // The description input is disabled while previewing.
    expect(screen.getByLabelText("Version description")).toBeDisabled();

    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));

    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("n-live"),
    );
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
  });

  it("Preview shows an error toast when the version has no canvas data", async () => {
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({ ...VERSION_1, canvas_data: null }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Version has no canvas data"));
    // No preview state was entered.
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
  });

  it("Preview shows an error toast when the version fetch fails", async () => {
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Failed to load version"));
  });

  it("Compare opens the diff dialog for two selected versions, and Close clears it", async () => {
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/diff`, () =>
        HttpResponse.json({
          version_a: "v-1",
          version_b: "v-2",
          nodes_added: [],
          nodes_removed: [],
          nodes_modified: [],
          edges_added: [],
          edges_removed: [],
          edges_modified: [],
        }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    fireEvent.click(screen.getByLabelText("Select version 1"));
    fireEvent.click(screen.getByLabelText("Select version 2"));
    fireEvent.click(screen.getByRole("button", { name: "Compare" }));

    const diffHeading = await screen.findByRole("heading", { name: "Diff v1 to v2" });
    expect(diffHeading).toBeInTheDocument();

    const diffDialog = diffHeading.closest("dialog") as HTMLElement;
    fireEvent.click(within(diffDialog).getByRole("button", { name: "Close dialog" }));
    await waitFor(() =>
      expect(screen.queryByRole("heading", { name: "Diff v1 to v2" })).not.toBeInTheDocument(),
    );
  });

  it("Restore succeeds: loads the returned canvas, shows a success toast, and clears the restore target", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({
          ...PARENT_TOPOLOGY,
          canvas_data: {
            nodes: [deviceNode("restored-node", "d-restored")],
            edges: [],
            selectedEdgeLayer: "L2",
          },
        }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));

    const restoreTitle = await screen.findByText("Restore version v1");
    const restoreDialog = restoreTitle.closest("dialog") as HTMLElement;
    fireEvent.click(within(restoreDialog).getByRole("button", { name: "Restore" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("restored-node"),
    );
    expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
  });

  it("Restore blocked by active reservations (409) surfaces the blocking list instead of restoring", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json(
          { detail: { reservations: [{ id: "res-x", status: "ACTIVE" }] } },
          { status: 409 },
        ),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    const restoreTitle1 = await screen.findByText("Restore version v1");
    const restoreDialog1 = restoreTitle1.closest("dialog") as HTMLElement;
    fireEvent.click(within(restoreDialog1).getByRole("button", { name: "Restore" }));

    expect(await screen.findByText(/Restore blocked by active reservations/)).toBeInTheDocument();
    expect(screen.getByText(/res-x \(ACTIVE\)/)).toBeInTheDocument();
    // The dialog is still open; the canvas was not touched.
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
  });

  it("a non-409 restore failure shows a generic error toast", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({}, { status: 500 }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    const restoreTitle2 = await screen.findByText("Restore version v1");
    const restoreDialog2 = restoreTitle2.closest("dialog") as HTMLElement;
    fireEvent.click(within(restoreDialog2).getByRole("button", { name: "Restore" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Restore failed"));
  });

  it("closing the restore dialog clears the blocking-reservations list", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json(
          { detail: { reservations: [{ id: "res-x", status: "ACTIVE" }] } },
          { status: 409 },
        ),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    const restoreTitle3 = await screen.findByText("Restore version v1");
    const restoreDialog3 = restoreTitle3.closest("dialog") as HTMLElement;
    fireEvent.click(within(restoreDialog3).getByRole("button", { name: "Restore" }));
    await screen.findByText(/Restore blocked by active reservations/);

    fireEvent.click(within(restoreDialog3).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument());

    // Reopening a restore target shows a clean dialog, no stale blocking list.
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    expect(await screen.findByText("Restore version v1")).toBeInTheDocument();
    expect(screen.queryByText(/Restore blocked by active reservations/)).not.toBeInTheDocument();
  });

  it("History toggles closed when clicked a second time", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    expect(await screen.findByLabelText("Version history panel")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await waitFor(() =>
      expect(screen.queryByLabelText("Version history panel")).not.toBeInTheDocument(),
    );
  });

  it("the panel's own close button also closes it, distinct from the History toggle", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    expect(await screen.findByLabelText("Version history panel")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Close history panel" }));
    await waitFor(() =>
      expect(screen.queryByLabelText("Version history panel")).not.toBeInTheDocument(),
    );
  });
});

// Issue #1659: every canvas the editor puts on screen waits on the inventory
// batch, and nothing else on the path sets a timeout.
describe("TopologyEditorPage version Preview when the inventory batch never answers (issue #1659)", () => {
  it("the preview lands with the version's stored data once HYDRATION_TIMEOUT_MS passes, not before", async () => {
    let batchRequests = 0;
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({
          ...VERSION_1,
          canvas_data: { nodes: [deviceNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
      http.post("/api/inventory/devices/batch", () => {
        batchRequests += 1;
        return new Promise<never>(() => {});
      }),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const v1Row = (await screen.findByText("v1")).closest("div.px-4") as HTMLElement;

    hydration.real = true;
    // Only setTimeout and clearTimeout are faked, and the clock moves only when
    // the test moves it, so nothing but the bound can end the wait.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));
      for (let i = 0; i < 500 && batchRequests === 0; i++) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
          await new Promise((resolve) => realSetTimeout(resolve, 0));
        });
      }
      expect(batchRequests).toBe(1);
      await act(() => vi.advanceTimersByTimeAsync(HYDRATION_TIMEOUT_MS - 1));
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
      expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(1));
      // TanStack Query notifies on a zero-delay timer, also fake here.
      await act(() => vi.advanceTimersByTimeAsync(50));
    } finally {
      vi.useRealTimers();
    }

    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v1-node"]));
    const node = useTopologyStore.getState().nodes[0];
    expect(node.data).toMatchObject({ label: "d-v1", isProposal: true });
    expect(screen.getByRole("button", { name: /Exit preview \(v1\)/ })).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]));
  });
});

// Issue #1659: Cancel closes the Restore dialog, but the restore already sent
// carries on (TOPO-UI-11). Its outcome belongs to the dialog it was confirmed
// in: once that dialog is gone, a refusal is a toast and a success closes
// nothing opened since.
describe("TopologyEditorPage a Restore that settles after its dialog closed (issue #1659)", () => {
  const RESTORED_CANVAS = { nodes: [deviceNode("restored-node", "d-restored")], edges: [], selectedEdgeLayer: "L2" };
  const REFUSAL = "Restore of v1 refused: the topology is in use by 1 active reservation";
  let restores = 0;
  let answer: () => void = () => {};

  // The restore of v1 waits until `answer` and then succeeds, or refuses with
  // a 409 that lists one live reservation.
  function holdRestore(outcome: "success" | "refused") {
    restores = 0;
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, async () => {
        restores += 1;
        await held;
        return outcome === "success"
          ? HttpResponse.json({ ...PARENT_TOPOLOGY, canvas_data: RESTORED_CANVAS })
          : HttpResponse.json({ detail: { reservations: [{ id: "res-x", status: "ACTIVE" }] } }, { status: 409 });
      }),
    );
  }

  function row(label: "v1" | "v2"): HTMLElement {
    return screen.getByText(label).closest("div.px-4") as HTMLElement;
  }

  async function openDialog(label: "v1" | "v2"): Promise<HTMLElement> {
    fireEvent.click(within(row(label)).getByRole("button", { name: "Restore" }));
    return (await screen.findByText(`Restore version ${label}`)).closest("dialog") as HTMLElement;
  }

  // Confirms the restore of v1, then cancels its dialog while the restore is
  // still waiting for its answer.
  async function confirmThenCancel() {
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const dialog = await openDialog("v1");
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(restores).toBe(1));
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument());
  }

  async function settle() {
    await act(async () => {
      answer();
    });
    await waitFor(() => expect(within(row("v1")).getByRole("button", { name: "Restore" })).toBeEnabled());
  }

  it("a refusal with no dialog open is one toast naming the version and the reservation count", async () => {
    holdRestore("refused");
    await confirmThenCancel();
    await act(async () => {
      answer();
    });
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(REFUSAL));
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
    expect(restores).toBe(1);
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);

    // The next dialog is clean and offers Restore.
    const next = await openDialog("v1");
    expect(within(next).queryByText(/Restore blocked by active reservations/)).not.toBeInTheDocument();
    await waitFor(() => expect(within(next).getByRole("button", { name: "Restore" })).toBeEnabled());
  });

  it("a refusal with the dialog opened again for the same version is a toast too, and that dialog lists nothing it was not refused", async () => {
    holdRestore("refused");
    await confirmThenCancel();
    const reopened = await openDialog("v1");
    expect(within(reopened).getByRole("button", { name: "Restoring..." })).toBeDisabled();
    await act(async () => {
      answer();
    });
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(REFUSAL));
    expect(toastError).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(within(reopened).getByRole("button", { name: "Restore" })).toBeEnabled());
    expect(within(reopened).queryByText(/Restore blocked by active reservations/)).not.toBeInTheDocument();
    expect(screen.getByText("Restore version v1")).toBeInTheDocument();
  });

  it("a refusal with a dialog open for another version is a toast, and that dialog stays as it was", async () => {
    holdRestore("refused");
    await confirmThenCancel();
    const other = await openDialog("v2");
    await act(async () => {
      answer();
    });
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(REFUSAL));
    await waitFor(() => expect(within(other).getByRole("button", { name: "Restore" })).toBeEnabled());
    expect(within(other).queryByText(/Restore blocked by active reservations/)).not.toBeInTheDocument();
    expect(screen.getByText("Restore version v2")).toBeInTheDocument();
  });

  it("a success with a dialog open for another version leaves that dialog open, now offering Restore", async () => {
    holdRestore("success");
    await confirmThenCancel();
    const other = await openDialog("v2");
    expect(within(other).getByRole("button", { name: "Restoring..." })).toBeDisabled();
    await settle();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    await waitFor(() =>
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["restored-node"]),
    );
    expect(screen.getByText("Restore version v2")).toBeInTheDocument();
    // The restore's end renders after its toast.
    await waitFor(() => expect(within(other).getByRole("button", { name: "Restore" })).toBeEnabled());
    expect(screen.getByText("Restore version v2")).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a success with the dialog opened again for the same version leaves that dialog open, now offering Restore", async () => {
    holdRestore("success");
    await confirmThenCancel();
    const reopened = await openDialog("v1");
    await settle();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["restored-node"]);
    // The restore's end renders after its toast.
    await waitFor(() => expect(within(reopened).getByRole("button", { name: "Restore" })).toBeEnabled());
    expect(screen.getByText("Restore version v1")).toBeInTheDocument();
  });

  it("a success with no dialog open restores and toasts, and opens no dialog", async () => {
    holdRestore("success");
    await confirmThenCancel();
    await settle();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["restored-node"]);
    expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a refusal in the dialog it was confirmed in lists the reservations there and shows no toast", async () => {
    holdRestore("refused");
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const dialog = await openDialog("v1");
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(restores).toBe(1));
    await act(async () => {
      answer();
    });
    expect(await within(dialog).findByText(/Restore blocked by active reservations/)).toBeInTheDocument();
    expect(within(dialog).getByText(/res-x \(ACTIVE\)/)).toBeInTheDocument();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a refusal that answers after the editor unmounted, with its dialog still open, is one toast", async () => {
    holdRestore("refused");
    const view = await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const dialog = await openDialog("v1");
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(restores).toBe(1));
    view.unmount();
    await act(async () => {
      answer();
    });
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(REFUSAL));
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(restores).toBe(1);
  });
});

// Issue #1659: a restore answer with no canvas loads nothing, so it ends
// nothing: a preview showing stays, with the canvas kept for its Exit.
describe("TopologyEditorPage a Restore whose answer carries no canvas (issue #1659)", () => {
  it("keeps the preview on screen and its Exit puts back the live canvas, and the toast says nothing was loaded", async () => {
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({
          ...VERSION_1,
          canvas_data: { nodes: [deviceNode("v1-node", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
        }),
      ),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-2/restore`, () =>
        HttpResponse.json({ ...PARENT_TOPOLOGY, canvas_data: null }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "View" }));
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });

    const v2Row = screen.getByText("v2").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v2Row).getByRole("button", { name: "Restore" }));
    const dialog = (await screen.findByText("Restore version v2")).closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));

    await waitFor(() =>
      expect(toastPlain).toHaveBeenCalledWith("Restored v2, which has no canvas; the canvas on screen was not changed"),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(screen.queryByText("Restore version v2")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Exit preview \(v1\)/ })).toBeInTheDocument();
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v1-node"]);

    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await waitFor(() => expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]));
  });
});

describe("TopologyEditorPage Save-as-Template X close", () => {
  it("the Save-as-Template modal's own X close button clears the name and error, same as Cancel", async () => {
    server.use(
      ...baseHandlers(),
      http.post(`/api/cabling/templates/from-topology/${TOPO_ID}`, () =>
        HttpResponse.json({ detail: "Name already in use" }, { status: 409 }),
      ),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    const nameInput = await screen.findByLabelText("Template name");
    fireEvent.change(nameInput, { target: { value: "Dup" } });
    fireEvent.click(within(templateForm()).getByRole("button", { name: "Save" }));
    await screen.findByText("Name already in use");

    const templateDialog = nameInput.closest("dialog") as HTMLDialogElement;
    fireEvent.click(within(templateDialog).getByRole("button", { name: "Close dialog" }));

    await waitFor(() => expect(templateDialog.open).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Save as Template" }));
    expect(await screen.findByLabelText("Template name")).toHaveValue("");
    expect(screen.queryByText("Name already in use")).not.toBeInTheDocument();
  });
});

describe("TopologyEditorPage toolbar handlers and misc branches", () => {
  it("Back navigates to the topology list", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([]);

    fireEvent.click(screen.getByRole("button", { name: "Back" }));

    expect(await screen.findByText("topology list page")).toBeInTheDocument();
  });

  it("clicking an edge layer button updates selectedEdgeLayer and its pressed state", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([]);

    const l1Button = screen.getByRole("button", { name: /^L1:/ });
    fireEvent.click(l1Button);

    expect(l1Button).toHaveAttribute("aria-pressed", "true");
    expect(useTopologyStore.getState().selectedEdgeLayer).toBe("L1");
  });

  it("Quick connect toggles aria-pressed", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([]);

    const button = screen.getByRole("button", { name: "Quick connect" });
    expect(button).toHaveAttribute("aria-pressed", "false");
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-pressed", "true");
  });

  it("description input updates on change and clears after a successful save", async () => {
    server.use(
      ...baseHandlers(),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(PARENT_TOPOLOGY)),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    const input = screen.getByLabelText("Version description");
    fireEvent.change(input, { target: { value: "a change" } });
    expect(input).toHaveValue("a change");

    // The toolbar's own Save button (not the Save-as-Template modal's, which
    // is not open here) is the only "Save" button on screen at this point.
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
    // The description is cleared before the toast, but renders after it.
    await waitFor(() => expect(input).toHaveValue(""));
  });

  it("Clear canvas confirm empties the store and cancel leaves it untouched", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: "Clear canvas" }));
    expect(await screen.findByText("Clear canvas?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(useTopologyStore.getState().nodes).toHaveLength(1);

    fireEvent.click(screen.getByRole("button", { name: "Clear canvas" }));
    fireEvent.click(screen.getByRole("button", { name: "Clear" }));
    expect(useTopologyStore.getState().nodes).toHaveLength(0);
  });

  it("reserve modal prefills initialDynamicEntries from the canvas placeholders present at the moment it is opened", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([placeholderNode("n-ph", "dt-1", 2)]);

    fireEvent.click(screen.getByRole("button", { name: /Reserve Topology/ }));
    expect(await screen.findByLabelText("Instance count 1")).toHaveValue(2);

    // The reserve modal is conditionally MOUNTED ({showReserveModal && <...>}),
    // not conditionally shown via an `open` prop: closing it unmounts the
    // component entirely, and CreateReservationModal's dynamicEntries state is
    // seeded from initialDynamicEntries through a lazy useState initializer,
    // which runs once per mount. So a second placeholder added after closing
    // is picked up the next time the modal is opened, because that open is a
    // fresh mount with the current dynamicPrefill, not a stale one.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    act(() => {
      useTopologyStore.setState((s) => ({
        nodes: [...s.nodes, placeholderNode("n-ph-2", "dt-2", 5)],
      }));
    });

    fireEvent.click(screen.getByRole("button", { name: /Reserve Topology/ }));
    expect(await screen.findByLabelText("Instance count 1")).toHaveValue(2);
    expect(screen.getByLabelText("Instance count 2")).toHaveValue(5);
  });
});

describe("TopologyEditorPage reservation prefill from stored placeholders (issue #1784)", () => {
  it("leaves out a placeholder whose template id is not text or whose count is not a number", async () => {
    server.use(...baseHandlers());
    const odd = (id: string, data: unknown) =>
      ({ id, type: "dynamicPlaceholderNode", position: { x: 0, y: 0 }, data }) as unknown as Node<CanvasNodeData>;
    await renderPageWithCanvas([
      placeholderNode("n-ph", "dt-1", 2),
      odd("n-id-number", { templateId: 7, templateName: "A", count: 3 }),
      odd("n-id-null", { templateId: null, templateName: "B", count: 3 }),
      odd("n-count-text", { templateId: "dt-2", templateName: "C", count: "3" }),
      odd("n-count-null", { templateId: "dt-3", templateName: "D", count: null }),
      odd("n-no-data", null),
    ]);

    fireEvent.click(screen.getByRole("button", { name: /Reserve Topology/ }));
    expect(await screen.findByLabelText("Instance count 1")).toHaveValue(2);
    expect(screen.queryByLabelText("Instance count 2")).toBeNull();
  });

  // JSON cannot carry NaN or an infinity, but the store can hold one written by
  // code; the prefill takes only a finite count.
  it("leaves out a placeholder whose count is NaN or an infinity", async () => {
    server.use(...baseHandlers());
    const odd = (id: string, count: number) =>
      ({
        id,
        type: "dynamicPlaceholderNode",
        position: { x: 0, y: 0 },
        data: { templateId: `dt-${id}`, templateName: id, count },
      }) as unknown as Node<CanvasNodeData>;
    await renderPageWithCanvas([
      placeholderNode("n-ph", "dt-1", 2),
      odd("n-nan", Number.NaN),
      odd("n-inf", Number.POSITIVE_INFINITY),
      odd("n-neg-inf", Number.NEGATIVE_INFINITY),
    ]);

    fireEvent.click(screen.getByRole("button", { name: /Reserve Topology/ }));
    expect(await screen.findByLabelText("Instance count 1")).toHaveValue(2);
    expect(screen.queryByLabelText("Instance count 2")).toBeNull();
  });
});

describe("TopologyEditorPage isValidConnection branches", () => {
  it("returns false with no toast when either endpoint node is missing", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    const isValidConnection = rfProps.current?.isValidConnection as (c: {
      source: string;
      target: string;
    }) => boolean;

    expect(isValidConnection({ source: "n-dev", target: "does-not-exist" })).toBe(false);
    expect(isValidConnection({ source: "does-not-exist", target: "n-dev" })).toBe(false);
    // The missing-node guard returns false silently: no toast is the
    // behavior under test here (it is distinct from the mismatch and
    // dynamic-placeholder guards, which do toast).
    expect(toastError).not.toHaveBeenCalled();
  });

  it("refuses connecting two devices of different topology types with the exact toast text", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([
      deviceNode("n-phys", "d-phys", "PHYSICAL"),
      deviceNode("n-cloud", "d-cloud", "CLOUD"),
    ]);

    const isValidConnection = rfProps.current?.isValidConnection as (c: {
      source: string;
      target: string;
    }) => boolean;

    expect(isValidConnection({ source: "n-phys", target: "n-cloud" })).toBe(false);
    expect(toastError).toHaveBeenCalledWith(
      "Cannot connect PHYSICAL and CLOUD devices: topology types must match",
      { id: "topology-mismatch" },
    );
  });

  it("accepts connecting two devices of the same topology type", async () => {
    server.use(...baseHandlers());
    await renderPageWithCanvas([
      deviceNode("n-a", "d-a", "PHYSICAL"),
      deviceNode("n-b", "d-b", "PHYSICAL"),
    ]);

    const isValidConnection = rfProps.current?.isValidConnection as (c: {
      source: string;
      target: string;
    }) => boolean;

    expect(isValidConnection({ source: "n-a", target: "n-b" })).toBe(true);
    expect(toastError).not.toHaveBeenCalled();
  });
});

describe("TopologyEditorPage pathfind path-status reconcile", () => {
  it("reconciles pathValid and hopCount from a pathfind response onto matching edges", async () => {
    server.use(
      ...baseHandlers(),
      http.post("/api/cabling/pathfind/batch", () =>
        HttpResponse.json({
          results: [{ reachable: true, hop_count: 3, paths: [] }],
        }),
      ),
    );
    await renderPageWithCanvas([
      deviceNode("n-src", "d-src"),
      deviceNode("n-tgt", "d-tgt"),
    ]);
    act(() => {
      useTopologyStore.setState({
        nodes: useTopologyStore.getState().nodes,
        edges: [
          {
            id: "e1",
            source: "n-src",
            target: "n-tgt",
            type: "layerEdge",
            data: { layer: "L1", pathValid: null },
          },
        ],
      });
    });

    await waitFor(() => {
      const edge = useTopologyStore.getState().edges.find((e) => e.id === "e1");
      expect(edge?.data?.pathValid).toBe(true);
      expect(edge?.data?.pathHopCount).toBe(3);
    });
  });
});
