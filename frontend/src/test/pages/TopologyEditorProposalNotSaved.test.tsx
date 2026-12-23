import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Routes, Route } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeChangeset, type Node } from "@xyflow/react";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryDataRouter } from "../dataRouter";
import type { AIGenerateResponse } from "@/types/ai.types";
import type { CanvasData, CanvasNodeData, LayerEdgeData } from "@/types/topology.types";

// Issue #2228: a device or line of an AI proposal under review is in no canvas and no
// device list the editor sends, on any path, until Modify makes it an ordinary item;
// and no stored canvas opens with an item shown as proposed. Through the real page,
// store, and hooks, with the requests read at the network.

const { toastError, toastSuccess, toastCustom } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastCustom: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastSuccess(msg), {
    error: toastError,
    success: toastSuccess,
    custom: toastCustom,
    dismiss: vi.fn(),
  }),
}));

vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: ({ children }: { children?: React.ReactNode }) => (
      <div data-testid="react-flow">{children}</div>
    ),
    Background: () => null,
    Controls: () => null,
    MiniMap: () => null,
  };
});

// Inventory answers what the canvas holds; the ids it was asked for are kept.
const hydratedDeviceIds = vi.hoisted(() => ({ current: [] as string[][] }));
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (canvas: CanvasData) => {
      hydratedDeviceIds.current.push(
        canvas.nodes.map((n) => (n.data as { device?: { id: string } }).device?.id ?? ""),
      );
      return Promise.resolve(canvas);
    },
  };
});

const browserProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: (props: Record<string, unknown>) => {
    browserProps.current = props;
    return null;
  },
}));

const aiDialogProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: Record<string, unknown>) => {
    aiDialogProps.current = props;
    return null;
  },
}));
const reserveProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/reservations/CreateReservationModal", () => ({
  CreateReservationModal: (props: Record<string, unknown>) => {
    reserveProps.current = props;
    return null;
  },
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { FORK_AUTOSAVE_DELAY_MS } from "@/hooks/useForkAutosave";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";

const realSetTimeout = globalThis.setTimeout;
const TOPO_ID = "topo-2228";
const RES_ID = "res-2228";
const EDITED = { x: 40, y: 40 };

function deviceNode(id: string, deviceId: string, data: Record<string, unknown> = {}): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id: deviceId, name: `name-${deviceId}`, topology_type: "PHYSICAL", status: "AVAILABLE" },
      label: `name-${deviceId}`,
      topologyType: "PHYSICAL",
      ...data,
    } as unknown as CanvasNodeData,
  };
}

function line(id: string, source: string, target: string, data: Partial<LayerEdgeData> = {}) {
  return { id, source, target, type: "layerEdge", data: { layer: "L1", ...data } as LayerEdgeData };
}

function canvasOf(nodes: Node<CanvasNodeData>[], edges: CanvasData["edges"] = []): CanvasData {
  return { nodes, edges, selectedEdgeLayer: "L2" };
}

const OWN = deviceNode("n-own", "d-own");
// A canvas as a save before #2228 left it: a proposed device and element, the
// proposal's own line, and a line a person drew to the proposed device.
const STORED_WITH_PROPOSAL = canvasOf(
  [
    OWN,
    deviceNode("n-ai", "d-ai", { isProposal: true }),
    {
      id: "n-ai-el",
      type: "networkElementNode",
      position: { x: 0, y: 90 },
      data: { element: { id: "el", element_type: "subnet", label: "lab net", attrs: {} }, isProposal: true } as unknown as CanvasNodeData,
    },
  ],
  [line("e-ai", "n-ai", "n-ai-el", { isProposal: true }), line("e-drawn", "n-own", "n-ai")],
);

interface Sent {
  drafts: CanvasData[];
  forkSaves: CanvasData[];
  patches: { device_ids: string[] }[];
  topologySaves: CanvasData[];
}

function serve({
  stored = canvasOf([OWN]),
  forkStatus = "ACTIVE",
  bookedIds = ["d-own"],
  draftAnswer = () => Promise.resolve(),
}: {
  stored?: CanvasData;
  forkStatus?: string;
  bookedIds?: string[];
  draftAnswer?: () => Promise<void>;
} = {}): Sent {
  const sent: Sent = { drafts: [], forkSaves: [], patches: [], topologySaves: [] };
  const version = { id: "v-1", version_number: 1, restored_from_id: null, created_at: "2026-06-01T00:00:00Z" };
  const versionCanvas = canvasOf([deviceNode("n-v1", "d-v1")]);
  const reservation = {
    id: RES_ID,
    user_id: "u",
    owner_name: "u",
    device_ids: bookedIds,
    topology_id: TOPO_ID,
    topology_type: "PHYSICAL",
    purpose: "ghosts",
    start_time: "2026-06-01T00:00:00Z",
    end_time: "2026-06-02T00:00:00Z",
    status: "ACTIVE",
    created_at: "2026-05-01T00:00:00Z",
  };
  let topology = {
    id: TOPO_ID,
    name: "Ghost topology",
    created_by: "u",
    owner_name: "u",
    created_at: "2026-05-01T00:00:00Z",
    updated_at: "2026-05-01T00:00:00Z",
    revision: 1,
    canvas_data: stored,
  };
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
    http.get("/api/inventory/templates", () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 })),
    http.post("/api/cabling/pathfind/batch", async ({ request }) => {
      const { pairs } = (await request.json()) as { pairs: unknown[] };
      return HttpResponse.json({ results: pairs.map(() => ({ reachable: false, hop_count: null, paths: [] })) });
    }),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(topology)),
    http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
      const { canvas_data } = (await request.json()) as { canvas_data: CanvasData };
      sent.topologySaves.push(canvas_data);
      topology = { ...topology, revision: topology.revision + 1, canvas_data };
      return HttpResponse.json(topology);
    }),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({
        items: [{ ...version, topology_id: TOPO_ID, name: "Ghost topology", description: "first save", created_by: "u", author_name: "u" }],
        total: 1,
        skip: 0,
        limit: 200,
      }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions/v-1`, () =>
      HttpResponse.json({ ...version, topology_id: TOPO_ID, name: "Ghost topology", canvas_data: versionCanvas }),
    ),
    http.get(`/api/reservations/${RES_ID}`, () => HttpResponse.json(reservation)),
    http.patch(`/api/reservations/${RES_ID}`, async ({ request }) => {
      sent.patches.push((await request.json()) as { device_ids: string[] });
      return HttpResponse.json(reservation);
    }),
    http.get(`/api/reservations/${RES_ID}/fork`, () =>
      HttpResponse.json({
        id: "fork-1",
        reservation_id: RES_ID,
        parent_topology_id: TOPO_ID,
        parent_version_id: null,
        status: forkStatus,
        canvas_data: stored,
        created_at: "2026-06-01T00:00:00Z",
        updated_at: "2026-06-01T00:00:00Z",
        connections: [],
        versions: [{ ...version, fork_id: "fork-1" }],
        draft_restored_from_id: null,
      }),
    ),
    http.get(`/api/reservations/${RES_ID}/fork/versions/v-1`, () =>
      HttpResponse.json({ ...version, fork_id: "fork-1", canvas_data: versionCanvas }),
    ),
    http.put(`/api/reservations/${RES_ID}/fork/canvas`, async ({ request }) => {
      sent.drafts.push(((await request.json()) as { canvas_data: CanvasData }).canvas_data);
      await draftAnswer();
      return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: null });
    }),
    http.post(`/api/reservations/${RES_ID}/fork/save`, async ({ request }) => {
      sent.forkSaves.push(((await request.json()) as { canvas_data: CanvasData }).canvas_data);
      return HttpResponse.json({ fork_id: "fork-1", version_number: 2, released: [], built: [], unchanged_count: 0 });
    }),
  );
  return sent;
}

async function open(path: "live" | "plain") {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter
        initialEntries={[`/topology/${TOPO_ID}${path === "live" ? `?reservationId=${RES_ID}` : ""}`]}
      >
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
          <Route path="*" element={<div>another page</div>} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  await waitForCanvasReady();
  return view;
}

const store = () => useTopologyStore.getState();
const nodeOfDevice = (deviceId: string) =>
  store().nodes.find((n) => (n.data as { device?: { id: string } }).device?.id === deviceId);
const idsOf = (canvas: CanvasData) => canvas.nodes.map((n) => n.id);
const leftOutToasts = () => toastError.mock.calls.map(([m]) => toastText(m)).filter((t) => t.startsWith("Left off"));
const wait = (ms: number) => act(() => new Promise((resolve) => realSetTimeout(resolve, ms)));

// Two devices, an element, and the lines between them.
function propose(onProposal = aiDialogProps.current?.onProposal) {
  act(() =>
    (onProposal as (r: AIGenerateResponse) => void)({
      purpose: "Lab from AI",
      devices: ["d-p1", "d-p2"].map((id) => ({
        role: id,
        device: { id, name: `name-${id}`, topology_type: "PHYSICAL", status: "AVAILABLE" },
      })),
      elements: [{ role: "net", element_type: "subnet", label: "net", attrs: {} }],
      edges: [
        { source_role: "d-p1", target_role: "d-p2", layer: "L1" },
        { source_role: "d-p1", target_role: "net", layer: "L2" },
      ],
      notes: "",
      file_summaries: [],
    } as unknown as AIGenerateResponse),
  );
  expect(screen.getByText(/Lab from AI/)).toBeInTheDocument();
  expect(store().nodes.filter((n) => n.data.isProposal)).toHaveLength(3);
}

function moveOwnNode() {
  act(() =>
    store().onNodesChange(
      new NodeChangeset<Node<CanvasNodeData>>([
        { id: "n-own", type: "position", position: EDITED, dragging: false },
      ]),
    ),
  );
}

const draftSent = (sent: Sent, count = 1) =>
  waitFor(() => expect(sent.drafts).toHaveLength(count), { timeout: FORK_AUTOSAVE_DELAY_MS + 3000 });

function unloadAsks(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

beforeEach(() => {
  hydratedDeviceIds.current = [];
  reserveProps.current = null;
  useAuthStore.setState({ isAuthenticated: true });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ isAuthenticated: false });
});

describe("live edit saves nothing of a proposal under review (issue #2228)", () => {
  it("an edit made during the review is saved without the proposal", async () => {
    const sent = serve();
    await open("live");
    propose();
    moveOwnNode();
    await draftSent(sent);
    expect(idsOf(sent.drafts[0])).toEqual(["n-own"]);
    expect(sent.drafts[0].nodes[0].position).toEqual(EDITED);
    expect(sent.drafts[0].edges).toEqual([]);
  });

  it("a proposal on its own is not an edit: no draft past the delay, and none on leaving", async () => {
    const sent = serve();
    const { unmount } = await open("live");
    propose();
    await wait(FORK_AUTOSAVE_DELAY_MS + 500);
    expect(sent.drafts).toEqual([]);
    unmount();
    await wait(200);
    expect(sent.drafts).toEqual([]);
  }, 15000);

  it("leaving during a review sends the edit alone", async () => {
    const sent = serve();
    const { unmount } = await open("live");
    propose();
    moveOwnNode();
    unmount();
    await draftSent(sent);
    expect(idsOf(sent.drafts[0])).toEqual(["n-own"]);
    expect(sent.drafts[0].edges).toEqual([]);
  });

  it("a line drawn to a proposed device is not sent, and Reject takes it off with the device", async () => {
    const sent = serve();
    await open("live");
    propose();
    act(() =>
      store().addEnrichedEdge(
        { source: "n-own", target: nodeOfDevice("d-p1")!.id, sourceHandle: null, targetHandle: null },
        { layer: "L1" },
      ),
    );
    moveOwnNode();
    await draftSent(sent);
    expect(sent.drafts[0].edges).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
    expect(store().edges).toEqual([]);
  });

  it("Reject while a draft PUT is out leaves no proposed item stored", async () => {
    let answer = () => {};
    const held = new Promise<void>((resolve) => (answer = resolve));
    const sent = serve({ draftAnswer: () => held });
    await open("live");
    propose();
    moveOwnNode();
    await draftSent(sent);
    fireEvent.click(screen.getByRole("button", { name: "Reject" }));
    await act(async () => answer());
    // The bar is back and says the draft on the server is the canvas on screen.
    await screen.findByText(/Draft saved/);
    expect(idsOf(sent.drafts[sent.drafts.length - 1])).toEqual(store().nodes.map((n) => n.id));
    expect(idsOf(sent.drafts[0])).toEqual(["n-own"]);
  });

  it("Modify makes the next draft hold the items, without the mark", async () => {
    const sent = serve();
    await open("live");
    propose();
    fireEvent.click(screen.getByRole("button", { name: "Modify" }));
    await draftSent(sent);
    const [draft] = sent.drafts;
    expect(draft.nodes).toHaveLength(4);
    expect(draft.edges).toHaveLength(2);
    expect([...draft.nodes, ...draft.edges].filter((item) => item.data?.isProposal)).toEqual([]);
  });

  it.each([
    ["the reservation does not hold", ["d-own"]],
    ["an earlier Commit booked", ["d-own", "d-ai"]],
  ])(
    "a stored draft with a proposed device %s opens without it, says so, and Commit books and stores none of it",
    async (_label, bookedIds) => {
      const sent = serve({ stored: STORED_WITH_PROPOSAL, bookedIds });
      await open("live");
      expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
      expect(store().edges).toEqual([]);
      expect(hydratedDeviceIds.current).toEqual([["d-own"]]);
      expect(leftOutToasts()).toEqual([
        "Left off the canvas, with every line on them: \u2068name-d-ai\u2069, \u2068lab net\u2069. " +
          "They came from an AI proposal that was never accepted. " +
          "Add back any you want to keep before the next Commit, which stores the canvas as shown.",
      ]);

      const commit = await screen.findByRole("button", { name: "Commit to reservation" });
      await waitFor(() => expect(commit).toBeEnabled());
      expect(sent.drafts).toEqual([]);
      fireEvent.click(commit);
      await waitFor(() => expect(sent.patches).toHaveLength(1));
      expect(sent.patches).toEqual([{ device_ids: ["d-own"] }]);
      expect(sent.forkSaves.map(idsOf)).toEqual([["n-own"]]);
      expect(sent.forkSaves[0].edges).toEqual([]);
    },
  );

  it("an as-built record with proposed items opens without them and says so, with nothing to do", async () => {
    serve({ stored: STORED_WITH_PROPOSAL, forkStatus: "ARCHIVED" });
    await open("live");
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
    expect(leftOutToasts()).toEqual([
      "Left off the canvas, with every line on them: \u2068name-d-ai\u2069, \u2068lab net\u2069. " +
        "They came from an AI proposal that was never accepted.",
    ]);
  });

  it("a version preview opened and left during a review keeps the review, its bar, and the draft", async () => {
    const sent = serve();
    await open("live");
    propose();
    const reviewed = store().nodes.map((n) => n.id);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-v1"]));
    // The version draws as a ghost, but nothing in it is proposed, and the bar that
    // decides on the proposal is not offered over it.
    expect(store().nodes[0].data).toMatchObject({ isPreview: true });
    expect(store().nodes[0].data).not.toHaveProperty("isProposal");
    expect(screen.queryByText(/Lab from AI/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(reviewed));
    expect(store().nodes.filter((n) => n.data.isProposal)).toHaveLength(3);
    expect(store().edges).toHaveLength(2);
    expect(screen.getByText(/Lab from AI/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Modify" }));
    await draftSent(sent);
    expect(idsOf(sent.drafts[0])).toEqual(reviewed);
  });

  it("a diff with the current draft during a review compares the draft, not the proposal and not an empty canvas", async () => {
    serve();
    await open("live");
    propose();
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Diff" }));
    fireEvent.click(screen.getByRole("button", { name: "Compare" }));
    await screen.findByText("COMPARING VERSIONS");
    // The panel lists the draft's own device as added since version 1, and no other.
    const panel = screen.getByRole("complementary", { name: "Fork version history panel" });
    expect(await within(panel).findByText(/name-d-own/)).toBeInTheDocument();
    expect(within(panel).queryByText(/name-d-p/)).not.toBeInTheDocument();
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]));
    fireEvent.click(screen.getAllByRole("button", { name: /Exit diff/ })[0]);
    await waitFor(() => expect(store().nodes.filter((n) => n.data.isProposal)).toHaveLength(3));
  });

  it("a proposal that arrives over a preview opened since ends the preview and lands on the live canvas", async () => {
    const sent = serve();
    await open("live");
    // The callback the dialog holds is the one from when Generate was pressed.
    const heldByDialog = aiDialogProps.current?.onProposal;
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-v1"]));
    propose(heldByDialog);
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
    expect(store().nodes.filter((n) => !n.data.isProposal).map((n) => n.id)).toEqual(["n-own"]);
    moveOwnNode();
    await draftSent(sent);
    expect(idsOf(sent.drafts[0])).toEqual(["n-own"]);
  });
});

describe("the plain editor sends nothing of a proposal under review (issue #2228)", () => {
  it("a proposal is not an unsaved change, Save leaves it out and the review goes on, and Modify is a change", async () => {
    const sent = serve();
    await open("plain");
    propose();
    expect(unloadAsks()).toBe(false);
    moveOwnNode();
    expect(unloadAsks()).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.topologySaves).toHaveLength(1));
    expect(idsOf(sent.topologySaves[0])).toEqual(["n-own"]);
    expect(sent.topologySaves[0].edges).toEqual([]);
    await waitFor(() => expect(unloadAsks()).toBe(false));
    expect(store().nodes.filter((n) => n.data.isProposal)).toHaveLength(3);
    fireEvent.click(screen.getByRole("button", { name: "Modify" }));
    expect(unloadAsks()).toBe(true);
  });

  it("the Reserve count, the booking, and the check of its lines leave the proposal out; the palette does not", async () => {
    serve();
    await open("plain");
    propose();
    act(() =>
      store().addEnrichedEdge(
        { source: "n-own", target: nodeOfDevice("d-p1")!.id, sourceHandle: null, targetHandle: null },
        { layer: "L1" },
      ),
    );
    // No cable path to the proposed device: the drawn line is red.
    await waitFor(() => expect(store().edges.some((e) => e.data?.pathValid === false)).toBe(true));
    const reserve = screen.getByRole("button", { name: "Reserve Topology (1 device)" });
    expect(reserve).toBeEnabled();
    fireEvent.click(reserve);
    expect(reserveProps.current?.deviceIds).toEqual(["d-own"]);
    expect(browserProps.current?.canvasDeviceIds).toEqual(["d-own", "d-p1", "d-p2"]);
    fireEvent.click(screen.getByRole("button", { name: "Modify" }));
    expect(screen.getByRole("button", { name: "Reserve Topology (3 devices)" })).toBeDisabled();
  });

  it("a stored topology with proposed items opens without them, says so, reads clean, and Save stores it without them", async () => {
    const sent = serve({ stored: STORED_WITH_PROPOSAL });
    await open("plain");
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
    expect(leftOutToasts()).toEqual([
      "Left off the canvas, with every line on them: \u2068name-d-ai\u2069, \u2068lab net\u2069. " +
        "They came from an AI proposal that was never accepted. " +
        "Add back any you want to keep, and save the topology before you reserve it.",
    ]);
    expect(unloadAsks()).toBe(false);
    expect(screen.getByRole("button", { name: "Reserve Topology (1 device)" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(sent.topologySaves).toHaveLength(1));
    expect(idsOf(sent.topologySaves[0])).toEqual(["n-own"]);
    expect(sent.topologySaves[0].edges).toEqual([]);
  });

  // The two other ways a stored topology lands on the plain canvas.
  it.each(["Restore", "Reload"])("a canvas a %s puts on screen is loaded the same way", async (landing) => {
    serve();
    await open("plain");
    const changed = { id: TOPO_ID, name: "Ghost topology", revision: 7, canvas_data: STORED_WITH_PROPOSAL };
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(changed)),
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () => HttpResponse.json(changed)),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json(
          { detail: { error: "topology_changed", message: "changed", current_revision: 7 } },
          { status: 409 },
        ),
      ),
    );
    if (landing === "Restore") {
      fireEvent.click(screen.getByRole("button", { name: "History" }));
      const row = (await screen.findByText("first save")).closest("div.px-4") as HTMLElement;
      fireEvent.click(within(row).getByRole("button", { name: "Restore" }));
      const dialog = screen.getByText("Restore version v1").closest("dialog") as HTMLElement;
      fireEvent.click(within(dialog).getByText("Restore", { selector: "button" }));
    } else {
      fireEvent.click(screen.getByRole("button", { name: "Save" }));
      const heading = await screen.findByText("Topology changed");
      fireEvent.click(within(heading.closest("dialog") as HTMLElement).getByText("Reload", { selector: "button" }));
    }
    await waitFor(() => expect(leftOutToasts()).toHaveLength(1));
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
    expect(store().edges).toEqual([]);
    expect(unloadAsks()).toBe(false);
  });

  it("a proposal is judged against the canvas as it is when it arrives, not when Generate was pressed", async () => {
    serve();
    await open("plain");
    const heldByDialog = aiDialogProps.current?.onProposal as (r: AIGenerateResponse) => void;
    act(() => store().addDeviceNode(deviceNode("n-dropped", "d-p1")));
    act(() =>
      heldByDialog({
        purpose: "Lab from AI",
        devices: [{ role: "r", device: { id: "d-p1", name: "x", topology_type: "PHYSICAL", status: "AVAILABLE" } }],
        edges: [],
        notes: "",
        file_summaries: [],
      } as unknown as AIGenerateResponse),
    );
    expect(toastError).toHaveBeenCalledWith("AI picked 1 device(s) already on the canvas; proposal discarded");
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-dropped"]);
  });

  it("a stored canvas with nothing proposed says nothing", async () => {
    serve();
    await open("plain");
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a version preview opened and left during a review keeps the review and its bar", async () => {
    serve();
    await open("plain");
    propose();
    const reviewed = store().nodes.map((n) => n.id);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const row = (await screen.findByText("first save")).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "View" }));
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-v1"]));
    expect(screen.queryByText(/Lab from AI/)).not.toBeInTheDocument();
    expect(unloadAsks()).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: /Exit preview/ }));
    expect(store().nodes.map((n) => n.id)).toEqual(reviewed);
    expect(store().nodes.filter((n) => n.data.isProposal)).toHaveLength(3);
    expect(screen.getByText(/Lab from AI/)).toBeInTheDocument();
  });

  it("a proposal that arrives over a preview opened since ends the preview and lands on the live canvas", async () => {
    serve();
    await open("plain");
    const heldByDialog = aiDialogProps.current?.onProposal;
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const row = (await screen.findByText("first save")).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "View" }));
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-v1"]));
    propose(heldByDialog);
    expect(screen.queryByRole("button", { name: /Exit preview/ })).not.toBeInTheDocument();
    expect(store().nodes.filter((n) => !n.data.isProposal).map((n) => n.id)).toEqual(["n-own"]);
  });
});
