import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { useEffect } from "react";
import {
  Link,
  Route,
  Routes,
  useLocation,
  useNavigate,
  type NavigateFunction,
} from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { Node } from "@xyflow/react";

/**
 * Issue #1342: the plain topology editor asks before unsaved edits are thrown
 * away. "Unsaved" is THE editor's test of the canvas against the stored one
 * (`canvasHasUnsavedEdits`), so these tests add, remove, and move nodes through
 * the canvas store, as the palette and React Flow do, and read the editor's own
 * dialog, location, and requests. React Flow is mocked here; the suite in
 * `TopologyEditorPage.UnsavedChangesCanvas.test.tsx` runs the real canvas.
 */

const { toastSuccess } = vi.hoisted(() => ({ toastSuccess: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastSuccess(msg), {
    error: vi.fn(),
    success: toastSuccess,
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: { children?: React.ReactNode }) => (
      <div data-testid="react-flow">{props.children}</div>
    ),
    Background: () => null,
    Controls: () => null,
    MiniMap: () => null,
  };
});

// The canvas load hydrates through inventory; a test can hold it to keep the
// editor in its not-ready state.
const hydration = vi.hoisted(() => ({ gate: null as Promise<void> | null }));
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: async (d: unknown) => {
      if (hydration.gate) await hydration.gate;
      return d;
    },
  };
});

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

const aiDialogProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
const aiCommitProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: Record<string, unknown>) => {
    aiDialogProps.current = props;
    return null;
  },
}));
vi.mock("@/components/topology-editor/AICommitDialog", () => ({
  AICommitDialog: (props: Record<string, unknown>) => {
    aiCommitProps.current = props;
    return null;
  },
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { MemoryDataRouter } from "../dataRouter";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { AuthGuard } from "@/components/guards";
import { useTopologyStore } from "@/stores/topologyStore";
import { useAuthStore } from "@/stores/authStore";
import type { CanvasData, CanvasNodeData } from "@/types/topology.types";
import type { AIGenerateResponse } from "@/types/ai.types";

const TOPO_ID = "topo-unsaved-1";
const NEW_TOPO_ID = "topo-unsaved-new";
const QUESTION = { name: "Leave without saving?" };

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

const SAVED_CANVAS: CanvasData = {
  nodes: [deviceNode("n-saved", "d-saved")],
  edges: [],
  selectedEdgeLayer: "L2",
};

const TOPOLOGY = {
  id: TOPO_ID,
  name: "Guarded topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  modified_by: null,
  revision: 3,
  canvas_data: SAVED_CANVAS,
};

const VERSION_1 = {
  id: "v-1",
  topology_id: TOPO_ID,
  version_number: 1,
  name: "Guarded topology",
  description: "first",
  created_by: "u",
  author_name: "u",
  created_at: "2026-05-02T00:00:00Z",
  restored_from_id: null,
};

let puts: CanvasData[] = [];
// What cabling holds: the GET answers the last PUT's canvas, as the real
// route does, so the refetch after a save reads the saved canvas back.
let stored: CanvasData = SAVED_CANVAS;

function handlers() {
  return [
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
      HttpResponse.json({ ...TOPOLOGY, canvas_data: stored }),
    ),
    http.get(`/api/cabling/topologies/${NEW_TOPO_ID}`, () =>
      HttpResponse.json({ ...TOPOLOGY, id: NEW_TOPO_ID, name: "Committed topology", canvas_data: null }),
    ),
    // The PUT answers what it stored, as cabling does.
    http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
      const body = (await request.json()) as { canvas_data: CanvasData };
      puts.push(body.canvas_data);
      stored = body.canvas_data;
      return HttpResponse.json({ ...TOPOLOGY, canvas_data: body.canvas_data });
    }),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: [VERSION_1], total: 1, skip: 0, limit: 200 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
      HttpResponse.json({
        ...VERSION_1,
        canvas_data: { nodes: [deviceNode("n-v1", "d-v1")], edges: [], selectedEdgeLayer: "L2" },
      }),
    ),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
  ];
}

const navRef: { current: NavigateFunction | null } = { current: null };
const keepNavigate = (navigate: NavigateFunction) => {
  navRef.current = navigate;
};
function Probe({ onNavigate }: { onNavigate: (navigate: NavigateFunction) => void }) {
  const location = useLocation();
  const navigate = useNavigate();
  useEffect(() => onNavigate(navigate), [navigate, onNavigate]);
  return <p data-testid="where">{location.pathname + location.search}</p>;
}

function renderEditor({ authGuard = false } = {}) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const editor = <TopologyEditorPage />;
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={["/start", `/topology/${TOPO_ID}`]} initialIndex={1}>
        <Probe onNavigate={keepNavigate} />
        {/* Stands in for the header's navigation. */}
        <Link to="/reservations">Reservations nav</Link>
        <Routes>
          <Route
            path="/topology/:id"
            element={authGuard ? <AuthGuard>{editor}</AuthGuard> : editor}
          />
          <Route path="/topology" element={<p>topology list page</p>} />
          <Route path="/reservations" element={<p>reservations page</p>} />
          <Route path="/start" element={<p>start page</p>} />
          <Route path="/login" element={<p>login page</p>} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

async function openEditor(options?: { authGuard?: boolean }) {
  const view = renderEditor(options);
  await screen.findByText("Guarded topology");
  await waitForCanvasReady();
  return view;
}

function addNode(id = "n-added") {
  act(() => {
    const state = useTopologyStore.getState();
    useTopologyStore.setState({ nodes: [...state.nodes, deviceNode(id, `d-${id}`)] });
  });
}

const where = () => screen.getByTestId("where").textContent;
const question = () => screen.queryByRole("dialog", QUESTION);
const nodeIds = () => useTopologyStore.getState().nodes.map((n) => n.id);

function beforeUnloadPrevented(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

// The guard registers its `beforeunload` listener in an effect of every
// commit that reads unsaved after one that read clean, and nothing else in the
// app registers one (TOPO-UI-25). So counting registrations from here on
// counts the times the page turned unsaved, including a page that read
// unsaved for one render only, which a later `beforeUnloadPrevented()` cannot
// see.
let addListenerSpy: { mockRestore: () => void } | null = null;
function countUnsavedTurns(): () => number {
  const spy = vi.spyOn(window, "addEventListener");
  addListenerSpy = spy;
  return () => spy.mock.calls.filter((call) => call[0] === "beforeunload").length;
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
  puts = [];
  stored = SAVED_CANVAS;
  hydration.gate = null;
  server.use(...handlers());
  act(() => useAuthStore.getState().setTokens("access-1", "refresh-1"));
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  addListenerSpy?.mockRestore();
  addListenerSpy = null;
  vi.clearAllMocks();
  act(() => useAuthStore.getState().clearAuth());
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage unsaved changes: clean never asks (issue #1342)", () => {
  it("a freshly loaded canvas is clean: Back goes to the list at once", async () => {
    await openEditor();
    expect(nodeIds()).toEqual(["n-saved"]);
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a node added and removed again is clean", async () => {
    await openEditor();
    addNode();
    act(() => useTopologyStore.setState({ nodes: [deviceNode("n-saved", "d-saved")] }));
    fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }));
    expect(await screen.findByText("reservations page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("before its canvas has loaded the editor never asks (the empty store is not an edit)", async () => {
    let release!: () => void;
    hydration.gate = new Promise<void>((r) => (release = r));
    renderEditor();
    await screen.findByText("Guarded topology");
    expect(screen.getByText("Loading canvas...")).toBeInTheDocument();
    expect(beforeUnloadPrevented()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    release();
  });
});

// Every way out of the editor that stays inside the app.
const WAYS_TO_LEAVE: [string, () => void][] = [
  ["the toolbar's Back", () => fireEvent.click(screen.getByRole("button", { name: "Back" }))],
  ["a nav link", () => fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }))],
  ["a programmatic navigate", () => act(() => void navRef.current!("/topology"))],
  ["browser back", () => act(() => void navRef.current!(-1))],
  ["another topology in place", () => act(() => void navRef.current!("/topology/other-id"))],
];

describe("TopologyEditorPage unsaved changes: dirty asks first (issue #1342)", () => {
  it("is dirty after a node add (beforeunload asks) and clean again after Save", async () => {
    await openEditor();
    addNode();
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));

    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts).toHaveLength(1));
    expect(puts[0].nodes.map((n) => n.id)).toEqual(["n-saved", "n-added"]);
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));

    // Clean after Save: leaving does not ask.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it.each(WAYS_TO_LEAVE)("a node add then %s asks; Keep editing keeps every edit", async (_label, leave) => {
    await openEditor();
    addNode();
    leave();
    const dialog = await screen.findByRole("dialog", QUESTION);
    expect(dialog).toHaveTextContent(
      "This topology has changes that are not saved. If you leave, they are lost.",
    );
    expect(where()).toBe(`/topology/${TOPO_ID}`);

    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(where()).toBe(`/topology/${TOPO_ID}`);
    expect(nodeIds()).toEqual(["n-saved", "n-added"]);
    expect(screen.getByText("Guarded topology")).toBeInTheDocument();
    expect(puts).toEqual([]);
  });

  it("Leave goes once and drops the edits", async () => {
    await openEditor();
    addNode();
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    const dialog = await screen.findByRole("dialog", QUESTION);
    fireEvent.click(within(dialog).getByRole("button", { name: "Leave" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    expect(puts).toEqual([]);
  });

  it("a removed node counts as an unsaved edit too", async () => {
    await openEditor();
    act(() => useTopologyStore.setState({ nodes: [] }));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
  });
});

function v1Row(): HTMLElement {
  return screen.getByText("v1").closest("div.px-4") as HTMLElement;
}

async function openHistory() {
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  await screen.findByText("v1");
}

describe("TopologyEditorPage unsaved changes: a version preview (issue #1342)", () => {
  async function preview() {
    await openHistory();
    fireEvent.click(within(v1Row()).getByRole("button", { name: "View" }));
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
  }

  it("previewing a version of an unedited topology is not an edit", async () => {
    await openEditor();
    const unsavedTurns = countUnsavedTurns();
    await preview();
    expect(nodeIds()).toEqual(["n-v1"]);
    // Not even for one render: the version's canvas, the canvas kept for
    // Exit, and the preview itself land in one commit (TOPO-UI-24).
    expect(unsavedTurns()).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a Back clicked as the version lands goes to the list without asking", async () => {
    await openEditor();
    await openHistory();
    // The click is queued the moment the version's canvas reaches the store,
    // behind the render that store write schedules: the first moment a user
    // can see the version. A page that showed the version before it showed
    // the preview read unsaved then and held this click. Since #1660 a held
    // click goes once the page reads clean, so the landing alone no longer
    // tells; the count of unsaved turns does.
    const unsavedTurns = countUnsavedTurns();
    let queued = false;
    const unsubscribe = useTopologyStore.subscribe((state) => {
      if (queued || !state.nodes.some((n) => n.id === "n-v1")) return;
      queued = true;
      queueMicrotask(() => screen.getByRole("button", { name: "Back" }).click());
    });
    try {
      fireEvent.click(within(v1Row()).getByRole("button", { name: "View" }));
      expect(await screen.findByText("topology list page")).toBeInTheDocument();
    } finally {
      unsubscribe();
    }
    expect(queued).toBe(true);
    expect(question()).not.toBeInTheDocument();
    expect(unsavedTurns()).toBe(0);
  });

  it("Exit from a preview of an unedited topology is not an edit either", async () => {
    await openEditor();
    await preview();
    const unsavedTurns = countUnsavedTurns();
    fireEvent.click(screen.getByRole("button", { name: /Exit preview \(v1\)/ }));
    await waitFor(() => expect(nodeIds()).toEqual(["n-saved"]));
    expect(unsavedTurns()).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("edits made before a preview are still at stake while it shows", async () => {
    await openEditor();
    addNode();
    await preview();
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
  });
});

// A Restore answers with the restored topology, which the page shows at once
// (here its new name), while its canvas waits on the inventory batch before it
// is put on screen (TOPO-UI-11, TOPO-UI-30). The batch is held here, so the
// page sits between the two for as long as the test likes.
describe("TopologyEditorPage unsaved changes: a version Restore (issues #1342 and #1653)", () => {
  const RESTORED_NAME = "Restored topology";
  const V1_CANVAS: CanvasData = { nodes: [deviceNode("n-v1", "d-v1")], edges: [], selectedEdgeLayer: "L2" };
  let release: () => void = () => {};
  let name = TOPOLOGY.name;

  beforeEach(() => {
    name = TOPOLOGY.name;
    server.use(
      // The refetch after the restore reads the restored name back.
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json({ ...TOPOLOGY, name, canvas_data: stored }),
      ),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => {
        stored = V1_CANVAS;
        name = RESTORED_NAME;
        return HttpResponse.json({ ...TOPOLOGY, name, canvas_data: V1_CANVAS });
      }),
    );
  });

  afterEach(() => release());

  // Confirms a Restore of v1 with the inventory batch held, and returns once
  // the restore's answer is on the page and its canvas is not.
  async function restoreHeld() {
    hydration.gate = new Promise<void>((r) => (release = r));
    if (!screen.queryByText("v1")) await openHistory();
    fireEvent.click(within(v1Row()).getByRole("button", { name: "Restore" }));
    const dialog = (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await screen.findByText(RESTORED_NAME);
  }

  async function land() {
    hydration.gate = null;
    release();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
    expect(nodeIds()).toEqual(["n-v1"]);
  }

  it("a Restore of an unedited topology is never an edit, from its answer until its canvas lands", async () => {
    await openEditor();
    const unsavedTurns = countUnsavedTurns();
    await restoreHeld();
    expect(nodeIds()).toEqual(["n-saved"]);
    await land();
    expect(unsavedTurns()).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a Restore made while a version preview shows is never an edit either", async () => {
    await openEditor();
    await openHistory();
    fireEvent.click(within(v1Row()).getByRole("button", { name: "View" }));
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
    const unsavedTurns = countUnsavedTurns();
    await restoreHeld();
    expect(screen.getByRole("button", { name: /Exit preview \(v1\)/ })).toBeInTheDocument();
    await land();
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
    expect(unsavedTurns()).toBe(0);
  });

  it("edits made before a Restore stay at stake until the restored canvas lands, and not after", async () => {
    await openEditor();
    addNode();
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));
    await restoreHeld();
    expect(nodeIds()).toEqual(["n-saved", "n-added"]);
    expect(beforeUnloadPrevented()).toBe(true);
    await land();
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });

  it("a Save made while a Restore is in flight reads clean once it is stored: Back leaves without asking", async () => {
    await openEditor();
    await restoreHeld();
    // The dialog closes; the restored canvas is still held.
    const dialog = screen.getByText("Restore version v1").closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    addNode();
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));

    const unsavedTurns = countUnsavedTurns();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
    expect(puts.map((c) => c.nodes.map((n) => n.id))).toEqual([["n-saved", "n-added"]]);
    expect(nodeIds()).toEqual(["n-saved", "n-added"]);
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));

    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    // Clean from the Save's answer on: the page never turned unsaved again.
    expect(unsavedTurns()).toBe(0);
  });

  it("a Save that answers before a Restore confirmed during it: Back leaves at once without asking", async () => {
    let releasePut: () => void = () => {};
    let releasePost: () => void = () => {};
    const putGate = new Promise<void>((r) => (releasePut = r));
    const postGate = new Promise<void>((r) => (releasePost = r));
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as { canvas_data: CanvasData };
        await putGate;
        puts.push(body.canvas_data);
        stored = body.canvas_data;
        return HttpResponse.json({ ...TOPOLOGY, name, canvas_data: body.canvas_data });
      }),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, async () => {
        await postGate;
        stored = V1_CANVAS;
        name = RESTORED_NAME;
        return HttpResponse.json({ ...TOPOLOGY, name, canvas_data: V1_CANVAS });
      }),
    );
    try {
      await openEditor();
      addNode();
      await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      await screen.findByRole("button", { name: "Saving..." });

      await openHistory();
      fireEvent.click(within(v1Row()).getByRole("button", { name: "Restore" }));
      const dialog = (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await waitFor(() => expect(within(dialog).getByRole("button", { name: "Restoring..." })).toBeDisabled());

      // The PUT answers; the restore has not.
      const unsavedTurns = countUnsavedTurns();
      releasePut();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
      expect(puts.map((c) => c.nodes.map((n) => n.id))).toEqual([["n-saved", "n-added"]]);
      await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
      expect(toastSuccess).not.toHaveBeenCalledWith("Restored v1");

      fireEvent.click(screen.getByRole("button", { name: "Back" }));
      expect(await screen.findByText("topology list page")).toBeInTheDocument();
      expect(question()).not.toBeInTheDocument();
      expect(unsavedTurns()).toBe(0);
    } finally {
      releasePut();
      releasePost();
    }
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Restored v1"));
  });

  it("after a failed Restore the stored canvas is compared again: an edit then saved reads clean", async () => {
    server.use(
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    await openEditor();
    await openHistory();
    fireEvent.click(within(v1Row()).getByRole("button", { name: "Restore" }));
    const dialog = (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(within(dialog).getByRole("button", { name: "Restore" })).toBeEnabled());
    expect(nodeIds()).toEqual(["n-saved"]);
    expect(beforeUnloadPrevented()).toBe(false);

    addNode();
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts).toHaveLength(1));
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(false));
  });

  // Issue #1659: the AI commit's own check reads the same stored canvas as
  // the guard, which is the canvas from before the restore until the restored
  // one lands.
  it("an AI commit while a Restore's canvas is held, with nothing else edited, opens the new topology without asking", async () => {
    await openEditor();
    await restoreHeld();
    const dialog = screen.getByText("Restore version v1").closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByText("Restore version v1")).not.toBeInTheDocument());
    expect(beforeUnloadPrevented()).toBe(false);

    act(() =>
      (aiDialogProps.current?.onProposal as (r: AIGenerateResponse) => void)({
        purpose: "Lab from AI",
        devices: [{ role: "leaf1", device: { id: "d-ai-1", name: "leaf1", topology_type: "PHYSICAL", status: "AVAILABLE" } }],
        edges: [],
        notes: "",
        file_summaries: [],
      } as unknown as AIGenerateResponse),
    );
    await screen.findByText(/Lab from AI/);
    expect(nodeIds().length).toBeGreaterThan(1);
    act(() =>
      (aiCommitProps.current?.onCommitted as (r: { topology_id: string }) => void)({ topology_id: NEW_TOPO_ID }),
    );
    expect(await screen.findByText("Committed topology")).toBeInTheDocument();
    expect(where()).toBe(`/topology/${NEW_TOPO_ID}`);
    expect(question()).not.toBeInTheDocument();
  });
});

describe("TopologyEditorPage unsaved changes: the page's own navigation (issue #1342)", () => {
  function proposal(): AIGenerateResponse {
    return {
      purpose: "Lab from AI",
      devices: [
        {
          role: "leaf1",
          device: { id: "d-ai-1", name: "leaf1", topology_type: "PHYSICAL", status: "AVAILABLE" },
        },
      ],
      edges: [],
      notes: "",
      file_summaries: [],
    } as unknown as AIGenerateResponse;
  }

  async function commitProposal() {
    act(() => (aiDialogProps.current?.onProposal as (r: AIGenerateResponse) => void)(proposal()));
    await screen.findByText(/Lab from AI/);
    expect(nodeIds()).toContain("n-saved");
    expect(nodeIds().length).toBeGreaterThan(1);
    act(() =>
      (aiCommitProps.current?.onCommitted as (r: { topology_id: string }) => void)({
        topology_id: NEW_TOPO_ID,
      }),
    );
  }

  it("after an AI commit it opens the new topology without asking, though the proposal made the canvas dirty", async () => {
    await openEditor();
    await commitProposal();
    expect(await screen.findByText("Committed topology")).toBeInTheDocument();
    expect(where()).toBe(`/topology/${NEW_TOPO_ID}`);
    expect(question()).not.toBeInTheDocument();
  });

  it("after an AI commit it still asks when a node was moved here", async () => {
    await openEditor();
    act(() =>
      useTopologyStore.setState({
        nodes: useTopologyStore
          .getState()
          .nodes.map((n) => (n.id === "n-saved" ? { ...n, position: { x: 50, y: 0 } } : n)),
      }),
    );
    await commitProposal();
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    expect(where()).toBe(`/topology/${TOPO_ID}`);
  });

  it("after an AI commit it still asks when other edits are unsaved here", async () => {
    await openEditor();
    addNode();
    await commitProposal();
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    expect(where()).toBe(`/topology/${TOPO_ID}`);
    expect(nodeIds()).toEqual(["n-saved", "n-added"]);
  });
});

describe("TopologyEditorPage unsaved changes: signing out (issue #1342)", () => {
  it("a session that ends under AuthGuard goes to /login without asking", async () => {
    await openEditor({ authGuard: true });
    addNode();
    await waitFor(() => expect(beforeUnloadPrevented()).toBe(true));
    act(() => useAuthStore.getState().clearAuth());
    expect(await screen.findByText("login page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    expect(beforeUnloadPrevented()).toBe(false);
  });

  it("signed out with the editor still mounted, nothing is at stake (the store was emptied)", async () => {
    await openEditor();
    addNode();
    act(() => useAuthStore.getState().clearAuth());
    expect(nodeIds()).toEqual([]);
    act(() => void navRef.current!("/login"));
    expect(await screen.findByText("login page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });
});

describe("TopologyEditorPage unsaved changes: live edit (issue #1342)", () => {
  const RES_ID = "res-unsaved-1";

  it("never asks: the fork's draft autosaves, and leaving flushes the last edit", async () => {
    const draftPuts: CanvasData[] = [];
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, () =>
        HttpResponse.json({
          id: "fork-1",
          reservation_id: RES_ID,
          parent_topology_id: TOPO_ID,
          parent_version_id: null,
          status: "ACTIVE",
          canvas_data: SAVED_CANVAS,
          created_at: "2026-06-01T00:00:00Z",
          updated_at: "2026-06-01T00:00:00Z",
          connections: [],
          versions: [],
          draft_restored_from_id: null,
        }),
      ),
      http.get(`/api/reservations/${RES_ID}`, () =>
        HttpResponse.json({
          id: RES_ID,
          user_id: "u",
          owner_name: "u",
          device_ids: ["d-saved"],
          topology_id: TOPO_ID,
          topology_type: "PHYSICAL",
          purpose: "live",
          start_time: "2026-06-01T00:00:00Z",
          end_time: "2026-06-02T00:00:00Z",
          status: "ACTIVE",
          created_at: "2026-05-01T00:00:00Z",
        }),
      ),
      http.put(`/api/reservations/${RES_ID}/fork/canvas`, async ({ request }) => {
        draftPuts.push(((await request.json()) as { canvas_data: CanvasData }).canvas_data);
        return HttpResponse.json({ invalid_edges: [] });
      }),
    );
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}?reservationId=${RES_ID}`]}>
          <Routes>
            <Route path="/topology/:id" element={<TopologyEditorPage />} />
            <Route path="/reservations" element={<p>reservations page</p>} />
          </Routes>
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    await screen.findByRole("button", { name: "Commit to reservation" });
    await waitForCanvasReady();
    addNode();
    expect(beforeUnloadPrevented()).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(await screen.findByText("reservations page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
    await waitFor(() =>
      expect(draftPuts[draftPuts.length - 1]?.nodes.map((n) => n.id)).toEqual(["n-saved", "n-added"]),
    );
  });
});

// Issue #1660, owner decision: a navigation held while the canvas was unsaved
// goes where the user clicked once the page reads clean with no answer from
// the user, and the question closes.
describe("TopologyEditorPage unsaved changes: a held navigation when the page turns clean (issue #1660)", () => {
  // The Save's PUT waits until the test releases it; it then answers what it
  // stored, or 500 when `fails`.
  function holdSave({ fails = false } = {}): () => void {
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
        const body = (await request.json()) as { canvas_data: CanvasData };
        puts.push(body.canvas_data);
        await gate;
        if (fails) return HttpResponse.json({ detail: "boom" }, { status: 500 });
        stored = body.canvas_data;
        return HttpResponse.json({ ...TOPOLOGY, canvas_data: body.canvas_data });
      }),
    );
    return release;
  }

  it("a Save in flight, then a nav click: the question opens, and once the Save lands the user is where they clicked", async () => {
    const releaseSave = holdSave();
    await openEditor();
    addNode();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();
    expect(where()).toBe(`/topology/${TOPO_ID}`);

    releaseSave();
    expect(await screen.findByText("reservations page")).toBeInTheDocument();
    expect(where()).toBe("/reservations");
    expect(question()).not.toBeInTheDocument();
    expect(stored.nodes.map((n) => n.id)).toEqual(["n-saved", "n-added"]);
  });

  it("a Save in flight that fails, then a nav click: the question stays open and Keep editing keeps the edit", async () => {
    const releaseSave = holdSave({ fails: true });
    await openEditor();
    addNode();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: "Reservations nav" }));
    const dialog = await screen.findByRole("dialog", QUESTION);

    releaseSave();
    await waitFor(() => expect(screen.getByRole("button", { name: "Save" })).toBeEnabled());
    expect(where()).toBe(`/topology/${TOPO_ID}`);
    expect(question()).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    await waitFor(() => expect(question()).not.toBeInTheDocument());
    expect(nodeIds()).toEqual(["n-saved", "n-added"]);
    expect(stored).toBe(SAVED_CANVAS);
  });

  it("a Save in flight, then a version preview and Back: once the Save lands the user is on the list", async () => {
    const releaseSave = holdSave();
    await openEditor();
    addNode();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(puts).toHaveLength(1));
    await openHistory();
    fireEvent.click(within(v1Row()).getByRole("button", { name: "View" }));
    await screen.findByRole("button", { name: /Exit preview \(v1\)/ });
    // The edit kept for Exit is still unsaved while the Save is in flight.
    fireEvent.click(screen.getByRole("button", { name: "Back" }));
    expect(await screen.findByRole("dialog", QUESTION)).toBeInTheDocument();

    releaseSave();
    expect(await screen.findByText("topology list page")).toBeInTheDocument();
    expect(question()).not.toBeInTheDocument();
  });
});
