import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, act, within } from "@testing-library/react";
import { focusManager, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route, useLocation } from "react-router-dom";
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
import { useAuthStore } from "@/stores/authStore";
import { HYDRATION_TIMEOUT_MS } from "@/api/inventory";
import type { CanvasNodeData } from "@/types/topology.types";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { lostTopologyAnswers } from "../lostTopologyAnswers";
import { toastText } from "../toastText";
import {
  KEEP_EDITING_LABEL,
  OVERWRITE_LABEL,
  RELOAD_LABEL,
  SAVE_REFUSED_AFTER_LANDING_TEXT,
  SAVE_UNCONFIRMED_TEXT,
  TOPOLOGY_CHANGED_TEXT,
  TOPOLOGY_CHANGED_TITLE,
  restoreAnswerLostText,
  restoreNotTakenText,
} from "@/lib/topologySaveConflict";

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
          <Route path="/reservations" element={<ReservationsProbe />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

// Where Open reservation lands: shows the reservation the navigation asks to open.
function ReservationsProbe() {
  const state = useLocation().state as { openReservation?: { id: string } } | null;
  return <div>reservations page opening {state?.openReservation?.id ?? "nothing"}</div>;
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
      useTopologyStore.getState().nodes.every((n) => (n.data as { isPreview?: boolean }).isPreview),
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
    expect(screen.getByText("another user's reservation, ACTIVE")).toBeInTheDocument();
    // The dialog is still open; the canvas was not touched.
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
  });

  it("a refusal with no text of its own (a 4xx before the write) shows the fallback and reads nothing again", async () => {
    let reads = 0;
    server.use(
      ...baseHandlers(),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () => {
        reads += 1;
        return HttpResponse.json({ ...VERSION_1, canvas_data: null });
      }),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({}, { status: 422 }),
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
    expect(reads).toBe(0);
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
    expect(node.data).toMatchObject({ label: "d-v1", isPreview: true });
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
    expect(within(dialog).getByText("another user's reservation, ACTIVE")).toBeInTheDocument();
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

describe("TopologyEditorPage first booking (newcomer path)", () => {
  it("opens the reserve form with a filled window, and after Create offers Open reservation in a toast that stays", async () => {
    const created = { id: "res-created-1", device_ids: ["d-1"], status: "PENDING" };
    let body: Record<string, unknown> | null = null;
    server.use(
      // The device is saved, so Reserve Topology has nothing to ask (TOPO-UI-9).
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json({ ...PARENT_TOPOLOGY, canvas_data: { nodes: [deviceNode("n-dev", "d-1")], edges: [] } }),
      ),
      ...baseHandlers(),
      http.post("/api/reservations/", async ({ request }) => {
        body = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json(created);
      }),
    );
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);

    fireEvent.click(screen.getByRole("button", { name: /Reserve Topology/ }));
    const start = (await screen.findByLabelText("Start time")) as HTMLInputElement;
    expect(start.value).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/);
    expect((screen.getByLabelText("End time") as HTMLInputElement).value).toMatch(
      /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/,
    );
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledTimes(1));
    expect(body).toMatchObject({ device_ids: ["d-1"], topology_id: TOPO_ID });
    const [render_, options] = toastSuccess.mock.calls[0] as [
      (t: { id: string }) => React.ReactElement,
      { id: string; duration: number },
    ];
    expect(options).toEqual({ id: "reservation-created", duration: Infinity });
    const toastView = render(render_({ id: "t-1" }));
    expect(toastView.getByText("Reservation created")).toBeInTheDocument();
    fireEvent.click(toastView.getByRole("button", { name: "Open reservation" }));
    expect(
      await screen.findByText("reservations page opening res-created-1"),
    ).toBeInTheDocument();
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

// Issue #1813 (TOPO-UI-11): a version Restore that got no usable answer may have
// been stored. The editor reads the topology and the version again and says what
// is stored; the next Save names the revision the canvas on screen was read at
// (TOPO-UI-37), so cabling refuses it if the stored topology moved on.
describe("TopologyEditorPage a Restore with no usable answer (issue #1813)", () => {
  const V1_CANVAS = {
    nodes: [deviceNode("v1-node", "d-v1")],
    edges: [],
    selectedEdgeLayer: "L2",
  };

  // `stored` is what GET answers; `restoreStores` says whether the restore wrote
  // before its answer was lost; `rereadFails` makes every read after the
  // restore fail; `puts` records each Save's body.
  function lostAnswerHandlers(
    lost: () => Response,
    { restoreStores, rereadFails = false }: { restoreStores: boolean; rereadFails?: boolean },
  ) {
    // The canvas stored before the restore: not v1's, so only a stored restore
    // makes the two read the same.
    const before = { nodes: [deviceNode("stored-node", "d-stored")], edges: [], selectedEdgeLayer: "L2" };
    const state = {
      stored: { ...PARENT_TOPOLOGY, canvas_data: before } as Record<string, unknown>,
      restored: false,
    };
    const puts: Array<Record<string, unknown>> = [];
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        state.restored && rereadFails
          ? HttpResponse.json({ detail: "boom" }, { status: 500 })
          : HttpResponse.json(state.stored),
      ),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        state.restored && rereadFails
          ? HttpResponse.error()
          : HttpResponse.json({ ...VERSION_1, canvas_data: V1_CANVAS }),
      ),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
        state.restored = true;
        if (restoreStores) state.stored = { ...PARENT_TOPOLOGY, revision: 4, canvas_data: V1_CANVAS };
        return lost();
      }),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        puts.push(body);
        return HttpResponse.json({ ...PARENT_TOPOLOGY, revision: 9, canvas_data: body.canvas_data });
      }),
      ...baseHandlers(),
    );
    return { puts };
  }

  async function confirmRestoreOfV1() {
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    const title = await screen.findByText("Restore version v1");
    const dialog = title.closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    return dialog;
  }

  // The not-stored toast is an error toast that stays until dismissed (issue
  // #1887, CONVENTIONS, Toasts): every error toast's text and options.
  async function expectNotTakenToastUntilDismissed() {
    await waitFor(() =>
      expect(toastError.mock.calls.map(([m, o]) => [toastText(m), o])).toEqual([
        [restoreNotTakenText(1), { duration: Infinity }],
      ]),
    );
  }

  async function saveAndReadExpectedRevision(puts: Array<Record<string, unknown>>) {
    const before = puts.length;
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(before + 1));
    return puts[before].expected_revision;
  }

  // The revision differs from the stored 4, so an answer read by mistake shows.
  const LOST = lostTopologyAnswers({ ...PARENT_TOPOLOGY, revision: 6, canvas_data: V1_CANVAS });

  it.each(LOST)(
    "after %s, a stored restore goes on screen as a success would, and the next Save names its revision",
    async (_name, lost) => {
      const { puts } = lostAnswerHandlers(lost, { restoreStores: true });
      await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

      await confirmRestoreOfV1();

      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
      await waitFor(() =>
        expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v1-node"]),
      );
      expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
      expect(toastError).not.toHaveBeenCalled();
      expect(await saveAndReadExpectedRevision(puts)).toBe(4);
    },
  );

  it.each(LOST)(
    "after %s, a restore that was not stored says so, keeps the canvas, and the next Save names the revision read before",
    async (_name, lost) => {
      const { puts } = lostAnswerHandlers(lost, { restoreStores: false });
      await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

      const dialog = await confirmRestoreOfV1();

      await expectNotTakenToastUntilDismissed();
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
      expect(toastSuccess).not.toHaveBeenCalled();
      // The dialog stays, as after a refusal, and offers Restore again.
      expect(within(dialog).getByRole("button", { name: "Restore" })).toBeEnabled();
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      expect(await saveAndReadExpectedRevision(puts)).toBe(3);
    },
  );

  it("until the reads after a lost answer are done, the dialog reads Restoring... and sends no second restore", async () => {
    let restores = 0;
    let releaseRead: () => void = () => {};
    const readHeld = new Promise<void>((resolve) => {
      releaseRead = resolve;
    });
    let restored = false;
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, async () => {
        if (restored) await readHeld;
        return HttpResponse.json(PARENT_TOPOLOGY);
      }),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({ ...VERSION_1, canvas_data: V1_CANVAS }),
      ),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
        restores += 1;
        restored = true;
        return HttpResponse.error();
      }),
      ...baseHandlers(),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    const dialog = await confirmRestoreOfV1();
    await waitFor(() => expect(restores).toBe(1));
    const busy = await within(dialog).findByRole("button", { name: "Restoring..." });
    expect(busy).toBeDisabled();
    fireEvent.click(busy);
    releaseRead();
    await expectNotTakenToastUntilDismissed();
    expect(restores).toBe(1);
    expect(within(dialog).getByRole("button", { name: "Restore" })).toBeEnabled();
  });

  it("when the reads after a lost answer fail too, it says the restore may have happened, until dismissed, and keeps the canvas", async () => {
    const { puts } = lostAnswerHandlers(() => HttpResponse.error(), {
      restoreStores: true,
      rereadFails: true,
    });
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await confirmRestoreOfV1();

    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    const [message, options] = toastError.mock.calls[0];
    expect(toastText(message)).toBe(restoreAnswerLostText(1));
    expect(options).toEqual({ duration: Infinity });
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
    expect(toastSuccess).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    // The Save names the revision the screen was read at, so cabling refuses it
    // when the restore did happen (TOPO-EDIT-7).
    expect(await saveAndReadExpectedRevision(puts)).toBe(3);
  });

  it("when the topology read again is no topology, it says the restore may have happened", async () => {
    lostAnswerHandlers(() => HttpResponse.error(), { restoreStores: true });
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    server.use(http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(null)));

    await confirmRestoreOfV1();

    await waitFor(() =>
      expect(toastError.mock.calls.map(([m]) => toastText(m))).toEqual([restoreAnswerLostText(1)]),
    );
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
    // The answer that is no topology stays out of the page.
    expect(screen.queryByText("Loading topology...")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("a read of the topology already out when the restore is sent does not judge it", async () => {
    let releaseEarly: () => void = () => {};
    const early = new Promise<void>((resolve) => {
      releaseEarly = resolve;
    });
    const { puts } = lostAnswerHandlers(() => HttpResponse.error(), { restoreStores: true });
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    let earlyReads = 0;
    server.use(
      http.get(
        `/api/cabling/topologies/${TOPO_ID}`,
        async () => {
          earlyReads += 1;
          await early;
          return HttpResponse.json({ ...PARENT_TOPOLOGY, canvas_data: { nodes: [], edges: [] } });
        },
        { once: true },
      ),
    );
    act(() => focusManager.setFocused(false));
    act(() => focusManager.setFocused(true));
    try {
      await waitFor(() => expect(earlyReads).toBe(1));
      await confirmRestoreOfV1();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
      expect(toastError).not.toHaveBeenCalled();
      // Nor does it take the place of the topology read again: the page stays clean.
      useAuthStore.setState({ isAuthenticated: true } as never);
      releaseEarly();
      await act(() => new Promise((resolve) => realSetTimeout(resolve, 50)));
      const leaving = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(leaving);
      expect(leaving.defaultPrevented).toBe(false);
      expect(await saveAndReadExpectedRevision(puts)).toBe(4);
    } finally {
      releaseEarly();
      focusManager.setFocused(undefined);
      useAuthStore.setState({ isAuthenticated: false } as never);
    }
  });

  it("a restore found stored reads clean from the topology that was read, not only once it is read once more", async () => {
    lostAnswerHandlers(() => HttpResponse.error(), { restoreStores: true });
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    let release: () => void = () => {};
    const later = new Promise<void>((resolve) => {
      release = resolve;
    });
    const stored = { ...PARENT_TOPOLOGY, revision: 4, canvas_data: V1_CANVAS };
    let reads = 0;
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, async () => {
        reads += 1;
        if (reads > 1) await later;
        return HttpResponse.json(stored);
      }),
    );
    useAuthStore.setState({ isAuthenticated: true } as never);
    try {
      await confirmRestoreOfV1();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
      await waitFor(() => expect(reads).toBe(2));
      const leaving = new Event("beforeunload", { cancelable: true });
      window.dispatchEvent(leaving);
      expect(leaving.defaultPrevented).toBe(false);
    } finally {
      release();
      useAuthStore.setState({ isAuthenticated: false } as never);
    }
  });

  it("a Restore answered 200 sets what the next Save names to the answer's revision", async () => {
    const puts: Array<Record<string, unknown>> = [];
    server.use(
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({ ...PARENT_TOPOLOGY, revision: 7, canvas_data: V1_CANVAS }),
      ),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        puts.push(body);
        return HttpResponse.json({ ...PARENT_TOPOLOGY, revision: 8, canvas_data: body.canvas_data });
      }),
      ...baseHandlers(),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    await confirmRestoreOfV1();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    expect(await saveAndReadExpectedRevision(puts)).toBe(7);
  });

  it("a Save answered after a Restore landed leaves what the next Save names at the restore's revision", async () => {
    // Cabling took the Save first (revision 5), then the restore (revision 7),
    // and the Save's answer arrives after the restored canvas is on screen.
    let releaseSave: () => void = () => {};
    const saveHeld = new Promise<void>((resolve) => {
      releaseSave = resolve;
    });
    const puts: Array<Record<string, unknown>> = [];
    server.use(
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({ ...PARENT_TOPOLOGY, revision: 7, canvas_data: V1_CANVAS }),
      ),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        puts.push(body);
        if (puts.length === 1) await saveHeld;
        const revision = puts.length === 1 ? 5 : 8;
        return HttpResponse.json({ ...PARENT_TOPOLOGY, revision, canvas_data: body.canvas_data });
      }),
      ...baseHandlers(),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(1));
    expect(puts[0].expected_revision).toBe(3);

    await confirmRestoreOfV1();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["v1-node"]);
    releaseSave();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));

    expect(await saveAndReadExpectedRevision(puts)).toBe(7);
  });

  it("after a lost answer the version list is read again", async () => {
    lostAnswerHandlers(() => HttpResponse.error(), { restoreStores: false });
    let versionListReads = 0;
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () => {
        versionListReads += 1;
        return HttpResponse.json({ items: [VERSION_2, VERSION_1], total: 2, skip: 0, limit: 200 });
      }),
    );
    await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

    await confirmRestoreOfV1();
    expect(versionListReads).toBe(1);

    await expectNotTakenToastUntilDismissed();
    await waitFor(() => expect(versionListReads).toBe(2));
  });

  it.each([
    ["stored: the stored canvas is null, as the version's is", true],
    ["not stored: the stored canvas is the one from before", false],
  ])(
    "after a lost answer, a restore of a version with no canvas is judged by the stored canvas (%s)",
    async (_name, restoreStores) => {
      const before = { nodes: [deviceNode("stored-node", "d-stored")], edges: [], selectedEdgeLayer: "L2" };
      let stored: Record<string, unknown> = { ...PARENT_TOPOLOGY, canvas_data: before };
      server.use(
        http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(stored)),
        http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
          HttpResponse.json({ ...VERSION_1, canvas_data: null }),
        ),
        http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
          if (restoreStores) stored = { ...PARENT_TOPOLOGY, revision: 4, canvas_data: null };
          return HttpResponse.error();
        }),
        ...baseHandlers(),
      );
      await renderPageWithCanvas([deviceNode("n-live", "d-live")]);

      await confirmRestoreOfV1();

      if (restoreStores) {
        // As a Restore answered with no canvas: nothing loads, and it says so.
        await waitFor(() =>
          expect(toastPlain).toHaveBeenCalledWith(
            "Restored v1, which has no canvas; the canvas on screen was not changed",
          ),
        );
        expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument();
        expect(toastError).not.toHaveBeenCalled();
      } else {
        await expectNotTakenToastUntilDismissed();
        expect(toastPlain).not.toHaveBeenCalled();
      }
      expect(useTopologyStore.getState().nodes.map((n) => n.id)).toEqual(["n-live"]);
    },
  );
});

// Issue #1813 (TOPO-UI-37): every plain Save names the revision its canvas was
// read at; cabling's 409 topology_changed opens a dialog offering Reload or
// Overwrite instead of a toast.
describe("TopologyEditorPage a Save refused because the topology changed (issue #1813)", () => {
  const STORED_ELSEWHERE = {
    nodes: [deviceNode("elsewhere-node", "d-else")],
    edges: [],
    selectedEdgeLayer: "L2",
  };


  // PUT answers come from `answers` in order (the last one repeats). GET answers
  // what is stored: the load's revision 3 at first; once a Save is refused,
  // revision `current` holding another canvas (someone else saved it); once a
  // Save is taken, what that Save answered.
  type Answer = (body: Record<string, unknown>) => { status: number; json: Record<string, unknown> };
  function saveHandlers(answers: Answer[]) {
    const puts: Array<Record<string, unknown>> = [];
    let gets = 0;
    let current: Record<string, unknown> = PARENT_TOPOLOGY;
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () => {
        gets += 1;
        return HttpResponse.json(current);
      }),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        puts.push(body);
        const answer = answers[Math.min(puts.length - 1, answers.length - 1)](body);
        if (answer.status === 200) current = answer.json;
        if (answer.status === 409 && "current_revision" in (answer.json.detail as object)) {
          const revision = (answer.json.detail as { current_revision: number }).current_revision;
          current = { ...PARENT_TOPOLOGY, revision, canvas_data: STORED_ELSEWHERE };
        }
        return HttpResponse.json(answer.json, { status: answer.status });
      }),
      ...baseHandlers(),
    );
    return {
      puts,
      gets: () => gets,
      setStored: (topology: Record<string, unknown>) => {
        current = topology;
      },
    };
  }

  function changed(current: number): Answer {
    return () => ({
      status: 409,
      json: {
        detail: {
          error: "topology_changed",
          message: "The topology was changed after this canvas was read",
          current_revision: current,
        },
      },
    });
  }

  const stored =
    (revision: number): Answer =>
    (body) => ({
      status: 200,
      json: { ...PARENT_TOPOLOGY, revision, canvas_data: body.canvas_data },
    });

  function beforeUnloadPrevented(): boolean {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  }

  const conflictDialog = () => screen.queryByRole("dialog", { name: TOPOLOGY_CHANGED_TITLE });

  // The unsaved-changes guard counts only for a signed-in user (TOPO-UI-28).
  beforeEach(() => {
    useAuthStore.setState({ isAuthenticated: true } as never);
  });
  afterEach(() => {
    useAuthStore.setState({ isAuthenticated: false } as never);
  });
  const nodeIds = () => useTopologyStore.getState().nodes.map((n) => n.id);

  async function saveRefused(puts: Array<Record<string, unknown>>) {
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(1));
    return screen.findByRole("dialog", { name: TOPOLOGY_CHANGED_TITLE });
  }

  it("a Save names the revision the canvas was loaded at, then the revision each Save answered", async () => {
    const { puts } = saveHandlers([stored(4), stored(5)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(2));
    expect(puts.map((p) => p.expected_revision)).toEqual([3, 4]);
  });

  it("a read of the topology that brings a newer revision does not change what the next Save names", async () => {
    const { puts, gets, setStored } = saveHandlers([stored(6)]);
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
          <Routes>
            <Route path="/topology/:id" element={<TopologyEditorPage />} />
          </Routes>
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    await waitForCanvasReady();
    // A refetch (on window focus, say) answers revision 5 with another canvas;
    // the canvas on screen is still the one read at revision 3.
    setStored({ ...PARENT_TOPOLOGY, revision: 5, canvas_data: STORED_ELSEWHERE });
    await act(async () => {
      await client.refetchQueries({ queryKey: ["topologies", TOPO_ID] });
    });
    expect(gets()).toBe(2);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(1));
    expect(puts[0].expected_revision).toBe(3);
  });

  it("a 409 topology_changed opens the dialog with no toast and keeps the canvas and its unsaved edits", async () => {
    const { puts } = saveHandlers([changed(5)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    expect(beforeUnloadPrevented()).toBe(true);

    const dialog = await saveRefused(puts);

    expect(within(dialog).getByText(TOPOLOGY_CHANGED_TEXT)).toBeInTheDocument();
    expect(
      within(dialog)
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual([KEEP_EDITING_LABEL, RELOAD_LABEL, OVERWRITE_LABEL]);
    expect(toastError).not.toHaveBeenCalled();
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(nodeIds()).toEqual(["n-dev"]);
    expect(beforeUnloadPrevented()).toBe(true);
  });

  it("Keep editing closes the dialog, sends nothing, and the edits stay unsaved", async () => {
    const { puts, gets } = saveHandlers([changed(5)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    const dialog = await saveRefused(puts);
    fireEvent.click(within(dialog).getByRole("button", { name: KEEP_EDITING_LABEL }));
    await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
    expect(puts.length).toBe(1);
    expect(gets()).toBe(1);
    expect(nodeIds()).toEqual(["n-dev"]);
    expect(beforeUnloadPrevented()).toBe(true);
  });

  it("Overwrite saves the same canvas naming the revision the 409 answered, closes the dialog, and reads clean", async () => {
    const { puts } = saveHandlers([changed(5), stored(6), stored(7)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    const dialog = await saveRefused(puts);

    fireEvent.click(within(dialog).getByRole("button", { name: OVERWRITE_LABEL }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
    await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
    expect(puts.map((p) => p.expected_revision)).toEqual([3, 5]);
    expect(puts[1].canvas_data).toEqual(puts[0].canvas_data);
    expect(beforeUnloadPrevented()).toBe(false);
    // The next Save names what the Overwrite answered.
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(3));
    expect(puts[2].expected_revision).toBe(6);
  });

  it("an Overwrite refused again keeps the dialog open, and the next Overwrite names the newer revision", async () => {
    const { puts } = saveHandlers([changed(5), changed(6), stored(7)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    const dialog = await saveRefused(puts);

    fireEvent.click(within(dialog).getByRole("button", { name: OVERWRITE_LABEL }));
    await waitFor(() => expect(puts.length).toBe(2));
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: OVERWRITE_LABEL })).toBeEnabled(),
    );
    expect(conflictDialog()).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: OVERWRITE_LABEL }));
    await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
    expect(puts.map((p) => p.expected_revision)).toEqual([3, 5, 6]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("Reload puts the stored canvas on screen, drops the edits, reads clean, and the next Save names its revision", async () => {
    const { puts, gets } = saveHandlers([changed(5), stored(6)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    const dialog = await saveRefused(puts);

    fireEvent.click(within(dialog).getByRole("button", { name: RELOAD_LABEL }));

    await waitFor(() => expect(nodeIds()).toEqual(["elsewhere-node"]));
    await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
    expect(gets()).toBe(2);
    expect(puts.length).toBe(1);
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(2));
    expect(puts[1].expected_revision).toBe(5);
  });

  it("a Reload whose read fails says so and keeps the dialog and the edits", async () => {
    const { puts } = saveHandlers([changed(5)]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    const dialog = await saveRefused(puts);
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json({ detail: "Topology not found" }, { status: 404 }),
      ),
      ...baseHandlers(),
    );

    fireEvent.click(within(dialog).getByRole("button", { name: RELOAD_LABEL }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Topology not found"));
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: RELOAD_LABEL })).toBeEnabled(),
    );
    expect(conflictDialog()).toBeInTheDocument();
    expect(nodeIds()).toEqual(["n-dev"]);
  });

  it("the edit lock's 409 is a toast with its sentence and the reservations it names, never the dialog", async () => {
    const { puts } = saveHandlers([
      () => ({
        status: 409,
        json: {
          detail: {
            message:
              "Topology is in use by an active reservation owned by another user; editing its wiring is blocked",
            reservations: [
              { id: "r1", status: "ACTIVE", end_time: null, purpose: "Core soak", owner_name: "alice" },
              { status: "PENDING" },
            ],
          },
        },
      }),
    ]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts.length).toBe(1));
    await waitFor(() =>
      expect(toastError.mock.calls).toEqual([
        [
          "Topology is in use by an active reservation owned by another user; editing its wiring is blocked: \u2068Core soak\u2069 (\u2068alice\u2069), ACTIVE; another user's reservation, PENDING",
          { className: BREAK_ANYWHERE_CLASS },
        ],
      ]),
    );
    expect(conflictDialog()).not.toBeInTheDocument();
  });

  it("an Overwrite that fails otherwise is the failure's toast, keeps the dialog open, and the next Overwrite names the same revision", async () => {
    const { puts } = saveHandlers([
      changed(5),
      () => ({ status: 500, json: { detail: "Database unavailable" } }),
      stored(6),
    ]);
    await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
    const dialog = await saveRefused(puts);

    fireEvent.click(within(dialog).getByRole("button", { name: OVERWRITE_LABEL }));
    await waitFor(() =>
      expect(toastError.mock.calls.map(([m]) => toastText(m))).toEqual([SAVE_UNCONFIRMED_TEXT["not stored"]]),
    );
    await waitFor(() =>
      expect(within(dialog).getByRole("button", { name: OVERWRITE_LABEL })).toBeEnabled(),
    );
    expect(conflictDialog()).toBeInTheDocument();
    expect(nodeIds()).toEqual(["n-dev"]);
    expect(beforeUnloadPrevented()).toBe(true);

    fireEvent.click(within(dialog).getByRole("button", { name: OVERWRITE_LABEL }));
    await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
    expect(puts.map((p) => p.expected_revision)).toEqual([3, 5, 5]);
  });

  it.each([OVERWRITE_LABEL, RELOAD_LABEL])(
    "while %s is out, Keep editing is disabled and Escape leaves the dialog open",
    async (action) => {
      const { puts } = saveHandlers([changed(5)]);
      await renderPageWithCanvas([deviceNode("n-dev", "d-1")]);
      const dialog = await saveRefused(puts);
      // The request the button sends is held, then refused, so the dialog stays.
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      let sent = 0;
      const hold = async () => {
        sent += 1;
        await held;
        return HttpResponse.json({ detail: "Database unavailable" }, { status: 500 });
      };
      server.use(
        action === OVERWRITE_LABEL
          ? http.put(`/api/cabling/topologies/${TOPO_ID}`, hold)
          : http.get(`/api/cabling/topologies/${TOPO_ID}`, hold),
      );

      fireEvent.click(within(dialog).getByRole("button", { name: action }));
      await waitFor(() => expect(sent).toBe(1));
      const keepEditing = within(dialog).getByRole("button", { name: KEEP_EDITING_LABEL });
      await waitFor(() => expect(keepEditing).toBeDisabled());
      fireEvent.keyDown(dialog, { key: "Escape" });
      expect(conflictDialog()).toBeInTheDocument();

      release();
      const text = action === OVERWRITE_LABEL ? SAVE_UNCONFIRMED_TEXT["not stored"] : "Database unavailable";
      await waitFor(() => expect(toastError.mock.calls.map(([m]) => toastText(m))).toEqual([text]));
      await waitFor(() => expect(keepEditing).toBeEnabled());
      expect(conflictDialog()).toBeInTheDocument();
      // Once nothing is out, the same Escape closes it.
      fireEvent.keyDown(dialog, { key: "Escape" });
      await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
    },
  );
});

// Issue #1887 (TOPO-UI-37): an answer to a Save, taken or refused, changes the
// editor and the cached topology only when no landing (a Restore, a Reload) put
// another canvas on screen between the Save's send and its answer. Each landing
// kind against each answer kind: the cached topology and what the page compares
// with stay the landing's, no dialog opens, and the next Save names the
// landing's revision. The editor's rule holds whatever order cabling handled the
// two in, so every answer kind is driven after every landing kind.
describe("TopologyEditorPage a Save answered after a canvas landed (issue #1887)", () => {
  const V1_CANVAS = {
    nodes: [deviceNode("v1-node", "d-v1")],
    edges: [],
    selectedEdgeLayer: "L2",
  };
  // What every landing puts on screen and in the cache.
  const LANDED = { ...PARENT_TOPOLOGY, revision: 7, canvas_data: V1_CANVAS };
  const LOCK_TEXT =
    "Topology is in use by an active reservation owned by another user; editing its wiring is blocked";

  function changedAt(current: number) {
    return HttpResponse.json(
      {
        detail: {
          error: "topology_changed",
          message: "The topology was changed after this canvas was read",
          current_revision: current,
        },
      },
      { status: 409 },
    );
  }

  type LateAnswer = {
    lost?: boolean;
    respond: (body: Record<string, unknown>) => Response;
    // The toasts the answer shows, and nothing else.
    errors: string[];
    successes: string[];
  };
  const ANSWERS: Array<[string, LateAnswer]> = [
    [
      "200 (cabling took the Save before the landing's write)",
      {
        respond: (body) =>
          HttpResponse.json({ ...PARENT_TOPOLOGY, revision: 5, canvas_data: body.canvas_data }),
        errors: [],
        successes: ["Topology saved"],
      },
    ],
    [
      "409 topology_changed",
      { respond: () => changedAt(7), errors: [SAVE_REFUSED_AFTER_LANDING_TEXT], successes: [] },
    ],
    [
      "409 edit lock",
      {
        respond: () =>
          HttpResponse.json(
            { detail: { message: LOCK_TEXT, reservations: [{ id: "r1", status: "ACTIVE", end_time: null }] } },
            { status: 409 },
          ),
        errors: [`${LOCK_TEXT}: another user's reservation, ACTIVE`],
        successes: [],
      },
    ],
    [
      "500",
      {
        respond: () => HttpResponse.json({ detail: "Database unavailable" }, { status: 500 }),
        lost: true,
        errors: [SAVE_UNCONFIRMED_TEXT["not stored"]],
        successes: [],
      },
    ],
    [
      "no answer (a dropped connection)",
      { respond: () => HttpResponse.error(), lost: true,
        errors: [SAVE_UNCONFIRMED_TEXT["not stored"]], successes: [] },
    ],
  ];

  // `heldPut` is the PUT whose answer is held (1-based); PUTs before it are
  // refused 409 topology_changed (the Reload's dialog), PUTs after it are taken.
  // Topology reads answer what is stored, and wait while `holdReads` is set, so
  // the read a taken Save starts cannot repair the cache before it is checked.
  function harness(heldPut: number, late: LateAnswer, restoreAnswer: "200" | "lost") {
    let releaseSave: () => void = () => {};
    const saveHeld = new Promise<void>((resolve) => {
      releaseSave = resolve;
    });
    let releaseReads: () => void = () => {};
    const readsHeld = new Promise<void>((resolve) => {
      releaseReads = resolve;
    });
    const state = { stored: PARENT_TOPOLOGY as Record<string, unknown>, holdReads: false };
    const puts: Array<Record<string, unknown>> = [];
    const validates: number[] = [];
    let judged = 0;
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, async () => {
        // The read that judges a lost answer is let through: the Save waits for it.
        if (state.holdReads && !(late.lost && judged++ === 0)) await readsHeld;
        return HttpResponse.json(state.stored);
      }),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
        HttpResponse.json({ ...VERSION_1, canvas_data: V1_CANVAS }),
      ),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
        state.stored = LANDED;
        return restoreAnswer === "200" ? HttpResponse.json(LANDED) : HttpResponse.error();
      }),
      http.post(`/api/cabling/topologies/${TOPO_ID}/validate`, () => {
        validates.push(puts.length);
        return HttpResponse.json({ valid: true, invalid_edges: [], device_ids: [], invalid_routes: [] });
      }),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as Record<string, unknown>;
        const n = puts.push(body);
        if (n < heldPut) {
          state.stored = LANDED;
          return changedAt(7);
        }
        if (n === heldPut) {
          await saveHeld;
          return late.respond(body);
        }
        return HttpResponse.json({ ...PARENT_TOPOLOGY, revision: 8, canvas_data: body.canvas_data });
      }),
      ...baseHandlers(),
    );
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
          <Routes>
            <Route path="/topology/:id" element={<TopologyEditorPage />} />
          </Routes>
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    return { client, puts, validates, state, releaseSave, releaseReads };
  }

  type Harness = ReturnType<typeof harness>;
  const nodeIds = () => useTopologyStore.getState().nodes.map((n) => n.id);
  const conflictDialog = () => screen.queryByRole("dialog", { name: TOPOLOGY_CHANGED_TITLE });
  const saveButton = () => screen.getByRole("button", { name: "Save" });

  function beforeUnloadPrevented(): boolean {
    const event = new Event("beforeunload", { cancelable: true });
    window.dispatchEvent(event);
    return event.defaultPrevented;
  }

  async function restoreV1() {
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    await screen.findByText("v1");
    const v1Row = screen.getByText("v1").closest("div.px-4") as HTMLElement;
    fireEvent.click(within(v1Row).getByRole("button", { name: "Restore" }));
    const title = await screen.findByText("Restore version v1");
    const dialog = title.closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
  }

  // Each landing kind: send the Save that is then held, and land a canvas
  // while it is out. Returns the held PUT's number.
  type Landing = { heldPut: number; restoreAnswer: "200" | "lost"; land: (h: Harness) => Promise<void> };
  const LANDINGS: Array<[string, Landing]> = [
    [
      "a Restore answered 200",
      {
        heldPut: 1,
        restoreAnswer: "200",
        land: async (h) => {
          fireEvent.click(saveButton());
          await waitFor(() => expect(h.puts.length).toBe(1));
          await restoreV1();
        },
      },
    ],
    [
      "a Restore whose lost answer was read again as stored",
      {
        heldPut: 1,
        restoreAnswer: "lost",
        land: async (h) => {
          fireEvent.click(saveButton());
          await waitFor(() => expect(h.puts.length).toBe(1));
          await restoreV1();
        },
      },
    ],
    [
      "the Topology changed dialog's Reload",
      {
        heldPut: 2,
        restoreAnswer: "200",
        land: async (h) => {
          // A first Save is refused and opens the dialog; a second one is sent
          // and held (the dialog is not modal under jsdom), then Reload lands.
          fireEvent.click(saveButton());
          const dialog = await screen.findByRole("dialog", { name: TOPOLOGY_CHANGED_TITLE });
          fireEvent.click(saveButton());
          await waitFor(() => expect(h.puts.length).toBe(2));
          fireEvent.click(within(dialog).getByRole("button", { name: RELOAD_LABEL }));
          await waitFor(() => expect(conflictDialog()).not.toBeInTheDocument());
        },
      },
    ],
  ];

  const CASES = LANDINGS.flatMap(([landingName, landing]) =>
    ANSWERS.map(([answerName, answer]) => [landingName, answerName, landing, answer] as const),
  );

  // The unsaved-changes guard counts only for a signed-in user (TOPO-UI-28).
  beforeEach(() => {
    useAuthStore.setState({ isAuthenticated: true } as never);
  });
  afterEach(() => {
    useAuthStore.setState({ isAuthenticated: false } as never);
  });

  it.each(CASES)(
    "after %s, a Save answered %s leaves the cache, the page's clean reading, and the next Save's revision to the landing, and opens no dialog",
    async (_landingName, _answerName, landing, answer) => {
      const h = harness(landing.heldPut, answer, landing.restoreAnswer);
      try {
        await waitForCanvasReady();
        act(() => {
          useTopologyStore.setState({ nodes: [deviceNode("n-live", "d-live")], edges: [], selectedEdgeLayer: "L2" });
        });
        expect(beforeUnloadPrevented()).toBe(true);

        await landing.land(h);
        expect(h.puts[landing.heldPut - 1].expected_revision).toBe(3);
        await waitFor(() => expect(nodeIds()).toEqual(["v1-node"]));
        expect(h.client.getQueryData(["topologies", TOPO_ID])).toEqual(LANDED);
        expect(beforeUnloadPrevented()).toBe(false);

        const errorsBefore = toastError.mock.calls.length;
        const successesBefore = toastSuccess.mock.calls.length;
        h.state.holdReads = true;
        h.releaseSave();
        await waitFor(() => expect(saveButton()).toBeEnabled());
        await waitFor(() =>
          expect(toastError.mock.calls.slice(errorsBefore).map(([m]) => toastText(m))).toEqual(answer.errors),
        );
        expect(toastSuccess.mock.calls.slice(successesBefore).map(([m]) => m)).toEqual(answer.successes);

        expect(conflictDialog()).not.toBeInTheDocument();
        expect(nodeIds()).toEqual(["v1-node"]);
        expect(h.client.getQueryData(["topologies", TOPO_ID])).toEqual(LANDED);
        expect(beforeUnloadPrevented()).toBe(false);

        fireEvent.click(saveButton());
        await waitFor(() => expect(h.puts.length).toBe(landing.heldPut + 1));
        expect(h.puts[landing.heldPut].expected_revision).toBe(7);

        // That Save was sent after the landing and answered with no landing
        // since, so its answer (revision 8) is the editor's and the cache's,
        // with the reads still held.
        await waitFor(() =>
          expect((h.client.getQueryData(["topologies", TOPO_ID]) as { revision: number }).revision).toBe(8),
        );
        expect(h.client.getQueryData(["topologies", TOPO_ID])).toEqual({
          ...PARENT_TOPOLOGY,
          revision: 8,
          canvas_data: h.puts[landing.heldPut].canvas_data,
        });
        expect(beforeUnloadPrevented()).toBe(false);
        await waitFor(() => expect(saveButton()).toBeEnabled());
        fireEvent.click(saveButton());
        await waitFor(() => expect(h.puts.length).toBe(landing.heldPut + 2));
        expect(h.puts[landing.heldPut + 1].expected_revision).toBe(8);
      } finally {
        h.releaseReads();
        h.releaseSave();
        await waitFor(() => expect(h.client.isFetching()).toBe(0));
      }
    },
  );

  // The description field stays editable while a Save is out, so the Save's
  // answer clears it only while it still holds the text that Save sent.
  const DESCRIPTION_TIMINGS: Array<[string, boolean]> = [
    ["on time", false],
    ["after a Restore landed", true],
  ];

  async function saveWithDescription(h: Harness, restoreFirst: boolean, typedWhileOut: string | null) {
    await waitForCanvasReady();
    act(() => {
      useTopologyStore.setState({ nodes: [deviceNode("n-live", "d-live")], edges: [], selectedEdgeLayer: "L2" });
    });
    const input = screen.getByLabelText("Version description");
    fireEvent.change(input, { target: { value: "first save" } });
    fireEvent.click(saveButton());
    await waitFor(() => expect(h.puts.length).toBe(1));
    expect(h.puts[0].description).toBe("first save");
    if (restoreFirst) {
      await restoreV1();
      await waitFor(() => expect(nodeIds()).toEqual(["v1-node"]));
    }
    if (typedWhileOut !== null) fireEvent.change(input, { target: { value: typedWhileOut } });
    const successesBefore = toastSuccess.mock.calls.length;
    h.releaseSave();
    await waitFor(() =>
      expect(toastSuccess.mock.calls.slice(successesBefore).map(([m]) => m)).toEqual(["Topology saved"]),
    );
    await waitFor(() => expect(saveButton()).toBeEnabled());
    // The field is set before the toast but renders after it.
    await act(async () => {
      await new Promise((resolve) => realSetTimeout(resolve, 20));
    });
    return input;
  }

  it.each(DESCRIPTION_TIMINGS)(
    "a Save answered 200 %s clears the description field that still holds the text it sent",
    async (_timing, restoreFirst) => {
      const [, taken] = ANSWERS[0];
      const h = harness(1, taken, "200");
      try {
        const input = await saveWithDescription(h, restoreFirst, null);
        expect(input).toHaveValue("");
      } finally {
        h.releaseReads();
        h.releaseSave();
        await waitFor(() => expect(h.client.isFetching()).toBe(0));
      }
    },
  );

  it.each(DESCRIPTION_TIMINGS)(
    "a Save answered 200 %s keeps the text typed into the description field while it was out",
    async (_timing, restoreFirst) => {
      const [, taken] = ANSWERS[0];
      const h = harness(1, taken, "200");
      try {
        const typed = restoreFirst ? "typed after the restore" : "typed while the Save was out";
        const input = await saveWithDescription(h, restoreFirst, typed);
        expect(input).toHaveValue(typed);
      } finally {
        h.releaseReads();
        h.releaseSave();
        await waitFor(() => expect(h.client.isFetching()).toBe(0));
      }
    },
  );

  it("a Save answered 200 after a Restore landed, with a second Restore out, leaves what the page compares with to the landing", async () => {
    const [, taken] = ANSWERS[0];
    const h = harness(1, taken, "200");
    let releaseSecond: () => void = () => {};
    const secondHeld = new Promise<void>((resolve) => {
      releaseSecond = resolve;
    });
    server.use(
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-2/restore`, async () => {
        await secondHeld;
        return HttpResponse.json({ detail: "Restore refused" }, { status: 422 });
      }),
    );
    try {
      await waitForCanvasReady();
      act(() => {
        useTopologyStore.setState({ nodes: [deviceNode("n-live", "d-live")], edges: [], selectedEdgeLayer: "L2" });
      });
      fireEvent.click(saveButton());
      await waitFor(() => expect(h.puts.length).toBe(1));
      await restoreV1();
      await waitFor(() => expect(nodeIds()).toEqual(["v1-node"]));

      // A second Restore is out: until it ends the page compares the canvas on
      // screen with the stored canvas from before it, the landed one.
      const v2Row = screen.getByText("v2").closest("div.px-4") as HTMLElement;
      fireEvent.click(within(v2Row).getByRole("button", { name: "Restore" }));
      const title = await screen.findByText("Restore version v2");
      const dialog = title.closest("dialog") as HTMLElement;
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await within(dialog).findByRole("button", { name: "Restoring..." });
      expect(beforeUnloadPrevented()).toBe(false);

      h.state.holdReads = true;
      h.releaseSave();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
      expect(beforeUnloadPrevented()).toBe(false);
    } finally {
      releaseSecond();
      h.releaseReads();
      h.releaseSave();
      await waitFor(() => expect(h.client.isFetching()).toBe(0));
    }
  });

  it("a Save answered 200 after a Restore landed does not validate the routing of the canvas it sent", async () => {
    const l3 = deviceNode("n-l3", "d-l3");
    l3.data = {
      ...l3.data,
      l3: { routes: [{ destination: "10.0.0.0/24", next_hop: null, interface: "eth0", virtual_router: null }] },
    } as CanvasNodeData;
    const [, taken] = ANSWERS[0];
    const h = harness(1, taken, "200");
    try {
      await waitForCanvasReady();
      act(() => {
        useTopologyStore.setState({ nodes: [l3], edges: [], selectedEdgeLayer: "L2" });
      });
      fireEvent.click(saveButton());
      await waitFor(() => expect(h.puts.length).toBe(1));
      await restoreV1();
      // The restored canvas carries routing intent too, so a Save of it validates.
      act(() => {
        useTopologyStore.setState({ nodes: [l3], edges: [], selectedEdgeLayer: "L2" });
      });

      h.releaseSave();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
      // The next Save is current, so it validates: the only validate is its own.
      await waitFor(() => expect(saveButton()).toBeEnabled());
      fireEvent.click(saveButton());
      await waitFor(() => expect(h.validates.length).toBeGreaterThan(0));
      await act(async () => {
        await new Promise((resolve) => realSetTimeout(resolve, 50));
      });
      expect(h.validates).toEqual([2]);
    } finally {
      h.releaseReads();
      await waitFor(() => expect(h.client.isFetching()).toBe(0));
    }
  });
});
