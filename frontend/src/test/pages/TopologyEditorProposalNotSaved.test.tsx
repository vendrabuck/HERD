import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Routes, Route } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeChangeset, type Node } from "@xyflow/react";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryDataRouter } from "../dataRouter";
import type { AIGenerateResponse } from "@/types/ai.types";
import type { User } from "@/types/auth.types";
import type { CanvasData, CanvasNodeData, LayerEdgeData } from "@/types/topology.types";

// Issue #2228: a device or line of an AI proposal under review is in no canvas and no
// device list the editor sends, on any path, until Modify makes it an ordinary item;
// and no stored canvas opens with an item shown as proposed. Through the real page,
// store, and hooks, with the requests read at the network.

const { toastError, toastSuccess, toastCustom, toastDismiss } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastCustom: vi.fn(),
  toastDismiss: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastSuccess(msg), {
    error: toastError,
    success: toastSuccess,
    custom: toastCustom,
    dismiss: toastDismiss,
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

// Inventory answers what the canvas holds, once `inventoryAnswer` settles; the ids it
// was asked for are kept.
const hydratedDeviceIds = vi.hoisted(() => ({ current: [] as string[][] }));
const inventoryAnswer = vi.hoisted(() => ({ current: Promise.resolve() as Promise<void> }));
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (canvas: CanvasData) => {
      hydratedDeviceIds.current.push(
        canvas.nodes.map((n) => (n.data as { device?: { id: string } }).device?.id ?? ""),
      );
      return inventoryAnswer.current.then(() => canvas);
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

// What a Save during a review left before #2228, once booked: a device the person
// placed, a proposed one, and the line they drew between the two, which is wired.
const BOOKED_WITH_PROPOSAL = canvasOf(
  [OWN, deviceNode("n-ai", "d-ai", { isProposal: true })],
  [line("e-drawn", "n-own", "n-ai")],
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
  reservationAnswer = () => Promise.resolve(),
  reachable = false,
}: {
  stored?: CanvasData;
  forkStatus?: string;
  bookedIds?: string[];
  draftAnswer?: () => Promise<void>;
  // Settles before each read of the reservation answers; a Response is the answer.
  reservationAnswer?: () => Promise<Response | void>;
  reachable?: boolean;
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
      return HttpResponse.json({ results: pairs.map(() => ({ reachable, hop_count: reachable ? 1 : null, paths: [] })) });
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
    http.get(
      `/api/reservations/${RES_ID}`,
      async () => (await reservationAnswer()) ?? HttpResponse.json(reservation),
    ),
    // As RES-PATCH-8: a changed device set must hold every device the parent topology
    // names, and here it names those booked.
    http.patch(`/api/reservations/${RES_ID}`, async ({ request }) => {
      const patch = (await request.json()) as { device_ids: string[] };
      sent.patches.push(patch);
      const missing = bookedIds.filter((id) => !patch.device_ids.includes(id));
      return missing.length === 0
        ? HttpResponse.json(reservation)
        : HttpResponse.json(
            { detail: { error: "topology_device_not_member", device_ids: missing } },
            { status: 400 },
          );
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

async function open(path: "live" | "plain", cachedDeviceIds?: string[]) {
  const view = mount(path, cachedDeviceIds);
  await waitForCanvasReady();
  return view;
}

// `cachedDeviceIds`: the reservation was read a moment ago, with this device set, and
// the page counts that copy as fresh, as the app does for 30 seconds.
function mount(path: "live" | "plain", cachedDeviceIds?: string[]) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 }, mutations: { retry: false } },
  });
  if (cachedDeviceIds) {
    client.setQueryData(["reservations", RES_ID], { id: RES_ID, status: "ACTIVE", device_ids: cachedDeviceIds });
  }
  return render(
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
}

const store = () => useTopologyStore.getState();
const nodeOfDevice = (deviceId: string) =>
  store().nodes.find((n) => (n.data as { device?: { id: string } }).device?.id === deviceId);
const idsOf = (canvas: CanvasData) => canvas.nodes.map((n) => n.id);
const leftOutToasts = (start = "Left off") =>
  toastError.mock.calls.map(([m]) => toastText(m)).filter((t) => t.startsWith(start));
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

// A Commit, up to the answer to its last request, the device set PATCH.
async function commitAndWait(sent: Sent) {
  const commit = await screen.findByRole("button", { name: "Commit to reservation" });
  await waitFor(() => expect(commit).toBeEnabled());
  fireEvent.click(commit);
  await waitFor(() => expect(sent.patches).toHaveLength(1));
  await waitFor(() => expect(commit).toBeEnabled());
}

async function viewStoredVersion() {
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  const row = (await screen.findByText("first save")).closest("div.px-4") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name: "View" }));
  await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-v1"]));
}

const previewMarks = (canvas: CanvasData) =>
  [...canvas.nodes, ...canvas.edges].filter((item) => item.data && "isPreview" in item.data);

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
  inventoryAnswer.current = Promise.resolve();
  reserveProps.current = null;
  useAuthStore.setState({ isAuthenticated: true });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ isAuthenticated: false, user: null });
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

  it("a stored draft with a proposed device the reservation does not hold opens without it, says so, and Commit books and stores none of it", async () => {
    const sent = serve({ stored: STORED_WITH_PROPOSAL });
    await open("live");
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
    expect(store().edges).toEqual([]);
    expect(hydratedDeviceIds.current).toEqual([["d-own"]]);
    expect(leftOutToasts()).toEqual([
      "Left off the canvas, with every line on them: \u2068name-d-ai\u2069, \u2068lab net\u2069. " +
        "They were marked as part of an AI proposal that was never accepted. " +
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
  });

  it("a proposed device the reservation holds opens as an ordinary one with the line drawn to it, and a Commit changes nothing", async () => {
    const sent = serve({ stored: BOOKED_WITH_PROPOSAL, bookedIds: ["d-own", "d-ai"], reachable: true });
    await open("live");
    await commitAndWait(sent);
    expect(idsOf(sent.forkSaves[0])).toEqual(["n-own", "n-ai"]);
    expect(sent.forkSaves[0].edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(sent.forkSaves[0].nodes.filter((n) => n.data.isProposal)).toEqual([]);
    expect(sent.patches).toEqual([{ device_ids: ["d-own", "d-ai"] }]);
    // Nothing was left out and nothing refused.
    expect(toastError).not.toHaveBeenCalled();
  });

  const BOTH = ["d-own", "d-ai"];

  it("the canvas waits for the reservation's device set, however late it answers, and the next draft holds the booked device", async () => {
    let answer = () => {};
    const late = new Promise<void>((resolve) => (answer = resolve));
    const sent = serve({ stored: BOOKED_WITH_PROPOSAL, bookedIds: BOTH, reservationAnswer: () => late });
    mount("live");
    await screen.findByText("Loading canvas...");
    await wait(300);
    // The fork has answered; its canvas is neither shown nor open to an edit.
    expect(screen.getByRole("button", { name: "History" })).toBeDisabled();
    expect(store().nodes).toEqual([]);
    expect(hydratedDeviceIds.current).toEqual([]);
    answer();
    await waitForCanvasReady();
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-ai"]);
    moveOwnNode();
    await draftSent(sent);
    expect(idsOf(sent.drafts[0])).toEqual(["n-own", "n-ai"]);
    expect(sent.drafts[0].edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a cached reservation read before the device was booked does not decide", async () => {
    serve({ stored: BOOKED_WITH_PROPOSAL, bookedIds: BOTH });
    await open("live", ["d-own"]);
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-ai"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a device set that cannot be read opens nothing and saves nothing until Retry reads it", async () => {
    let fails = true;
    const sent = serve({
      stored: BOOKED_WITH_PROPOSAL,
      bookedIds: BOTH,
      reservationAnswer: async () => (fails ? HttpResponse.json({ detail: "down" }, { status: 503 }) : undefined),
    });
    mount("live");
    await screen.findByText("Could not load this reservation's devices.", { exact: false });
    expect(store().nodes).toEqual([]);
    fails = false;
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this reservation's devices" }));
    await waitForCanvasReady();
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-ai"]);
    expect(sent.drafts).toEqual([]);
  });

  it("a proposed line between two devices the reservation holds is left out and named, and the devices stay", async () => {
    const stored = canvasOf(BOOKED_WITH_PROPOSAL.nodes, [
      ...BOOKED_WITH_PROPOSAL.edges,
      line("e-ai", "n-ai", "n-own", { isProposal: true }),
    ]);
    serve({ stored, bookedIds: BOTH });
    await open("live");
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-ai"]);
    expect(store().edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(leftOutToasts("Lines left off")).toEqual([
      "Lines left off the canvas: \u2068name-d-ai\u2069 to \u2068name-d-own\u2069. " +
        "They were marked as part of an AI proposal that was never accepted. " +
        "Add back any you want to keep before the next Commit, which stores the canvas as shown.",
    ]);
  });

  it("an admin opening another user's reservation gets its device set, and the held device opens as an ordinary one", async () => {
    useAuthStore.setState({ user: { id: "admin", role: "admin" } as User });
    // The by-id read answers the owner alone; the admin lookup answers the row. The
    // fork answers last, so the read under test is not the page's own, still in flight.
    let byIdReads = 0;
    const lookups: string[] = [];
    let forkAnswer = () => {};
    const held = new Promise<void>((resolve) => (forkAnswer = resolve));
    serve({
      stored: BOOKED_WITH_PROPOSAL,
      bookedIds: BOTH,
      reservationAnswer: async () => {
        byIdReads += 1;
        return HttpResponse.json({ detail: "Reservation not found" }, { status: 404 });
      },
    });
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, () => held.then(() => undefined)),
      http.get("/api/reservations/", ({ request }) => {
        const query = new URL(request.url).searchParams;
        lookups.push(`${query.get("all")} ${query.get("id")}`);
        return HttpResponse.json({
          items: [{ id: RES_ID, user_id: "u", owner_name: "u", device_ids: BOTH, purpose: "ghosts", status: "ACTIVE" }],
          total: 1,
          skip: 0,
          limit: 1,
        });
      }),
    );
    mount("live");
    await screen.findByText(/Editing reservation \(/);
    expect([byIdReads, lookups]).toEqual([1, [`true ${RES_ID}`]]);
    forkAnswer();
    await waitForCanvasReady();
    expect([byIdReads, lookups]).toEqual([2, [`true ${RES_ID}`, `true ${RES_ID}`]]);
    expect(store().nodes.map((n) => [n.id, n.data.isProposal])).toEqual([["n-own", undefined], ["n-ai", false]]);
    expect(store().edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a version preview keeps a proposed device by the set the page has, and reads nothing for it", async () => {
    let reads = 0;
    serve({
      bookedIds: BOTH,
      reservationAnswer: async () => {
        reads += 1;
      },
    });
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/v-1`, () =>
        HttpResponse.json({ id: "v-1", version_number: 1, fork_id: "fork-1", canvas_data: BOOKED_WITH_PROPOSAL }),
      ),
    );
    await open("live");
    await waitFor(() => expect(screen.getByRole("button", { name: "Commit to reservation" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(previewMarks(store()).length).toBeGreaterThan(0));
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-ai"]);
    expect(store().edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(reads).toBe(1);
  });

  it("a Restore in live edit keeps a proposed device the reservation holds", async () => {
    const sent = serve({ bookedIds: BOTH, reachable: true });
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/v-1`, () =>
        HttpResponse.json({ id: "v-1", version_number: 1, fork_id: "fork-1", canvas_data: BOOKED_WITH_PROPOSAL }),
      ),
      http.post(`/api/reservations/${RES_ID}/fork/versions/v-1/restore`, () =>
        HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: "v-1" }),
      ),
    );
    await open("live");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    const dialog = screen.getByText("Restore v1?").closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByText("Restore", { selector: "button" }));
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-ai"]));
    await commitAndWait(sent);
    expect(sent.forkSaves[0].edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(sent.patches).toEqual([{ device_ids: BOTH }]);
    expect(leftOutToasts()).toEqual([]);
  });

  it("a stored preview mark opens as an ordinary item", async () => {
    const mark = { isPreview: true };
    serve({
      stored: canvasOf([deviceNode("n-own", "d-own", mark), deviceNode("n-2", "d-2", mark)], [line("e", "n-own", "n-2", mark)]),
      bookedIds: ["d-own", "d-2"],
    });
    await open("live");
    expect(previewMarks(store())).toEqual([]);
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own", "n-2"]);
    // An ordinary line, so its path is checked, and with no path it blocks the Commit.
    await waitFor(() => expect(store().edges[0].data?.pathValid).toBe(false));
    expect(toastError).not.toHaveBeenCalled();
  });

  it("an as-built record with proposed items opens without them and says so, with nothing to do", async () => {
    serve({ stored: STORED_WITH_PROPOSAL, forkStatus: "ARCHIVED" });
    await open("live");
    expect(store().nodes.map((n) => n.id)).toEqual(["n-own"]);
    expect(leftOutToasts()).toEqual([
      "Left off the canvas, with every line on them: \u2068name-d-ai\u2069, \u2068lab net\u2069. " +
        "They were marked as part of an AI proposal that was never accepted.",
    ]);
  });

  it("an as-built record keeps a proposed device the reservation held, with the line drawn to it", async () => {
    serve({ stored: BOOKED_WITH_PROPOSAL, forkStatus: "ARCHIVED", bookedIds: BOTH });
    await open("live");
    expect(store().nodes.map((n) => [n.id, n.data.isProposal])).toEqual([["n-own", undefined], ["n-ai", false]]);
    expect(store().edges.map((e) => e.id)).toEqual(["e-drawn"]);
    expect(toastError).not.toHaveBeenCalled();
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

  // Between a Restore's answer and the inventory batch the previewed version is still on
  // screen, and Commit is offered (what it stores then is an older question).
  it("a Commit after a Restore from a preview, before inventory answers, stores no preview mark", async () => {
    const sent = serve();
    server.use(
      http.post(`/api/reservations/${RES_ID}/fork/versions/v-1/restore`, () =>
        HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: "v-1" }),
      ),
    );
    await open("live");
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(store().nodes[0]?.data).toMatchObject({ isPreview: true }));
    inventoryAnswer.current = new Promise(() => {});
    fireEvent.click(screen.getByRole("button", { name: "Restore" }));
    const dialog = screen.getByText("Restore v1?").closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByText("Restore", { selector: "button" }));
    fireEvent.click(await screen.findByRole("button", { name: "Commit to reservation" }));
    await waitFor(() => expect(sent.forkSaves).toHaveLength(1));
    expect(idsOf(sent.forkSaves[0])).toEqual(["n-v1"]);
    expect(previewMarks(sent.forkSaves[0])).toEqual([]);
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
        "They were marked as part of an AI proposal that was never accepted. " +
        "Add back any you want to keep, and save the topology before you reserve it, " +
        "or before a reservation you already have of it starts. " +
        "If you cannot save it, clone it, then save and reserve the clone.",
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

  it("an Overwrite pressed after a preview landed stores no preview mark", async () => {
    const sent = serve();
    await open("plain");
    let refuse = () => {};
    const refused = new Promise<void>((resolve) => (refuse = resolve));
    server.use(
      http.put(
        `/api/cabling/topologies/${TOPO_ID}`,
        async () => {
          await refused;
          return HttpResponse.json(
            { detail: { error: "topology_changed", message: "changed", current_revision: 7 } },
            { status: 409 },
          );
        },
        { once: true },
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await viewStoredVersion();
    refuse();
    const dialog = (await screen.findByText("Topology changed")).closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByText("Overwrite", { selector: "button" }));
    await waitFor(() => expect(sent.topologySaves).toHaveLength(1));
    expect(idsOf(sent.topologySaves[0])).toEqual(["n-v1"]);
    expect(previewMarks(sent.topologySaves[0])).toEqual([]);
  });

  it("a second copy of a proposed device is not placed", async () => {
    serve();
    await open("plain");
    propose();
    const before = store().nodes;
    const add = browserProps.current?.onAddToCanvas as (r: unknown) => boolean;
    const device = (id: string) => ({ kind: "device", device: (deviceNode("x", id).data as { device: unknown }).device });
    let placed = true;
    act(() => void (placed = add(device("d-p1"))));
    expect(placed).toBe(false);
    expect(store().nodes).toBe(before);
    act(() => void (placed = add(device("d-other"))));
    expect(placed).toBe(true);
  });

  it("each open replaces the message instead of stacking another", async () => {
    serve({ stored: STORED_WITH_PROPOSAL });
    const first = await open("plain");
    first.unmount();
    await open("plain");
    expect(leftOutToasts()).toHaveLength(2);
    expect(toastError.mock.calls.map(([, options]) => options.id)).toEqual(["left-out-proposal", "left-out-proposal"]);
  });

  it("the message goes when its editor is left, and when a canvas that left nothing out takes its place", async () => {
    const ID = "left-out-proposal";
    serve({ stored: STORED_WITH_PROPOSAL });
    const view = await open("plain");
    expect(leftOutToasts()).toHaveLength(1);
    expect(toastDismiss).not.toHaveBeenCalled();

    // Reload puts a clean canvas in its place, in the same editor.
    const clean = { id: TOPO_ID, name: "Ghost topology", revision: 7, canvas_data: canvasOf([OWN]) };
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(clean)),
      http.put(`/api/cabling/topologies/${TOPO_ID}`, () =>
        HttpResponse.json(
          { detail: { error: "topology_changed", message: "changed", current_revision: 7 } },
          { status: 409 },
        ),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    const heading = await screen.findByText("Topology changed");
    fireEvent.click(within(heading.closest("dialog") as HTMLElement).getByText("Reload", { selector: "button" }));
    await waitFor(() => expect(toastDismiss.mock.calls).toEqual([[ID]]));

    toastDismiss.mockClear();
    view.unmount();
    expect(toastDismiss.mock.calls).toEqual([[ID]]);
    expect(leftOutToasts()).toHaveLength(1);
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
