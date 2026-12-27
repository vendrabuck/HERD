import { http, HttpResponse } from "msw";
import { act, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { Routes, Route } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { EdgeChangeset, NodeChangeset, ReactFlowProvider, type Edge, type Node, type NodeChange } from "@xyflow/react";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryDataRouter } from "../dataRouter";
import type { AIGenerateResponse } from "@/types/ai.types";
import type { CanvasData, CanvasNodeData, LayerEdgeData } from "@/types/topology.types";

// Issues #2241 and #2242: while a stored version (or a diff) is on screen, no write and
// no booking the editor can make acts on it. Through the real page, store, and hooks,
// with every request read at the network.

const { toastError, toastSuccess, toastDismiss } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastDismiss: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastSuccess(msg), {
    error: toastError,
    success: toastSuccess,
    custom: vi.fn(),
    dismiss: toastDismiss,
    remove: vi.fn(),
  }),
}));

const flowProps = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
const controlsProps = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: Record<string, unknown> & { children?: React.ReactNode }) => {
      flowProps.current = props;
      return <div data-testid="react-flow">{props.children}</div>;
    },
    Background: () => null,
    Controls: (props: Record<string, unknown>) => {
      controlsProps.current = props;
      return null;
    },
    MiniMap: () => null,
  };
});

// Inventory answers what the canvas holds, once `inventoryAnswer` settles.
const inventoryAnswer = vi.hoisted(() => ({ current: Promise.resolve() as Promise<void> }));
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (canvas: CanvasData) => inventoryAnswer.current.then(() => canvas),
  };
});
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({ EquipmentBrowser: () => null }));

const aiDialogProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: Record<string, unknown>) => {
    aiDialogProps.current = props;
    return null;
  },
}));
const aiCommitProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AICommitDialog", () => ({
  AICommitDialog: (props: Record<string, unknown>) => {
    aiCommitProps.current = props;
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
import { ALICE, ALICE_NEXT, CAROL, changeAccount, sentBy, signIn, startSignedOut } from "../fixtures/accountChange";
import { waitForCanvasReady } from "../canvasReady";
import { toastText } from "../toastText";
import { NetworkElementNode } from "@/components/topology-editor/nodes/NetworkElementNode";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { FORK_RESTORE_TIMEOUT_MS, releaseForkWrites, trackForkWrite, useReservationForkToEdit } from "@/api/reservations";
import { FORK_AUTOSAVE_DELAY_MS } from "@/hooks/useForkAutosave";
import { resetOnSignOut, stopResetOnSignOut } from "@/queryClient";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";

const realSetTimeout = globalThis.setTimeout;
const TOPO_ID = "topo-2241";
const RES_ID = "res-2241";

function deviceNode(id: string, deviceId: string): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id: deviceId, name: `name-${deviceId}`, topology_type: "PHYSICAL", status: "AVAILABLE" },
      label: `name-${deviceId}`,
      topologyType: "PHYSICAL",
    } as unknown as CanvasNodeData,
  };
}

const canvasOf = (nodes: Node<CanvasNodeData>[]): CanvasData => ({ nodes, edges: [], selectedEdgeLayer: "L2" });

const OWN = canvasOf([deviceNode("n-own", "d-own")]);
// One device more than the person's canvas, so a booking or a save of it shows.
const V1_CANVAS = canvasOf([deviceNode("n-v1", "d-own"), deviceNode("n-v1-extra", "d-extra")]);
const V2_CANVAS = canvasOf([deviceNode("n-v2", "d-v2")]);
// What another person stored while this page was open.
const THEIRS = canvasOf([deviceNode("n-theirs", "d-theirs")]);

interface Put {
  canvas_data: CanvasData;
  expected_revision: number;
}

interface ForkWrite {
  kind: "draft" | "save" | "restore";
  canvas: CanvasData;
  order?: { session_id: string; number: number };
}

function held() {
  let release!: () => void;
  const until = new Promise<void>((resolve) => (release = resolve));
  return { until, release };
}

function serve() {
  const sent = {
    log: [] as string[],
    puts: [] as Put[],
    drafts: [] as CanvasData[],
    forkSaves: [] as CanvasData[],
    patches: [] as { device_ids: string[] }[],
    restores: 0,
    forkReads: 0,
    forkWrites: [] as ForkWrite[],
  };
  // Settled before each answer; a Response is the answer. Replaced by the tests.
  const answer = {
    put: async (): Promise<Response | void> => {},
    draft: async (): Promise<Response | void> => {},
    forkSave: async (): Promise<Response | void> => {},
    restore: async (): Promise<Response | void> => {},
    version: async (): Promise<Response | void> => {},
    forkRead: async (): Promise<Response | void> => {},
    patch: async (): Promise<Response | void> => {},
    reservationRead: async (): Promise<Response | void> => {},
  };
  // The stored draft of the fork. A write stores its canvas as it is answered, unless a
  // newer one of its session is stored: cabling's rule (TOPO-ORDER-1).
  const fork = { canvas: OWN };
  const marks = new Map<string, number>();
  const store = ({ canvas, order }: ForkWrite): Response | undefined => {
    if (order) {
      if (order.number < (marks.get(order.session_id) ?? 0)) {
        return HttpResponse.json(
          { detail: { error: "fork_canvas_superseded", message: "a newer canvas is stored" } },
          { status: 409 },
        );
      }
      marks.set(order.session_id, order.number);
    }
    fork.canvas = canvas;
    return undefined;
  };
  const arrived = async (kind: ForkWrite["kind"], request: Request, restored?: CanvasData) => {
    const body = (await request.json()) as { canvas_data: CanvasData; write_order?: ForkWrite["order"] };
    const write = { kind, canvas: restored ?? body.canvas_data, order: body.write_order };
    sent.forkWrites.push(write);
    return write;
  };
  const forkAnswer = () =>
    HttpResponse.json({
      id: "fork-1",
      reservation_id: RES_ID,
      parent_topology_id: TOPO_ID,
      parent_version_id: null,
      status: "ACTIVE",
      canvas_data: fork.canvas,
      created_at: "2026-06-01T00:00:00Z",
      updated_at: "2026-06-01T00:00:00Z",
      connections: [],
      versions,
      draft_restored_from_id: null,
    });
  let topology = {
    id: TOPO_ID,
    name: "Viewed topology",
    created_by: "u",
    owner_name: "u",
    created_at: "2026-05-01T00:00:00Z",
    updated_at: "2026-05-01T00:00:00Z",
    revision: 1,
    canvas_data: OWN,
  };
  const versions = [
    { id: "v-2", version_number: 2, description: "second save", canvas_data: V2_CANVAS },
    { id: "v-1", version_number: 1, description: "first save", canvas_data: V1_CANVAS },
  ].map((v) => ({
    ...v,
    fork_id: "fork-1",
    topology_id: TOPO_ID,
    name: "Viewed topology",
    created_by: "u",
    author_name: "u",
    restored_from_id: null,
    created_at: "2026-06-01T00:00:00Z",
  }));
  const reservation = {
    id: RES_ID,
    user_id: "u",
    owner_name: "u",
    device_ids: ["d-own"],
    topology_id: TOPO_ID,
    topology_type: "PHYSICAL",
    purpose: "views",
    start_time: "2026-06-01T00:00:00Z",
    end_time: "2026-06-02T00:00:00Z",
    status: "ACTIVE",
    created_at: "2026-05-01T00:00:00Z",
  };
  const readVersion = async ({ params }: { params: Record<string, unknown> }) => {
    const other = await answer.version();
    return other ?? HttpResponse.json(versions.find((v) => v.id === params.version)!);
  };
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
    http.get("/api/inventory/templates", () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 })),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(topology)),
    http.put(`/api/cabling/topologies/${TOPO_ID}`, async ({ request }) => {
      const body = (await request.json()) as Put;
      sent.puts.push(body);
      const other = await answer.put();
      if (other) return other;
      if (body.expected_revision !== topology.revision) return refusal();
      topology = { ...topology, revision: topology.revision + 1, canvas_data: body.canvas_data };
      return HttpResponse.json(topology);
    }),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
      HttpResponse.json({ items: versions, total: 2, skip: 0, limit: 200 }),
    ),
    http.get(`/api/cabling/topologies/${TOPO_ID}/versions/:version`, readVersion),
    http.get(`/api/reservations/${RES_ID}`, async () => (await answer.reservationRead()) ?? HttpResponse.json(reservation)),
    http.patch(`/api/reservations/${RES_ID}`, async ({ request }) => {
      sent.patches.push((await request.json()) as { device_ids: string[] });
      const other = await answer.patch();
      if (other) return other;
      return HttpResponse.json(reservation);
    }),
    http.get(`/api/reservations/${RES_ID}/fork`, async () => {
      sent.forkReads += 1;
      return (await answer.forkRead()) ?? forkAnswer();
    }),
    http.get(`/api/reservations/${RES_ID}/fork/versions/:version`, readVersion),
    http.put(`/api/reservations/${RES_ID}/fork/canvas`, async ({ request }) => {
      const write = await arrived("draft", request);
      sent.drafts.push(write.canvas);
      sent.log.push("draft");
      const other = (await answer.draft()) ?? store(write);
      sent.log.push("draft answered");
      return other ?? HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: null });
    }),
    http.post(`/api/reservations/${RES_ID}/fork/save`, async ({ request }) => {
      const write = await arrived("save", request);
      sent.forkSaves.push(write.canvas);
      const other = (await answer.forkSave()) ?? store(write);
      if (other) return other;
      return HttpResponse.json({ fork_id: "fork-1", version_number: 3, released: [], built: [], unchanged_count: 0 });
    }),
    http.post(`/api/reservations/${RES_ID}/fork/versions/:version/restore`, async ({ params, request }) => {
      sent.restores += 1;
      sent.log.push("restore");
      const write = await arrived("restore", request, versions.find((v) => v.id === params.version)!.canvas_data);
      const other = (await answer.restore()) ?? store(write);
      return other ?? HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: "v-1" });
    }),
  );
  function refusal() {
    return HttpResponse.json(
      { detail: { error: "topology_changed", message: "changed", current_revision: topology.revision } },
      { status: 409 },
    );
  }
  return {
    sent,
    answer,
    fork,
    forkAnswer,
    // A write whose answer the page did not get, or got as a failure, is stored after all.
    storedLate: (write: ForkWrite) => store(write) === undefined,
    // Another person saves the topology: this page's next Save is refused.
    someoneElseSaves: () => {
      topology = { ...topology, revision: topology.revision + 1, canvas_data: THEIRS };
    },
    stored: () => topology,
  };
}

function newClient() {
  return createQueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 }, mutations: { retry: false } },
  });
}

// The page as a navigation shows it. `client` is the tab's query cache, so passing the
// same one again is coming back without a reload.
function mountPage(path: "live" | "plain", client = newClient()) {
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

async function open(path: "live" | "plain", client = newClient()) {
  const view = mountPage(path, client);
  await waitForCanvasReady();
  if (path === "live") await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
  return view;
}

const store = () => useTopologyStore.getState();
const onScreen = () => store().nodes.map((n) => n.id);
const idsOf = (canvas: CanvasData) => canvas.nodes.map((n) => n.id);
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const wait = (ms: number) => act(() => new Promise((resolve) => realSetTimeout(resolve, ms)));
const showsNoView = () => expect(screen.queryByRole("button", { name: /Exit (preview|diff)/ })).toBeNull();

function moveOwnNode(x: number) {
  act(() =>
    store().onNodesChange(
      new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-own", type: "position", position: { x, y: 0 }, dragging: false }]),
    ),
  );
}

async function clickInHistory(name: "View" | "Preview" | "Restore" | "Diff", version = 1) {
  if (screen.queryByRole("complementary") === null) fireEvent.click(button("History"));
  const row = (await screen.findByText(`v${version}`, { selector: "span" })).closest("div.px-4") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name }));
}

async function viewVersion1() {
  await clickInHistory("View");
  await screen.findByRole("button", { name: "Exit preview (v1)" });
  expect(onScreen()).toEqual(idsOf(V1_CANVAS));
}

async function previewForkVersion(version: 1 | 2 = 1) {
  await clickInHistory("Preview", version);
  await waitFor(() => expect(onScreen()).toEqual(idsOf(version === 1 ? V1_CANVAS : V2_CANVAS)));
}

async function confirmForkRestore() {
  await clickInHistory("Restore");
  const dialog = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
  fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
}

// An AI proposal of one device put under review on the canvas.
function propose(dialog = aiDialogProps.current) {
  act(() =>
    (dialog?.onProposal as (r: AIGenerateResponse) => void)({
      purpose: "Lab from AI",
      devices: [{ role: "r", device: { id: "d-ai", name: "ai", topology_type: "PHYSICAL", status: "AVAILABLE" } }],
      edges: [],
      notes: "",
      file_summaries: [],
    } as unknown as AIGenerateResponse),
  );
}

const conflictDialog = async () =>
  (await screen.findByRole("heading", { name: "Topology changed" })).closest("dialog") as HTMLDialogElement;

function unloadAsks(): boolean {
  const event = new Event("beforeunload", { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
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
  inventoryAnswer.current = Promise.resolve();
  reserveProps.current = null;
  useAuthStore.setState({ isAuthenticated: true });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ isAuthenticated: false, user: null });
});

describe("a Save refused around a version preview acts on the person's canvas (issue #2241)", () => {
  // The person's canvas, moved, is out in a Save another person's change refuses, and
  // the version lands before the refusal, or is still loading when it comes.
  async function saveRefusedAround(order: "after the version landed" | "while the version loads") {
    const lab = serve();
    await open("plain");
    moveOwnNode(40);
    const put = held();
    const version = held();
    lab.answer.put = () => put.until;
    if (order === "while the version loads") lab.answer.version = () => version.until;
    lab.someoneElseSaves();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    if (order === "after the version landed") await viewVersion1();
    else await clickInHistory("View");
    put.release();
    const dialog = await conflictDialog();
    version.release();
    await wait(100);
    return { ...lab, dialog };
  }

  it.each(["after the version landed", "while the version loads"] as const)(
    "a refusal %s: the dialog stands over the person's canvas, and Overwrite stores that one",
    async (order) => {
      const { sent, stored, dialog } = await saveRefusedAround(order);
      showsNoView();
      expect(onScreen()).toEqual(["n-own"]);
      fireEvent.click(within(dialog).getByRole("button", { name: "Overwrite" }));
      await waitFor(() => expect(sent.puts).toHaveLength(2));
      expect(sent.puts[1].expected_revision).toBe(2);
      expect(idsOf(sent.puts[1].canvas_data)).toEqual(["n-own"]);
      expect(sent.puts[1].canvas_data.nodes[0].position).toEqual({ x: 40, y: 0 });
      expect(sent.puts[1].canvas_data.nodes[0].data).not.toHaveProperty("isPreview");
      await waitFor(() => expect(unloadAsks()).toBe(false));
      expect(idsOf(stored().canvas_data)).toEqual(onScreen());
    },
  );

  it.each(["after the version landed", "while the version loads"] as const)(
    "a refusal %s: Reload leaves no preview over the stored canvas, and a later change is refused, never replaced",
    async (order) => {
      const { sent, dialog, someoneElseSaves } = await saveRefusedAround(order);
      fireEvent.click(within(dialog).getByRole("button", { name: "Reload" }));
      await waitFor(() => expect(onScreen()).toEqual(["n-theirs"]));
      showsNoView();
      expect(unloadAsks()).toBe(false);
      someoneElseSaves();
      fireEvent.click(button("Save"));
      await conflictDialog();
      expect(sent.puts[1].expected_revision).toBe(2);
      expect(idsOf(sent.puts[1].canvas_data)).toEqual(["n-theirs"]);
    },
  );

  it("Keep editing leaves the person on their own canvas, its edit still unsaved", async () => {
    const { sent, dialog } = await saveRefusedAround("after the version landed");
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep editing" }));
    showsNoView();
    expect(onScreen()).toEqual(["n-own"]);
    expect(unloadAsks()).toBe(true);
    await wait(50);
    expect(sent.puts).toHaveLength(1);
  });

  it("a restored canvas that lands while the dialog is open closes it: no Overwrite is offered for the canvas it replaced", async () => {
    const lab = serve();
    await open("plain");
    moveOwnNode(40);
    const put = held();
    lab.answer.put = () => put.until;
    lab.someoneElseSaves();
    fireEvent.click(button("Save"));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    await viewVersion1();
    server.use(
      http.post(`/api/cabling/topologies/${TOPO_ID}/versions/v-1/restore`, () =>
        HttpResponse.json({ ...lab.stored(), revision: 3, canvas_data: V1_CANVAS }),
      ),
    );
    const inventory = held();
    inventoryAnswer.current = inventory.until;
    await clickInHistory("Restore");
    const restore = (await screen.findByText("Restore version v1")).closest("dialog") as HTMLElement;
    fireEvent.click(within(restore).getByRole("button", { name: "Restore" }));
    await wait(100);
    put.release();
    const dialog = await conflictDialog();
    // The view ended with the refusal, and the restore asked for still lands.
    expect(onScreen()).toEqual(["n-own"]);
    inventory.release();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
    await waitFor(() => expect(dialog.open).toBe(false));
    expect(toastSuccess).toHaveBeenCalledWith("Restored v1");
    lab.answer.put = async () => {};
    fireEvent.click(button("Save"));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(2));
    expect(lab.sent.puts[1].expected_revision).toBe(3);
  });

  it("a Save taken while the version is on screen leaves the view, and Exit's canvas is saved on the new revision", async () => {
    const lab = serve();
    await open("plain");
    const put = held();
    lab.answer.put = () => put.until;
    fireEvent.click(button("Save"));
    await viewVersion1();
    put.release();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
    expect(onScreen()).toEqual(idsOf(V1_CANVAS));
    fireEvent.click(button("Exit preview (v1)"));
    fireEvent.click(button("Save"));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(2));
    expect(lab.sent.puts[1].expected_revision).toBe(2);
    expect(idsOf(lab.sent.puts[1].canvas_data)).toEqual(["n-own"]);
  });
});

describe("live edit sends nothing of a version on screen (issue #2241)", () => {
  const sentIds = (sent: { drafts: CanvasData[]; forkSaves: CanvasData[] }) =>
    [...sent.drafts, ...sent.forkSaves].flatMap(idsOf);

  it.each(["leaving", "a second preview", "a diff"])(
    "an edit flushed into a preview is the only draft: %s sends no version",
    async (next) => {
      const { sent } = serve();
      const view = await open("live");
      moveOwnNode(40);
      await previewForkVersion(1);
      await waitFor(() => expect(sent.log).toEqual(["draft", "draft answered"]));
      await wait(100);
      if (next === "leaving") view.unmount();
      else if (next === "a second preview") await previewForkVersion(2);
      else {
        await clickInHistory("Diff", 2);
        fireEvent.click(button("Compare"));
        await screen.findByText(/Comparing v2/);
      }
      await wait(200);
      if (next !== "leaving") view.unmount();
      await wait(200);
      expect(new Set(sentIds(sent))).toEqual(new Set(["n-own"]));
      expect(sent.drafts[0].nodes[0].position).toEqual({ x: 40, y: 0 });
    },
  );

  it("a Commit answered while a version is on screen: leaving sends no version", async () => {
    const lab = serve();
    const view = await open("live");
    const save = held();
    lab.answer.forkSave = () => save.until;
    fireEvent.click(button("Commit to reservation"));
    await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
    const version = held();
    lab.answer.version = () => version.until;
    await clickInHistory("Preview");
    save.release();
    await wait(50);
    version.release();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
    view.unmount();
    await wait(200);
    expect(lab.sent.drafts).toEqual([]);
    expect(lab.sent.forkSaves.map(idsOf)).toEqual([["n-own"]]);
    expect(lab.sent.patches).toEqual([]);
  });

  it("a draft refused by the network during a preview is still the person's to send on leaving", async () => {
    const lab = serve();
    const view = await open("live");
    lab.answer.draft = async () => new HttpResponse(null, { status: 503 });
    moveOwnNode(40);
    await previewForkVersion(1);
    await waitFor(() => expect(lab.sent.log).toHaveLength(2));
    lab.answer.draft = async () => {};
    fireEvent.click(button("Exit preview (v1)"));
    await wait(50);
    expect(screen.queryByText("Draft up to date")).toBeNull();
    view.unmount();
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(2));
    expect(lab.sent.drafts[1].nodes[0].position).toEqual({ x: 40, y: 0 });
  });

  it("a draft that failed is still sent when the page is left from inside the preview", async () => {
    const lab = serve();
    const view = await open("live");
    lab.answer.draft = async () => new HttpResponse(null, { status: 503 });
    moveOwnNode(40);
    await previewForkVersion(1);
    await waitFor(() => expect(lab.sent.log).toHaveLength(2));
    lab.answer.draft = async () => {};
    view.unmount();
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(2));
    expect(idsOf(lab.sent.drafts[1])).toEqual(["n-own"]);
    expect(lab.sent.drafts[1].nodes[0].position).toEqual({ x: 40, y: 0 });
  });
});

describe("a fork Restore is read-only until the restored canvas is on screen (issue #2241)", () => {
  const commits = () => screen.queryAllByRole("button", { name: /Commit|Restoring version/ });
  const canvasLocked = () => expect(flowProps.current).toMatchObject({ nodesDraggable: false, deleteKeyCode: null });

  it.each(["a preview", "the live draft"])("from %s, with the inventory read held: no Commit, then the restored canvas is committed", async (from) => {
    const { sent } = serve();
    await open("live");
    if (from === "a preview") await previewForkVersion(1);
    const inventory = held();
    inventoryAnswer.current = inventory.until;
    await confirmForkRestore();
    await waitFor(() => expect(sent.restores).toBe(1));
    await wait(100);
    for (const commit of commits()) {
      expect(commit).toBeDisabled();
      fireEvent.click(commit);
    }
    canvasLocked();
    await wait(50);
    expect(sent.forkSaves).toEqual([]);
    expect(sent.patches).toEqual([]);

    inventory.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    showsNoView();
    expect(onScreen()).toEqual(idsOf(V1_CANVAS));
    expect(store().nodes[0].data).not.toHaveProperty("isPreview");
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    fireEvent.click(button("Commit to reservation"));
    await waitFor(() => expect(sent.forkSaves).toHaveLength(1));
    expect(idsOf(sent.forkSaves[0])).toEqual(idsOf(V1_CANVAS));
  });

  it("leaving before the restored canvas lands sends nothing over the restored draft", async () => {
    const { sent } = serve();
    const view = await open("live");
    await previewForkVersion(1);
    const inventory = held();
    inventoryAnswer.current = inventory.until;
    await confirmForkRestore();
    await waitFor(() => expect(sent.restores).toBe(1));
    await wait(50);
    view.unmount();
    inventory.release();
    await wait(200);
    expect(sent.drafts).toEqual([]);
  });

  it("an edit not yet sent is stored before the restore is asked for, never after it", async () => {
    const lab = serve();
    await open("live");
    moveOwnNode(40);
    const draft = held();
    lab.answer.draft = () => draft.until;
    await confirmForkRestore();
    await waitFor(() => expect(lab.sent.log).toEqual(["draft"]));
    await wait(100);
    expect(lab.sent.log).toEqual(["draft"]);
    draft.release();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
    expect(lab.sent.log).toEqual(["draft", "draft answered", "restore"]);
    await wait(FORK_AUTOSAVE_DELAY_MS + 500);
    expect(lab.sent.drafts.map(idsOf)).toEqual([["n-own"]]);
  }, 15000);

  it("a refused restore gives Commit back, and an edit whose draft failed is sent again", async () => {
    const lab = serve();
    await open("live");
    moveOwnNode(40);
    lab.answer.draft = async () => new HttpResponse(null, { status: 503 });
    lab.answer.restore = async () => HttpResponse.json({ detail: "Not now" }, { status: 409 });
    await confirmForkRestore();
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    lab.answer.draft = async () => {};
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(onScreen()).toEqual(["n-own"]);
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(2), { timeout: FORK_AUTOSAVE_DELAY_MS + 3000 });
    expect(lab.sent.drafts[1].nodes[0].position).toEqual({ x: 40, y: 0 });
  }, 15000);

  it("a restore whose version cannot be read gives the canvas and Commit back, and is never sent", async () => {
    const lab = serve();
    await open("live");
    lab.answer.version = async () => new HttpResponse(null, { status: 503 });
    await confirmForkRestore();
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    expect(lab.sent.restores).toBe(0);
  });

  it("a restore from the live draft hides the proposal bar until it ends", async () => {
    const lab = serve();
    await open("live");
    propose();
    button("Accept");
    const answered = held();
    lab.answer.restore = async () => {
      await answered.until;
      return HttpResponse.json({ detail: "Not now" }, { status: 409 });
    };
    await confirmForkRestore();
    await waitFor(() => expect(lab.sent.restores).toBe(1));
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    answered.release();
    await screen.findByRole("button", { name: "Accept" });
  });

  // Issue #2241: a proposal placed then would have no bar to decide on it.
  it.each(["is out", "got no usable answer"])(
    "while a restore %s Use AI says why it does nothing, and a proposal generated before is not placed",
    async (when) => {
      const reason = "Not available while the canvas is read-only for a restore.";
      const lab = serve();
      await open("live");
      const useAI = await screen.findByRole("button", { name: "Use AI" });
      const generated = aiDialogProps.current;
      const answered = held();
      lab.answer.restore = async () => {
        if (when === "is out") await answered.until;
        return new HttpResponse(null, { status: 503 });
      };
      await confirmForkRestore();
      if (when === "is out") await waitFor(() => expect(lab.sent.restores).toBe(1));
      else await screen.findByRole("alert");
      expect(useAI).toHaveAttribute("aria-disabled", "true");
      expect(useAI).toHaveAccessibleDescription(reason);
      expect(useAI).toHaveAttribute("title", reason);
      fireEvent.click(useAI);
      const layer = button(/^L1:/);
      expect(layer).toHaveAttribute("aria-disabled", "true");
      expect(layer).toHaveAttribute("title", reason);
      fireEvent.click(layer);
      expect(store().selectedEdgeLayer).toBe("L2");
      expect(screen.queryByRole("button", { name: "Connect selected" })).toBeNull();
      expect(aiDialogProps.current).toMatchObject({ open: false });
      propose(generated);
      expect(onScreen()).toEqual(["n-own"]);
      expect(toastText(toastError.mock.calls[toastError.mock.calls.length - 1][0])).toBe(
        "The AI proposal was not added, because the canvas is read-only for a restore. Generate it again once the canvas is editable.",
      );

      answered.release();
      await screen.findByRole("alert");
      lab.answer.restore = async () => {};
      await confirmForkRestore();
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      expect(useAI).not.toHaveAttribute("aria-disabled");
      fireEvent.click(useAI);
      expect(aiDialogProps.current).toMatchObject({ open: true });
    },
  );

  it("a restore while the browser is offline is not sent, and an edit no draft has carried stays the person's to send", async () => {
    const lab = serve();
    const view = await open("live");
    // In the cache, so nothing but the network state stands in the way.
    await previewForkVersion(1);
    fireEvent.click(button("Exit preview (v1)"));
    moveOwnNode(40);
    lab.answer.draft = async () => HttpResponse.error();
    onlineManager.setOnline(false);
    try {
      await confirmForkRestore();
      await waitFor(() => expect(toastError).toHaveBeenCalled());
    } finally {
      onlineManager.setOnline(true);
    }
    expect(toastText(toastError.mock.calls[0][0])).toMatch(/^v1 was not restored, because the browser is offline\./);
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    expect(lab.sent.restores).toBe(0);
    lab.answer.draft = async () => {};
    const before = lab.sent.drafts.length;
    view.unmount();
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(before + 1));
    expect(lab.sent.drafts[before].nodes[0].position).toEqual({ x: 40, y: 0 });
  });

  describe("the hold always ends", () => {
    const NOT_SENT =
      "v1 was not restored, because the server did not answer in time. Your canvas is unchanged. You can try the restore again.";
    const LOST =
      "No usable answer came back, so the draft may have been replaced with the restored version. Reload the page before editing to see the stored draft.";
    const UNSETTLED =
      "v1 may already be stored as the draft, so this canvas is read-only and cannot be committed. Reload the page to see the stored draft, or restore v1 again.";
    const errorsShown = () => toastError.mock.calls.map(([message]) => toastText(message));

    // The clock moves only when the test moves it, so nothing but a bound can end a wait.
    const stopClock = () => vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    afterEach(() => vi.useRealTimers());
    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    async function until(done: () => boolean) {
      for (let i = 0; i < 500 && !done(); i++) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
          await new Promise((resolve) => realSetTimeout(resolve, 0));
        });
      }
      expect(done()).toBe(true);
    }
    // Long enough for an answer the network already holds to arrive.
    async function settle() {
      for (let i = 0; i < 20; i++) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
          await new Promise((resolve) => realSetTimeout(resolve, 5));
        });
      }
    }
    const nothingSentOver = (sent: ReturnType<typeof serve>["sent"]) => {
      expect(sent.drafts).toEqual([]);
      expect(sent.forkSaves).toEqual([]);
      expect(sent.patches).toEqual([]);
    };

    it.each(["a draft", "the version"])(
      "%s never answered: at the bound the restore is given up unsent, and the canvas and Commit come back",
      async (unanswered) => {
        const lab = serve();
        await open("live");
        moveOwnNode(40);
        const never = held();
        let asked = false;
        const wait = () => {
          asked = true;
          return never.until;
        };
        if (unanswered === "a draft") lab.answer.draft = wait;
        else lab.answer.version = wait;
        // Open the confirmation first: its own waits need the real clock.
        await clickInHistory("Restore");
        const dialog = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
        stopClock();
        fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
        await until(() => asked);
        await pass(FORK_RESTORE_TIMEOUT_MS - 1);
        await settle();
        canvasLocked();
        expect(button("Restoring version...")).toBeDisabled();
        expect(toastError).not.toHaveBeenCalled();

        await pass(1);
        await until(() => screen.queryByRole("button", { name: "Commit to reservation" }) !== null);
        expect(button("Commit to reservation")).toBeEnabled();
        expect(flowProps.current).toMatchObject({ nodesDraggable: true });
        expect(errorsShown()).toEqual([NOT_SENT]);
        expect(toastError.mock.calls[0][1]).toMatchObject({ duration: Infinity });
        expect(onScreen()).toEqual(["n-own"]);
        expect(store().nodes[0].position).toEqual({ x: 40, y: 0 });

        // The answer that comes after all sends no restore, and the edit is still kept.
        lab.answer.draft = async () => {};
        never.release();
        await settle();
        await pass(FORK_AUTOSAVE_DELAY_MS);
        await settle();
        expect(lab.sent.restores).toBe(0);
        const last = lab.sent.drafts[lab.sent.drafts.length - 1];
        expect(last.nodes[0].position).toEqual({ x: 40, y: 0 });
      },
    );

    async function restoreUnderStoppedClock(from: string, lab: ReturnType<typeof serve>) {
      if (from === "a preview") await previewForkVersion(1);
      await clickInHistory("Restore");
      const dialog = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
      stopClock();
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await until(() => lab.sent.restores === 1);
    }

    it.each([
      ["never answered", "the live draft"],
      ["never answered", "a preview"],
      ["answered 503", "the live draft"],
    ])(
      "a restore %s, from %s: the restore ends, and no draft and no Commit carries the canvas from before it",
      async (answer, from) => {
        const lab = serve();
        const view = await open("live");
        lab.answer.restore =
          answer === "answered 503"
            ? async () => new HttpResponse(null, { status: 503 })
            : () => new Promise<void>(() => {});
        await restoreUnderStoppedClock(from, lab);
        if (answer === "never answered") {
          await pass(FORK_RESTORE_TIMEOUT_MS - 1);
          await settle();
          canvasLocked();
          expect(toastError).not.toHaveBeenCalled();
          await pass(1);
        }
        await until(() => toastError.mock.calls.length > 0);
        await settle();
        expect(errorsShown()).toEqual([LOST]);
        if (from === "a preview") fireEvent.click(button("Exit preview (v1)"));
        expect(onScreen()).toEqual(["n-own"]);
        expect(screen.queryByRole("button", { name: "Restoring version..." })).toBeNull();
        expect(screen.getByRole("alert")).toHaveTextContent(UNSETTLED);
        expect(screen.queryByText(/^Draft (up to date|saved)$/)).toBeNull();

        const commit = button("Commit to reservation");
        expect(commit).toBeDisabled();
        fireEvent.click(commit);
        canvasLocked();
        moveOwnNode(40);
        await pass(FORK_AUTOSAVE_DELAY_MS * 2);
        await settle();
        view.unmount();
        await settle();
        nothingSentOver(lab.sent);
      },
    );

    it("after a restore with no answer, restoring again brings editing and Commit back on the restored canvas", async () => {
      const lab = serve();
      await open("live");
      lab.answer.restore = () => new Promise<void>(() => {});
      await restoreUnderStoppedClock("the live draft", lab);
      await pass(FORK_RESTORE_TIMEOUT_MS);
      await until(() => toastError.mock.calls.length > 0);
      vi.useRealTimers();

      // A refusal of the second one says nothing about the first.
      lab.answer.restore = async () => HttpResponse.json({ detail: "Not now" }, { status: 409 });
      await confirmForkRestore();
      await waitFor(() => expect(toastError).toHaveBeenCalledTimes(2));
      await waitFor(() => expect(button("Commit to reservation")).toBeDisabled());
      canvasLocked();

      lab.answer.restore = async () => {};
      await confirmForkRestore();
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      expect(screen.queryByRole("alert")).toBeNull();
      expect(onScreen()).toEqual(idsOf(V1_CANVAS));
      expect(flowProps.current).toMatchObject({ nodesDraggable: true });
      nothingSentOver(lab.sent);
      fireEvent.click(button("Commit to reservation"));
      await waitFor(() => expect(lab.sent.forkSaves.map(idsOf)).toEqual([idsOf(V1_CANVAS)]));
    });

    it("a proposal under review does not hide why the canvas is held", async () => {
      const lab = serve();
      await open("live");
      propose();
      lab.answer.restore = async () => new HttpResponse(null, { status: 503 });
      await confirmForkRestore();
      await waitFor(() => expect(screen.getByRole("alert")).toHaveTextContent(UNSETTLED));
      expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    });

    it("answers just inside each bound restore as before, and no bound fires later", async () => {
      const lab = serve();
      await open("live");
      moveOwnNode(40);
      const draft = held();
      const restore = held();
      lab.answer.draft = () => draft.until;
      lab.answer.restore = () => restore.until;
      await clickInHistory("Restore");
      const dialog = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
      stopClock();
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await until(() => lab.sent.drafts.length === 1);
      await pass(FORK_RESTORE_TIMEOUT_MS - 1);
      expect(lab.sent.restores).toBe(0);
      draft.release();
      await until(() => lab.sent.restores === 1);
      await pass(FORK_RESTORE_TIMEOUT_MS - 1);
      restore.release();
      await until(() => screen.queryByRole("button", { name: "Commit to reservation" }) !== null);
      expect(onScreen()).toEqual(idsOf(V1_CANVAS));
      await pass(FORK_RESTORE_TIMEOUT_MS * 3);
      await settle();
      expect(button("Commit to reservation")).toBeEnabled();
      expect(flowProps.current).toMatchObject({ nodesDraggable: true });
      expect(toastError).not.toHaveBeenCalled();
      expect(lab.sent.log).toEqual(["draft", "draft answered", "restore"]);
    });
  });
});

describe("a Commit and a Restore of one fork never overlap in the editor (issue #2289)", () => {
  const addDevice = () => act(() => store().addDeviceNode(deviceNode("n-new", "d-new")));
  const REASON = "Not available while a Commit is under way. Restore once it has ended.";

  it.each(["the device change", "the fork save"])(
    "while a Commit waits on %s, no restore can be asked for or confirmed, and its canvas is the stored one",
    async (waitsOn) => {
      const lab = serve();
      await open("live");
      addDevice();
      const answered = held();
      if (waitsOn === "the device change") lab.answer.patch = () => answered.until;
      else lab.answer.forkSave = () => answered.until;
      // The confirmation is open already, so both ways to a restore are tried.
      await clickInHistory("Restore");
      const dialog = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
      const confirm = within(dialog).getByRole("button", { name: "Restore" });
      fireEvent.click(button("Commit to reservation"));
      await waitFor(() =>
        expect(waitsOn === "the device change" ? lab.sent.patches : lab.sent.forkSaves).toHaveLength(1),
      );
      expect(confirm).toBeDisabled();
      expect(dialog).toHaveTextContent(REASON);
      fireEvent.click(confirm);
      const row = screen.getByText("v1", { selector: "span" }).closest("div.px-4") as HTMLElement;
      const restore = within(row).getByRole("button", { name: "Restore" });
      expect(restore).toHaveAttribute("aria-disabled", "true");
      expect(restore).toHaveAccessibleDescription(REASON);
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
      fireEvent.click(restore);
      expect(screen.queryByText("Restore v1?")).toBeNull();
      await wait(100);
      expect(lab.sent.restores).toBe(0);

      answered.release();
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      expect(lab.sent.forkSaves.map(idsOf)).toEqual([["n-own", "n-new"]]);
      expect(lab.sent.restores).toBe(0);
      expect(idsOf(lab.fork.canvas)).toEqual(onScreen());

      // The Commit has ended: a restore now is the last word on the stored draft.
      await confirmForkRestore();
      await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
      expect(lab.fork.canvas).toEqual(V1_CANVAS);
    },
  );

  it("a refused Commit gives Restore back", async () => {
    const lab = serve();
    await open("live");
    addDevice();
    const answered = held();
    lab.answer.patch = async () => {
      await answered.until;
      return HttpResponse.json({ detail: "Not now" }, { status: 409 });
    };
    fireEvent.click(button("History"));
    await screen.findByText("v1", { selector: "span" });
    fireEvent.click(button("Commit to reservation"));
    await waitFor(() => expect(lab.sent.patches).toHaveLength(1));
    const [restore] = within(screen.getByRole("complementary")).getAllByRole("button", { name: "Restore" });
    expect(restore).toHaveAttribute("aria-disabled", "true");
    answered.release();
    await waitFor(() => expect(restore).not.toHaveAttribute("aria-disabled"));
    expect(lab.sent.forkSaves).toEqual([]);
    await confirmForkRestore();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
  });
});

// The invariant: whatever a person tries while a Commit is out, and whenever they leave, the
// canvas they last saw as their own is the stored one. Every edit goes in the way the page
// gets it (React Flow's callbacks, the toolbar, the dialogs), never straight to the store.
describe("a Commit holds its canvas until its last answer (issues #2288 and #2308)", () => {
  const NOTICE = "The canvas is read-only until this Commit has ended, so that no edit is lost.";
  const REASON = "Not available while the canvas is read-only for a Commit.";
  // For a test that waits out the autosave's delay in real time, on a busy host.
  const PAST_THE_DELAY_TIMEOUT_MS = 20_000;
  const LINE: Edge<LayerEdgeData> = {
    id: "e-1",
    source: "n-own",
    target: "n-seg",
    type: "layerEdge",
    data: { layer: "L2", source_port_id: "p-1", source_port_name: "eth1", pathValid: null },
  };
  const SEGMENT = {
    id: "n-seg",
    type: "networkElementNode",
    position: { x: 300, y: 0 },
    data: { element: { id: "el-1", element_type: "vlan", label: "seg", attrs: {} } },
  } as unknown as Node<CanvasNodeData>;
  const NEW = deviceNode("n-new", "d-new");
  // Drawn and stored as a draft before the page opened; d-new is not booked yet, so a
  // Commit of it sends the device change first.
  const WITH_NEW: CanvasData = { ...OWN, nodes: [...OWN.nodes, NEW, SEGMENT], edges: [LINE] };
  const BOOKED_ONLY: CanvasData = { ...OWN, nodes: [...OWN.nodes, SEGMENT], edges: [LINE] };

  const flow = <T,>(name: string) => flowProps.current[name] as (arg: T) => void;
  function reported(...changes: NodeChange<Node<CanvasNodeData>>[]) {
    act(() => flow<NodeChangeset<Node<CanvasNodeData>>>("onNodesChange")(new NodeChangeset(changes)));
  }
  const drag = (x: number, dragging = true) =>
    reported({ id: "n-own", type: "position", position: { x, y: 0 }, dragging });

  const EDITS: Record<string, () => void> = {
    "a drag already under way that goes on": () => {
      drag(40);
      drag(77, false);
    },
    "a node deleted": () => {
      act(() => flow<Node[]>("onNodesDelete")([SEGMENT]));
      reported({ id: "n-seg", type: "remove" });
    },
    "a line deleted": () =>
      act(() =>
        flow<EdgeChangeset<Edge<LayerEdgeData>>>("onEdgesChange")(
          new EdgeChangeset<Edge<LayerEdgeData>>([{ id: "e-1", type: "remove" }]),
        ),
      ),
    "a device dropped": () =>
      act(() =>
        flow<unknown>("onDrop")({
          preventDefault: () => {},
          clientX: 10,
          clientY: 10,
          dataTransfer: {
            getData: (type: string) =>
              type === "application/herd-device"
                ? JSON.stringify({ id: "d-drop", name: "drop", topology_type: "PHYSICAL", status: "AVAILABLE" })
                : "",
          },
        }),
      ),
    "another edge layer": () => fireEvent.click(button(/^L1:/)),
    "the canvas cleared": () => {
      fireEvent.click(button("Clear canvas"));
      const clear = screen.queryByRole("button", { name: "Clear" });
      if (clear) fireEvent.click(clear);
    },
    "an AI proposal answered": () => propose(),
  };

  // What of a canvas a person made: where each node is, the lines, the layer.
  const drawn = (canvas: CanvasData) => ({
    nodes: canvas.nodes.map((n) => [n.id, n.position]),
    edges: canvas.edges.map((e) => e.id),
    layer: canvas.selectedEdgeLayer,
  });

  // A Commit a failed test left waiting would hold the next test's read of the fork.
  const waiting: (() => void)[] = [];
  afterEach(async () => {
    waiting.splice(0).forEach((release) => release());
    await wait(50);
  });
  function heldAnswer() {
    const answer = held();
    waiting.push(answer.release);
    return answer;
  }

  // The editor open on a stored draft, its Commit pressed and waiting on `waitsOn`.
  async function commitWaitingOn(
    waitsOn: "the device change" | "the fork save",
    before = () => {},
    refusedWith?: number,
  ) {
    const lab = serve();
    lab.fork.canvas = waitsOn === "the device change" ? WITH_NEW : BOOKED_ONLY;
    const view = await open("live");
    before();
    const answered = heldAnswer();
    const atClick = drawn(store());
    lab.answer[waitsOn === "the device change" ? "patch" : "forkSave"] = async () => {
      await answered.until;
      if (refusedWith) return HttpResponse.json({ detail: "Not now" }, { status: refusedWith });
    };
    fireEvent.click(button("Commit to reservation"));
    await waitFor(() =>
      expect(waitsOn === "the device change" ? lab.sent.patches : lab.sent.forkSaves).toHaveLength(1),
    );
    return { lab, view, answered, atClick };
  }

  const CELLS = (["the device change", "the fork save"] as const).flatMap((waitsOn) =>
    Object.keys(EDITS).map((edit) => [waitsOn, edit] as const),
  );

  it.each(CELLS)("waiting on %s, %s: changes nothing, and leaving right after the answer loses nothing", async (waitsOn, edit) => {
    const { lab, view, answered, atClick } = await commitWaitingOn(waitsOn);
    EDITS[edit]();
    const seen = drawn(store());
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    view.unmount();
    await wait(100);
    expect(drawn(lab.fork.canvas)).toEqual(seen);
    expect(seen).toEqual(atClick);
  });

  it.each(CELLS)("waiting on %s, %s, and the page left before the answer: the stored canvas is the one last seen", async (waitsOn, edit) => {
    const { lab, view, answered } = await commitWaitingOn(waitsOn);
    EDITS[edit]();
    const seen = drawn(store());
    view.unmount();
    await wait(50);
    answered.release();
    await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
    await wait(100);
    expect(drawn(lab.fork.canvas)).toEqual(seen);
  });

  it("a drag that goes on past the autosave's delay stores no draft for the Commit to replace", async () => {
    const { lab, view, answered, atClick } = await commitWaitingOn("the device change");
    drag(77);
    const seen = drawn(store());
    await wait(FORK_AUTOSAVE_DELAY_MS + 300);
    expect(lab.sent.drafts).toEqual([]);
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(drawn(lab.fork.canvas)).toEqual(seen);
    expect(seen).toEqual(atClick);
    // The drag is let go after the Commit has ended: an edit like any other.
    drag(90);
    drag(90, false);
    view.unmount();
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(1));
    expect(lab.fork.canvas.nodes[0].position).toEqual({ x: 90, y: 0 });
  }, PAST_THE_DELAY_TIMEOUT_MS);

  it("a line selected or let go during the Commit is one afterwards", async () => {
    const { answered } = await commitWaitingOn("the fork save");
    const select = (selected: boolean) =>
      act(() =>
        flow<EdgeChangeset<Edge<LayerEdgeData>>>("onEdgesChange")(
          new EdgeChangeset<Edge<LayerEdgeData>>([{ id: "e-1", type: "select", selected }]),
        ),
      );
    select(true);
    expect(store().edges[0].selected).toBe(true);
    select(false);
    expect(store().edges[0].selected).toBe(false);
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
  });

  it("React Flow's lock button is not offered over a previewed version either", async () => {
    serve();
    await open("live");
    expect(controlsProps.current).toMatchObject({ showInteractive: true });
    await previewForkVersion(1);
    expect(controlsProps.current).toMatchObject({ showInteractive: false });
  });

  it("a drag let go during the Commit is not left as one under way", async () => {
    const { answered } = await commitWaitingOn("the fork save", () => drag(40));
    expect(store().nodes[0].dragging).toBe(true);
    drag(77, false);
    expect(store().nodes[0]).toMatchObject({ position: { x: 40, y: 0 }, dragging: false });
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
  });

  it("the page says the canvas is read-only and why, and takes edits again once the Commit has ended", async () => {
    // Two nodes selected, so "Connect selected" would open a dialog.
    const { answered } = await commitWaitingOn("the device change", () =>
      reported(
        { id: "n-own", type: "select", selected: true },
        { id: "n-seg", type: "select", selected: true },
      ),
    );
    expect(screen.getByText(NOTICE).parentElement).toHaveAttribute("aria-live", "polite");
    expect(flowProps.current).toMatchObject({
      nodesDraggable: false,
      nodesConnectable: false,
      elementsSelectable: false,
      deleteKeyCode: null,
    });
    // React Flow's lock button would undo the four above.
    expect(controlsProps.current).toMatchObject({ showInteractive: false });
    act(() =>
      flow<unknown>("onConnect")({ source: "n-own", target: "n-seg", sourceHandle: null, targetHandle: null }),
    );
    expect(document.querySelector("dialog[open]")).toBeNull();
    const layer = button(/^L1:/);
    const useAI = await screen.findByRole("button", { name: "Use AI" });
    // In place, not taken away: the toolbar beside it would move (TOPO-UIFORK-18).
    const connect = button("Connect selected");
    for (const control of [layer, useAI, connect]) {
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toHaveAccessibleDescription(REASON);
      expect(control).toHaveAttribute("title", REASON);
      fireEvent.click(control);
    }
    expect(document.querySelector("dialog[open]")).toBeNull();
    expect(aiDialogProps.current).toMatchObject({ open: false });
    propose();
    expect(toastText(toastError.mock.calls[toastError.mock.calls.length - 1][0])).toBe(
      "The AI proposal was not added, because the canvas is read-only for a Commit. Generate it again once the canvas is editable.",
    );

    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(screen.queryByText(NOTICE)).toBeNull();
    expect(flowProps.current).toMatchObject({ nodesDraggable: true, deleteKeyCode: "Delete" });
    expect(controlsProps.current).toMatchObject({ showInteractive: true });
    fireEvent.click(layer);
    expect(store().selectedEdgeLayer).toBe("L1");
    drag(12, false);
    expect(store().nodes[0].position).toEqual({ x: 12, y: 0 });
    expect(connect).not.toHaveAttribute("title");
    expect(connect).not.toHaveAccessibleDescription(REASON);
    fireEvent.click(connect);
    expect(document.querySelector("dialog[open]")).not.toBeNull();
  });

  it("a Commit that takes a device off holds the canvas until that has answered too", async () => {
    const lab = serve();
    lab.fork.canvas = BOOKED_ONLY;
    await open("live");
    reported({ id: "n-own", type: "remove" });
    act(() => store().addDeviceNode(NEW));
    const answered = heldAnswer();
    // The first change adds d-new; the second, after the save, takes d-own off.
    lab.answer.patch = () => (lab.sent.patches.length === 2 ? answered.until : Promise.resolve());
    fireEvent.click(button("Commit to reservation"));
    await waitFor(() => expect(lab.sent.patches).toHaveLength(2));
    expect(lab.sent.forkSaves).toHaveLength(1);
    screen.getByText(NOTICE);
    const atClick = drawn(store());
    reported({ id: "n-new", type: "position", position: { x: 77, y: 0 }, dragging: false });
    expect(drawn(store())).toEqual(atClick);
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(drawn(lab.fork.canvas)).toEqual(atClick);
  });

  it.each([
    ["the device change", 409],
    ["the device change", 503],
    ["the fork save", 409],
    ["the fork save", 503],
  ] as const)("%s refused with %i gives the canvas back, and an edit from just before the click is still sent", async (waitsOn, status) => {
    const { lab, view, answered } = await commitWaitingOn(waitsOn, () => drag(40, false), status);
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    expect(lab.sent.drafts).toEqual([]);
    view.unmount();
    await wait(50);
    expect(lab.fork.canvas.nodes[0].position).toEqual({ x: 40, y: 0 });
  });

  it.each(["the device change", "the fork save"] as const)(
    "the page left while %s waits, and it is refused then: an edit from just before the click is the stored draft",
    async (waitsOn) => {
      const { lab, view, answered, atClick } = await commitWaitingOn(waitsOn, () => drag(40, false), 409);
      view.unmount();
      await waitFor(() => expect(lab.sent.log).toEqual(["draft", "draft answered"]));
      answered.release();
      await wait(100);
      expect(drawn(lab.fork.canvas)).toEqual(atClick);
    },
  );

  it("an edit from just before the click goes out as a draft of the Commit's own canvas while it waits", async () => {
    const { lab, answered, atClick } = await commitWaitingOn("the device change", () => drag(40, false));
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(1), { timeout: FORK_AUTOSAVE_DELAY_MS + 1000 });
    expect(drawn(lab.sent.drafts[0])).toEqual(atClick);
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    await wait(FORK_AUTOSAVE_DELAY_MS + 300);
    expect(lab.sent.drafts).toHaveLength(1);
    expect(drawn(lab.fork.canvas)).toEqual(atClick);
  }, PAST_THE_DELAY_TIMEOUT_MS);

  it.each(["before", "after"])("a version preview opened during the Commit and left %s its answer: no edit in between, and none lost", async (left) => {
    const { lab, view, answered, atClick } = await commitWaitingOn("the fork save");
    drag(77);
    const seen = drawn(store());
    await previewForkVersion(1);
    expect(screen.queryByRole("button", { name: "Connect selected" })).toBeNull();
    if (left === "before") {
      fireEvent.click(button("Exit preview (v1)"));
      expect(flowProps.current).toMatchObject({ nodesDraggable: false });
      drag(78);
      answered.release();
    } else {
      answered.release();
      await wait(50);
      fireEvent.click(button("Exit preview (v1)"));
    }
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(drawn(store())).toEqual(seen);
    view.unmount();
    await wait(100);
    expect(drawn(lab.fork.canvas)).toEqual(seen);
    expect(seen).toEqual(atClick);
  });

  it("with no edit since, leaving after a Commit sends no draft", async () => {
    const { lab, view, answered } = await commitWaitingOn("the fork save", () => drag(40, false));
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    view.unmount();
    await wait(100);
    expect(lab.sent.drafts).toEqual([]);
    expect(lab.fork.canvas.nodes[0].position).toEqual({ x: 40, y: 0 });
  });

  /** Opens the segment's rename and types, without leaving the field. */
  function typeOpenName(name: string) {
    const props = { id: "n-seg", data: SEGMENT.data, selected: false, isConnectable: true };
    // React Flow is mocked, so the node is drawn by hand where it would be.
    const container = screen.getByTestId("react-flow").appendChild(document.createElement("div"));
    render(
      <ReactFlowProvider>
        <NetworkElementNode {...(props as unknown as Parameters<typeof NetworkElementNode>[0])} />
      </ReactFlowProvider>,
      { container },
    );
    fireEvent.doubleClick(button("Edit label for seg"));
    const input = screen.getByRole("textbox", { name: /^Label for/ });
    expect(input).toHaveFocus();
    fireEvent.change(input, { target: { value: name } });
  }

  // A mouse click on Commit takes the focus from an open field, which stores its text. A
  // click that moves no focus (`fireEvent.click` here) must store it all the same.
  describe("a click on Commit that moves no focus sends the text of a field still open", () => {
    const TYPED = "typed and not left";

    it("a rename", async () => {
      const lab = serve();
      lab.fork.canvas = BOOKED_ONLY;
      const view = await open("live");
      typeOpenName(TYPED);
      fireEvent.click(button("Commit to reservation"));
      await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
      expect(lab.sent.forkSaves[0].nodes[1].data).toMatchObject({ element: { label: TYPED } });
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      view.unmount();
      await wait(100);
      expect(lab.sent.drafts).toEqual([]);
      expect(lab.fork.canvas.nodes[1].data).toMatchObject({ element: { label: TYPED } });
    });

    it.each([
      ["a route's interface", TYPED, TYPED],
      ["a route's interface emptied, which the panel refuses", "", "e1"],
    ])("%s", async (_name, typed, sent) => {
      const lab = serve();
      const router = deviceNode("n-own", "d-own");
      const data = router.data as unknown as { device: Record<string, unknown>; l3: unknown };
      data.device.connection_type = "Layer 3 Switch";
      data.l3 = { routes: [{ destination: "10.0.0.0/24", interface: "e1", next_hop: null, virtual_router: null }] };
      lab.fork.canvas = canvasOf([router]);
      server.use(
        http.get("/api/inventory/devices/d-own/config-versions", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 1 }),
        ),
      );
      await open("live");
      reported({ id: "n-own", type: "select", selected: true });
      const input = screen.getByLabelText("Interface");
      act(() => input.focus());
      fireEvent.change(input, { target: { value: typed } });
      fireEvent.click(button("Commit to reservation"));
      await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
      expect(lab.sent.forkSaves[0].nodes[0].data).toMatchObject({ l3: { routes: [{ interface: sent }] } });
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      expect(screen.getByLabelText("Interface")).toHaveValue(typed);
      expect(screen.queryAllByText("Destination and interface are required")).toHaveLength(typed === "" ? 1 : 0);
    });
  });

  it("a Commit pressed offline sends nothing, says so, and holds nothing, then or once online again", async () => {
    const lab = serve();
    await open("live");
    try {
      act(() => onlineManager.setOnline(false));
      // Pressed from the keyboard, the button has the focus, and keeps it: only a field is left.
      act(() => button("Commit to reservation").focus());
      fireEvent.click(button("Commit to reservation"));
      expect(button("Commit to reservation")).toHaveFocus();
      expect(toastError.mock.calls[0][1]).toMatchObject({ duration: Infinity });
      expect(toastText(toastError.mock.calls[0][0])).toContain(
        "Nothing was committed, because the browser is offline. Your canvas is unchanged. Commit again once you are back online.",
      );
      expect(screen.queryByText(NOTICE)).toBeNull();
      drag(12, false);
      expect(store().nodes[0].position).toEqual({ x: 12, y: 0 });
    } finally {
      act(() => onlineManager.setOnline(true));
    }
    await wait(100);
    expect(lab.sent.forkSaves).toEqual([]);
    expect(lab.sent.patches).toEqual([]);
    // Pressed again online, it takes the message down: that one says how it went.
    const { id } = toastError.mock.calls[0][1] as { id: string };
    expect(toastDismiss).not.toHaveBeenCalledWith(id);
    fireEvent.click(button("Commit to reservation"));
    expect(toastDismiss).toHaveBeenCalledWith(id);
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(lab.sent.forkSaves.map((canvas) => canvas.nodes[0].position)).toEqual([{ x: 12, y: 0 }]);
  });

  it("the network lost after the device change was sent: the canvas is held until it is back, and the Commit then stores it", async () => {
    const { lab, answered, atClick } = await commitWaitingOn("the device change");
    try {
      act(() => onlineManager.setOnline(false));
      answered.release();
      await wait(100);
      button("Committing...");
      screen.getByText(NOTICE);
      drag(77, false);
      expect(drawn(store())).toEqual(atClick);
      expect(lab.sent.forkSaves).toEqual([]);
      expect(toastError).not.toHaveBeenCalled();
    } finally {
      act(() => onlineManager.setOnline(true));
    }
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(lab.sent.forkSaves).toHaveLength(1);
    expect(drawn(lab.fork.canvas)).toEqual(atClick);
  });

  it.each(["Preview", "Diff"] as const)(
    "a name still open when a click that moves no focus opens a version's %s is in the draft, back on Exit, and in the next Commit",
    async (view) => {
      const lab = serve();
      lab.fork.canvas = BOOKED_ONLY;
      await open("live");
      fireEvent.click(button("History"));
      await screen.findByText("v1", { selector: "span" });
      typeOpenName("typed and not left");
      await clickInHistory(view);
      if (view === "Diff") fireEvent.click(button("Compare"));
      fireEvent.click((await screen.findAllByRole("button", { name: /^Exit/ }))[0]);
      expect(screen.queryByRole("textbox", { name: /^Label for/ })).toBeNull();
      const named = { element: { label: "typed and not left" } };
      expect(store().nodes[1].data).toMatchObject(named);
      await waitFor(() => expect(lab.fork.canvas.nodes[1].data).toMatchObject(named));
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      fireEvent.click(button("Commit to reservation"));
      await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
      expect(lab.sent.forkSaves[0].nodes[1].data).toMatchObject(named);
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    },
  );

  it("a route typed and not added stays, held, through the Commit, and an import that loads meanwhile changes nothing", async () => {
    const lab = serve();
    const router = deviceNode("n-own", "d-own");
    (router.data as unknown as { device: Record<string, unknown> }).device.connection_type = "Layer 3 Switch";
    lab.fork.canvas = canvasOf([router]);
    const config = held();
    const version = { id: "cv-1", version_number: 1, config: { routes: [{ destination: "10.0.0.0/24", interface: "e1" }] } };
    server.use(
      http.get("/api/inventory/devices/d-own/config-versions", () =>
        HttpResponse.json({ items: [version], total: 1, skip: 0, limit: 1 }),
      ),
      http.get("/api/inventory/devices/d-own/config-versions/cv-1", async () => {
        await config.until;
        return HttpResponse.json(version);
      }),
    );
    await open("live");
    reported({ id: "n-own", type: "select", selected: true });
    const destination = screen.getByLabelText("New destination");
    fireEvent.change(destination, { target: { value: "10.9.0.0/16" } });
    const importRoutes = button("Import from device config");
    await waitFor(() => expect(importRoutes).toBeEnabled());
    fireEvent.click(importRoutes);
    const answered = heldAnswer();
    lab.answer.forkSave = () => answered.until;
    fireEvent.click(button("Commit to reservation"));
    await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
    expect(destination).toBeDisabled();
    config.release();
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "The routes were not imported, because the canvas is read-only. Import them again once it is editable.",
      ),
    );
    expect(store().nodes[0].data).not.toHaveProperty("l3");
    answered.release();
    await waitFor(() => expect(destination).toBeEnabled());
    expect(destination).toHaveValue("10.9.0.0/16");
  });
});

// The invariant: the live editor never lets a person edit, autosave, or Commit from a copy
// of the fork that this mount of the page did not read from the server. The cache is one
// tab's, kept between the two visits: coming back without a reload.
// Issues #2425 and #2426: the page numbers its canvases, and the server refuses the older one
// of a page (`store` above is its rule). What the page sends, and what it says and does when
// an answer is lost or a canvas is refused, are the page's own.
describe("the newest canvas of this page stays, whatever order its writes are stored in", () => {
  const MAY_BE_STORED =
    "No usable answer came back, so this Commit may still be stored. Your canvas is unchanged. Commit again to make sure it is stored.";
  const TOO_LATE = "The server took too long, so this attempt was not stored. Try again.";
  const LONG_MS = 20_000;
  const AUTOSAVED = { timeout: FORK_AUTOSAVE_DELAY_MS + 3000 };
  const xOf = (canvas: CanvasData) => canvas.nodes[0].position.x;
  const errorsShown = () => toastError.mock.calls.map(([message]) => toastText(message));
  const commit = () => fireEvent.click(button("Commit to reservation"));
  const committed = () => waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
  const numbers = (lab: ReturnType<typeof serve>) => lab.sent.forkWrites.map((w) => w.order!.number);
  const timedOut = async () =>
    HttpResponse.json({ detail: "Failed to contact cabling service: ReadTimeout" }, { status: 503 });

  it("a Commit answered 503 and stored late does not replace the draft made since, and the page said it may be stored", async () => {
    const lab = serve();
    const view = await open("live");
    lab.answer.forkSave = timedOut;
    commit();
    await waitFor(() => expect(errorsShown()).toEqual([MAY_BE_STORED]));
    expect(toastError.mock.calls[0][1]).toMatchObject({ duration: Infinity });
    await committed();
    moveOwnNode(51);
    await waitFor(() => expect(xOf(lab.fork.canvas)).toBe(51), AUTOSAVED);
    await screen.findByText("Draft saved");
    expect(lab.storedLate(lab.sent.forkWrites[0])).toBe(false);
    view.unmount();
    await wait(50);
    expect(xOf(lab.fork.canvas)).toBe(51);
    expect(lab.sent.forkWrites.map((w) => w.kind)).toEqual(["save", "draft"]);
  }, LONG_MS);

  it("a Commit answered 503 and stored late does not replace the earlier draft its edit was undone to", async () => {
    const lab = serve();
    await open("live");
    moveOwnNode(51);
    await waitFor(() => expect(xOf(lab.fork.canvas)).toBe(51), AUTOSAVED);
    moveOwnNode(62);
    lab.answer.forkSave = timedOut;
    commit();
    await waitFor(() => expect(errorsShown()).toEqual([MAY_BE_STORED]));
    await committed();
    moveOwnNode(51);
    await waitFor(() => expect(lab.sent.forkWrites.map((w) => w.kind)).toEqual(["draft", "save", "draft"]), AUTOSAVED);
    await screen.findByText("Draft saved");
    expect(lab.storedLate(lab.sent.forkWrites[1])).toBe(false);
    expect(xOf(lab.fork.canvas)).toBe(51);
  }, LONG_MS);

  it("a Commit answered 503, its edit undone, and the page left at once: opened again it shows what stays stored", async () => {
    const lab = serve();
    const client = newClient();
    const view = await open("live", client);
    lab.answer.forkSave = timedOut;
    const opened = xOf(lab.fork.canvas);
    moveOwnNode(62);
    commit();
    await waitFor(() => expect(errorsShown()).toEqual([MAY_BE_STORED]));
    await committed();
    moveOwnNode(opened);
    view.unmount();
    await waitFor(() => expect(lab.sent.log).toContain("draft answered"));
    await open("live", client);
    expect(store().nodes[0].position.x).toBe(opened);
    expect(lab.storedLate(lab.sent.forkWrites[0])).toBe(false);
    expect(xOf(lab.fork.canvas)).toBe(opened);
  }, LONG_MS);

  it("the note that a Commit may be stored goes when the next Commit starts", async () => {
    const lab = serve();
    await open("live");
    lab.answer.forkSave = timedOut;
    commit();
    await waitFor(() => expect(errorsShown()).toEqual([MAY_BE_STORED]));
    const { id } = toastError.mock.calls[0][1] as { id: string };
    await committed();
    toastDismiss.mockClear();
    lab.answer.forkSave = async () => {};
    commit();
    await waitFor(() => expect(toastDismiss).toHaveBeenCalledWith(id));
    await committed();
    // The same canvas again: the number of the first one, so both are taken.
    const [first, second] = lab.sent.forkWrites;
    expect(second.order).toEqual(first.order);
  });

  it.each([true, false])(
    "a draft still on its way at the click of Commit is refused after it, without a word (the Commit's answer arrives: %s)",
    async (answers) => {
      const lab = serve();
      await open("live");
      const onItsWay = held();
      lab.answer.draft = () => onItsWay.until;
      moveOwnNode(31);
      await waitFor(() => expect(lab.sent.drafts).toHaveLength(1), AUTOSAVED);
      moveOwnNode(62);
      if (!answers) {
        lab.answer.forkSave = async () => {
          expect(lab.storedLate(lab.sent.forkWrites[1])).toBe(true);
          return timedOut();
        };
      }
      commit();
      await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
      await committed();
      const said = answers ? [] : [MAY_BE_STORED];
      lab.answer.draft = async () => {};
      onItsWay.release();
      await waitFor(() => expect(lab.sent.log).toContain("draft answered"));
      await screen.findByText("Draft saved", undefined, AUTOSAVED);
      expect(xOf(lab.fork.canvas)).toBe(62);
      expect(errorsShown()).toEqual(said);
      expect(screen.queryByText(/Draft not saved/)).toBeNull();
      await wait(FORK_AUTOSAVE_DELAY_MS + 300);
      // A canvas the page was told is stored is not sent again; one it was not is.
      expect(lab.sent.drafts.map(xOf)).toEqual(answers ? [31] : [31, 62]);
      expect(xOf(lab.fork.canvas)).toBe(62);
    },
    LONG_MS,
  );

  it("a draft of the Commit's own canvas sent while the Commit is out carries its number, so the Commit is taken after it", async () => {
    const lab = serve();
    await open("live");
    const answered = held();
    lab.answer.forkSave = () => answered.until;
    moveOwnNode(40);
    commit();
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(1), AUTOSAVED);
    const [save, draft] = lab.sent.forkWrites;
    expect([save.kind, draft.kind]).toEqual(["save", "draft"]);
    expect(draft.order).toEqual(save.order);
    answered.release();
    await committed();
    expect(errorsShown()).toEqual([]);
    expect(xOf(lab.fork.canvas)).toBe(40);
  }, LONG_MS);

  it("the numbers go on when the editor is left and opened again, so a write from before is still the older one", async () => {
    const lab = serve();
    const client = newClient();
    const view = await open("live", client);
    moveOwnNode(10);
    lab.answer.draft = timedOut;
    view.unmount();
    await waitFor(() => expect(lab.sent.log).toContain("draft answered"));
    lab.answer.draft = async () => {};
    await open("live", client);
    moveOwnNode(20);
    await waitFor(() => expect(xOf(lab.fork.canvas)).toBe(20), AUTOSAVED);
    expect(lab.storedLate(lab.sent.forkWrites[0])).toBe(false);
    expect(xOf(lab.fork.canvas)).toBe(20);
  }, LONG_MS);

  it("a restore is newer than every canvas sent before it and older than every one after", async () => {
    const lab = serve();
    await open("live");
    moveOwnNode(10);
    await confirmForkRestore();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
    commit();
    await waitFor(() => expect(lab.sent.forkSaves).toHaveLength(1));
    await committed();
    expect(lab.sent.forkWrites.map((w) => w.kind)).toEqual(["draft", "restore", "save"]);
    const [draft, restore, save] = numbers(lab);
    expect(restore).toBeGreaterThan(draft);
    expect(save).toBeGreaterThan(restore);
    expect(new Set(lab.sent.forkWrites.map((w) => w.order!.session_id)).size).toBe(1);
  });

  const refusal = (status: number, detail: unknown) => async () => HttpResponse.json({ detail }, { status });
  it.each([
    ["no answer", async () => HttpResponse.error(), MAY_BE_STORED],
    ["a 500", refusal(500, "Internal Server Error"), MAY_BE_STORED],
    ["a gateway's 502", async () => new HttpResponse("Bad Gateway", { status: 502 }), MAY_BE_STORED],
    ["a gateway's 504", async () => new HttpResponse("", { status: 504 }), MAY_BE_STORED],
    ["a 503 in words", timedOut, MAY_BE_STORED],
    ["a 503 of an object that names no error", refusal(503, { message: "Unavailable" }), MAY_BE_STORED],
    [
      "a 503 that says this attempt was not stored",
      refusal(503, { error: "fork_write_expired", message: TOO_LATE }),
      TOO_LATE,
    ],
    [
      "a 503 of path choice",
      refusal(503, { error: "device_types_unavailable", message: "Nothing was changed." }),
      "Nothing was changed.",
    ],
    ["a 409", refusal(409, "Fork is archived and cannot be edited"), "Fork is archived and cannot be edited"],
    ["an older canvas", refusal(409, { error: "fork_canvas_superseded", message: "A newer one is stored." }), "A newer one is stored."],
  ])("a Commit that failed with %s says what may have become of it", async (_what, answer: () => Promise<Response>, says) => {
    const lab = serve();
    await open("live");
    lab.answer.forkSave = answer;
    commit();
    await waitFor(() => expect(errorsShown()).toEqual([says]));
    await committed();
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
  });

  it("a restore asked for again after a lost answer is the newer one, so the first cannot land after it", async () => {
    const lab = serve();
    await open("live");
    lab.answer.restore = timedOut;
    await confirmForkRestore();
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    lab.answer.restore = async () => {};
    await confirmForkRestore();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
    await committed();
    const [first, second] = lab.sent.forkWrites;
    expect([first.kind, second.kind]).toEqual(["restore", "restore"]);
    expect(lab.storedLate(first)).toBe(false);
  });

  it("a restore the server gave up as too late stored nothing: the page says so and the canvas stays editable", async () => {
    const lab = serve();
    await open("live");
    lab.answer.restore = refusal(503, { error: "fork_write_expired", message: TOO_LATE });
    await confirmForkRestore();
    await waitFor(() => expect(errorsShown()).toEqual([TOO_LATE]));
    await committed();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    expect(onScreen()).toEqual(["n-own"]);
  });
});

describe("the live editor opened again works on the draft read then, never on an older copy (issue #2241)", () => {
  const addDevice = () => act(() => store().addDeviceNode(deviceNode("n-new", "d-new")));
  const unavailable = { status: 503 };

  function nothingEditable() {
    expect(onScreen()).toEqual([]);
    expect(screen.queryByRole("button", { name: "Commit to reservation" })).toBeNull();
  }

  // Back in the editor: the stored draft is on screen, and the next edit is made to it.
  async function comesBackToTheStoredDraft(lab: ReturnType<typeof serve>, client: ReturnType<typeof newClient>) {
    const stored = idsOf(lab.fork.canvas);
    await open("live", client);
    expect(onScreen()).toEqual(stored);
    const before = lab.sent.drafts.length;
    act(() => store().addDeviceNode(deviceNode("n-later", "d-later")));
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(before + 1), {
      timeout: FORK_AUTOSAVE_DELAY_MS + 3000,
    });
    expect(idsOf(lab.sent.drafts[before])).toEqual([...stored, "n-later"]);
  }

  it.each([
    "is stored after the page read the fork again",
    "is stored, and that read failed",
    "is stored, and that read is still out",
  ])(
    "after a restore with no answer that %s",
    async (how) => {
      const lab = serve();
      const client = newClient();
      const view = await open("live", client);
      const late = held();
      lab.answer.restore = async () => new HttpResponse(null, unavailable);
      if (how.endsWith("failed")) lab.answer.forkRead = async () => new HttpResponse(null, unavailable);
      if (how.endsWith("out")) {
        const beforeTheRestore = lab.forkAnswer();
        lab.answer.forkRead = () => late.until.then(() => beforeTheRestore);
      }
      await confirmForkRestore();
      await screen.findByText(/may already be stored/);
      await waitFor(() => expect(lab.sent.forkReads).toBeGreaterThan(1));
      await wait(100);
      lab.fork.canvas = V1_CANVAS;
      lab.answer.forkRead = async () => {};
      view.unmount();
      setTimeout(late.release, 100);
      await comesBackToTheStoredDraft(lab, client);
      expect(lab.sent.drafts).toHaveLength(1);
    },
    15000,
  );

  it.each([
    ["at once", 0],
    ["within the five minutes a cached answer is kept", 4 * 60_000],
    ["after them", 6 * 60_000],
  ])(
    "after an edit the autosave stored, %s, with no restore at all",
    async (_when, away) => {
      const lab = serve();
      const client = newClient();
      const view = await open("live", client);
      addDevice();
      await waitFor(() => expect(lab.sent.log).toContain("draft answered"), {
        timeout: FORK_AUTOSAVE_DELAY_MS + 3000,
      });
      await wait(20);
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"], now: Date.now() });
      try {
        view.unmount();
        await vi.advanceTimersByTimeAsync(away);
      } finally {
        vi.useRealTimers();
      }
      expect(idsOf(lab.fork.canvas)).toEqual(["n-own", "n-new"]);
      await comesBackToTheStoredDraft(lab, client);
    },
    15000,
  );

  it("while the read is out nothing is editable and the bar says it is loading", async () => {
    const lab = serve();
    const client = newClient();
    (await open("live", client)).unmount();
    lab.fork.canvas = V1_CANVAS;
    const answered = held();
    lab.answer.forkRead = () => answered.until;
    mountPage("live", client);
    const commit = await screen.findByRole("button", { name: "Loading fork..." });
    await waitFor(() => expect(lab.sent.forkReads).toBe(2));
    await wait(200);
    expect(commit).toBeDisabled();
    fireEvent.click(commit);
    expect(screen.getByText("Loading canvas...")).toBeInTheDocument();
    expect(flowProps.current).toMatchObject({
      nodesDraggable: false,
      nodesConnectable: false,
      deleteKeyCode: null,
    });
    nothingEditable();
    answered.release();
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(onScreen()).toEqual(idsOf(V1_CANVAS));
    expect(lab.sent.forkSaves).toEqual([]);
    expect(lab.sent.drafts).toEqual([]);
  });

  it("when the read fails the load error stands, no canvas does, and Retry opens the stored draft", async () => {
    const lab = serve();
    const client = newClient();
    (await open("live", client)).unmount();
    lab.fork.canvas = V1_CANVAS;
    lab.answer.forkRead = async () => new HttpResponse(null, unavailable);
    const view = mountPage("live", client);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load this reservation's topology.");
    nothingEditable();
    expect(screen.queryByTestId("react-flow")).toBeNull();
    expect(screen.queryByText("Editing reservation")).toBeNull();
    lab.answer.forkRead = async () => {};
    fireEvent.click(button("Retry loading this reservation's topology"));
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(onScreen()).toEqual(idsOf(V1_CANVAS));
    view.unmount();
    await wait(100);
    expect(lab.sent.drafts).toEqual([]);
  });

  // The read would answer with the draft from before a write that is stored after it.
  it.each(["a draft flushed on leaving", "a Commit", "a Restore"])(
    "%s still out from the visit before is answered before the fork is read",
    async (write) => {
      const lab = serve();
      const client = newClient();
      const view = await open("live", client);
      const answered = held();
      if (write === "a Restore") {
        lab.answer.restore = () => answered.until;
        await confirmForkRestore();
        await waitFor(() => expect(lab.sent.restores).toBe(1));
      } else {
        addDevice();
        if (write === "a Commit") {
          // Held before its fork save goes out: the whole Commit is waited for. The
          // draft flushed on leaving fails, so only the Commit stores the edit.
          lab.answer.patch = () => answered.until;
          lab.answer.draft = async () => new HttpResponse(null, unavailable);
          fireEvent.click(button("Commit to reservation"));
          await waitFor(() => expect(lab.sent.patches).toHaveLength(1));
        } else {
          lab.answer.draft = () => answered.until;
        }
      }
      const reads = lab.sent.forkReads;
      view.unmount();
      await wait(50);
      mountPage("live", client);
      await wait(200);
      expect(lab.sent.forkReads).toBe(reads);
      nothingEditable();
      lab.answer.draft = async () => {};
      answered.release();
      await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
      const expected = write === "a Restore" ? idsOf(V1_CANVAS) : ["n-own", "n-new"];
      expect(idsOf(lab.fork.canvas)).toEqual(expected);
      expect(onScreen()).toEqual(expected);
    },
  );

  it("a write from the visit before that is never answered ends the wait at the bound, in the load error", async () => {
    const lab = serve();
    const client = newClient();
    const view = await open("live", client);
    addDevice();
    const answered = held();
    lab.answer.draft = () => answered.until;
    view.unmount();
    await waitFor(() => expect(lab.sent.drafts).toHaveLength(1));
    const reads = lab.sent.forkReads;
    const turn = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
        await new Promise((resolve) => realSetTimeout(resolve, 5));
      });
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      mountPage("live", client);
      for (let i = 0; i < 20; i++) await turn(0);
      await turn(FORK_RESTORE_TIMEOUT_MS - 1);
      expect(screen.queryByRole("alert")).toBeNull();
      await turn(1);
      // The query tells the page of its failure in a timer of its own.
      for (let i = 0; i < 100 && screen.queryByRole("alert") === null; i++) await turn(1);
    } finally {
      vi.useRealTimers();
    }
    expect(screen.getByRole("alert")).toHaveTextContent("Could not load this reservation's topology.");
    nothingEditable();
    expect(lab.sent.forkReads).toBe(reads);
    answered.release();
    await wait(100);
    fireEvent.click(button("Retry loading this reservation's topology"));
    await waitFor(() => expect(button("Commit to reservation")).toBeEnabled());
    expect(onScreen()).toEqual(["n-own", "n-new"]);
  });

  // The plain editor may show a cached copy: its Save names the revision that copy was
  // read at, so cabling refuses it once the topology was stored again (TOPO-UI-37).
  it("the plain editor opened on a cached copy cannot store it over a newer topology", async () => {
    const lab = serve();
    const client = newClient();
    (await open("plain", client)).unmount();
    lab.someoneElseSaves();
    await open("plain", client);
    expect(onScreen()).toEqual(["n-own"]);
    moveOwnNode(40);
    fireEvent.click(button("Save"));
    await conflictDialog();
    expect(lab.sent.puts.map((put) => put.expected_revision)).toEqual([1]);
    expect(lab.stored()).toMatchObject({ revision: 2, canvas_data: THEIRS });
  });
});

describe("nothing is booked or saved from a version on screen (issue #2242)", () => {
  const REASON = "Not available while you view v1. Exit the preview first, or restore v1.";

  it("Reserve, Save, and Save as Template say why, keep focus, and do nothing until Exit", async () => {
    const { sent } = serve();
    await open("plain");
    moveOwnNode(40);
    await viewVersion1();
    // The count is the person's canvas's, not the version's two devices.
    for (const name of ["Reserve Topology (1 device)", "Save", "Save as Template"]) {
      const control = button(name);
      expect(control).toHaveAttribute("aria-disabled", "true");
      expect(control).toBeEnabled();
      expect(control).toHaveAccessibleDescription(REASON);
      expect(control).toHaveAttribute("title", REASON);
      control.focus();
      fireEvent.click(control);
      expect(control).toHaveFocus();
    }
    await wait(100);
    expect(reserveProps.current).toBeNull();
    expect(sent.puts).toEqual([]);
    expect(screen.queryByRole("heading", { name: "Save topology as template" })).toBeNull();

    fireEvent.click(button("Exit preview (v1)"));
    const reserve = button("Reserve Topology (1 device)");
    expect(reserve).not.toHaveAttribute("aria-disabled");
    expect(reserve).toHaveAccessibleDescription("");
    fireEvent.click(reserve);
    expect(reserveProps.current).toMatchObject({ deviceIds: ["d-own"] });
  });

  it("a reservation dialog opened before the version lands books the person's devices and planned instances", async () => {
    const lab = serve();
    await open("plain");
    act(() =>
      store().addDeviceNode({
        id: "n-plan",
        type: "dynamicPlaceholderNode",
        position: { x: 0, y: 90 },
        data: { templateId: "tpl-1", templateName: "vm", templateIcon: null, count: 2 },
      } as Node<CanvasNodeData>),
    );
    const version = held();
    lab.answer.version = () => version.until;
    await clickInHistory("View");
    fireEvent.click(button("Reserve Topology (1 device)"));
    version.release();
    await screen.findByRole("button", { name: "Exit preview (v1)" });
    expect(reserveProps.current).toMatchObject({
      deviceIds: ["d-own"],
      initialDynamicEntries: [{ templateId: "tpl-1", count: 2 }],
    });
  });

  it("a proposal under review when the version lands: the count and an open booking dialog hold no proposed device", async () => {
    const lab = serve();
    await open("plain");
    propose();
    const version = held();
    lab.answer.version = () => version.until;
    await clickInHistory("View");
    fireEvent.click(button("Reserve Topology (1 device)"));
    version.release();
    await screen.findByRole("button", { name: "Exit preview (v1)" });
    button("Reserve Topology (1 device)");
    expect(reserveProps.current).toMatchObject({ deviceIds: ["d-own"] });
  });

  it("the page hands the booking dialog the device names the stored canvas holds, and none for another id", async () => {
    serve();
    await open("plain");
    fireEvent.click(button("Reserve Topology (1 device)"));
    const nameOf = reserveProps.current?.topologyDeviceName as (id: string) => string | undefined;
    expect(nameOf("d-own")).toBe("name-d-own");
    expect(nameOf("d-other")).toBeUndefined();
    expect(nameOf("constructor")).toBeUndefined();
  });

  it("a proposal committed while a version is on screen leaves none of it on the person's canvas", async () => {
    serve();
    await open("plain");
    moveOwnNode(40);
    propose();
    expect(onScreen()).toHaveLength(2);
    fireEvent.click(button("Accept"));
    await viewVersion1();
    expect(screen.queryByRole("button", { name: "Accept" })).toBeNull();
    act(() => (aiCommitProps.current?.onCommitted as (r: unknown) => void)({ topology_id: "topo-new" }));
    // The unsaved move holds the navigation: the person is still here.
    showsNoView();
    expect(onScreen()).toEqual(["n-own"]);
  });
});

describe("the live editor's writes belong to the account that made them (IAM-UI-2, IAM-UI-19)", () => {
  // Every write of the test: who sent it, and what.
  let writes: string[];
  let stopReset: () => void;
  const record = ({ request }: { request: Request }) => {
    if (request.method === "GET" || request.url.endsWith("/pathfind/batch")) return;
    writes.push(`${sentBy(request)} ${request.method} ${new URL(request.url).pathname.replace(`/api/reservations/${RES_ID}`, "")}`);
  };

  beforeEach(() => {
    // The app's own subscription; each test starts one for its own client.
    stopResetOnSignOut();
    writes = [];
    server.events.on("request:start", record);
    startSignedOut();
    signIn(ALICE, "RA");
  });
  afterEach(() => {
    // The writes a test leaves without an answer stop counting before the next one.
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    act(() => {
      releaseForkWrites();
      vi.advanceTimersByTime(FORK_RESTORE_TIMEOUT_MS);
    });
    vi.useRealTimers();
    act(() => useAuthStore.getState().clearAuth());
    stopReset();
    server.events.removeListener("request:start", record);
    onlineManager.setOnline(true);
    startSignedOut();
  });

  // As the app's layout draws it: anew for each account, and not at all while signed out.
  function PageOfTheAccount() {
    const account = useAuthStore((s) => (s.isAuthenticated ? s.lastSubject : null));
    return account === null ? null : <TopologyEditorPage key={account} />;
  }

  const commitOffered = () => waitFor(() => expect(button("Commit to reservation")).toBeEnabled());

  async function openAsAlice() {
    const client = newClient();
    client.mount();
    stopReset = resetOnSignOut(client);
    render(
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}?reservationId=${RES_ID}`]}>
          <Routes>
            <Route path="/topology/:id" element={<PageOfTheAccount />} />
          </Routes>
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    await commitOffered();
  }

  const PUT = "alice PUT /fork/canvas";
  const RESTORE = "alice POST /fork/versions/v-1/restore";
  type Lab = ReturnType<typeof serve>;
  const commit = () => fireEvent.click(button("Commit to reservation"));
  /** Each write of the fork, left without an answer until `until`. */
  const WRITES: Record<string, { start: (lab: Lab, until: Promise<void>) => Promise<void> | void; sent: string[] }> = {
    "a draft": {
      start: async (lab, until) => {
        lab.answer.draft = () => until;
        moveOwnNode(40);
        await clickInHistory("Preview");
      },
      sent: [PUT],
    },
    "a Commit at its device change": {
      start: (lab, until) => {
        lab.answer.patch = () => until;
        act(() => store().addDeviceNode(deviceNode("n-new", "d-new")));
        commit();
      },
      sent: ["alice PATCH "],
    },
    "a Commit at its fork save": {
      start: (lab, until) => {
        lab.answer.forkSave = () => until;
        commit();
      },
      sent: ["alice POST /fork/save"],
    },
    // The network lost while the Commit still reads: no write of it is out yet.
    "a Commit waiting for the network with its device change": {
      start: async (lab) => {
        act(() => store().addDeviceNode(deviceNode("n-new", "d-new")));
        lab.answer.reservationRead = async () => void onlineManager.setOnline(false);
        commit();
        await waitFor(() => expect(onlineManager.isOnline()).toBe(false));
        await wait(100);
        button("Committing...");
      },
      sent: [],
    },
    "a Commit waiting for the network with its fork save": {
      start: async (lab) => {
        act(() => store().addDeviceNode(deviceNode("n-new", "d-new")));
        lab.answer.patch = async () => void onlineManager.setOnline(false);
        commit();
        await waitFor(() => expect(onlineManager.isOnline()).toBe(false));
        await wait(100);
        button("Committing...");
      },
      sent: ["alice PATCH "],
    },
    "a Restore": {
      start: async (lab, until) => {
        lab.answer.restore = () => until;
        await confirmForkRestore();
      },
      sent: [RESTORE],
    },
    "a Restore waiting for its version": {
      start: async (lab, until) => {
        lab.answer.version = () => until;
        await confirmForkRestore();
      },
      sent: [],
    },
  };

  describe.each(["a sign-out, then a sign-in", "new tokens of another account"])("on %s", (way) => {
    it.each(Object.keys(WRITES))(
      "%s still out is not waited for by the editor opened next, and nothing follows its answer",
      async (write) => {
        const lab = serve();
        await openAsAlice();
        const answered = held();
        await WRITES[write].start(lab, answered.until);
        await waitFor(() => expect(writes).toEqual(WRITES[write].sent));
        await changeAccount(way);
        act(() => onlineManager.setOnline(true));
        // Well inside the bound the wait for a write has.
        await commitOffered();
        answered.release();
        await wait(200);
        expect(writes).toEqual(WRITES[write].sent);
        expect(toastError).not.toHaveBeenCalled();
        expect(toastSuccess).not.toHaveBeenCalled();
        expect(button("Commit to reservation")).toBeEnabled();
        expect(flowProps.current).toMatchObject({ nodesDraggable: true });
      },
    );
  });

  /** The same account signs out, then in again with new tokens. */
  function signOutAndIn() {
    act(() => useAuthStore.getState().clearAuth());
    signIn(ALICE_NEXT, "RA2");
  }

  // A write paused for the network is not among them: a sign-out drops it (IAM-UI-19).
  it.each([
    ["a draft", ["n-own@40"]],
    ["a Commit at its device change", ["n-own@0", "n-new@0"]],
    ["a Commit at its fork save", ["n-own@0"]],
    ["a Restore", ["n-v1@0", "n-v1-extra@0"]],
    ["a Restore waiting for its version", ["n-v1@0", "n-v1-extra@0"]],
  ])("%s still out is waited for by the same account's next editor", async (write, stored) => {
    const lab = serve();
    await openAsAlice();
    const answered = held();
    await WRITES[write].start(lab, answered.until);
    await waitFor(() => expect(writes).toEqual(WRITES[write].sent));
    signOutAndIn();
    await wait(200);
    expect(lab.sent.forkReads).toBe(1);
    expect(flowProps.current).toMatchObject({ nodesDraggable: false });
    answered.release();
    await commitOffered();
    const places = (canvas: CanvasData) => canvas.nodes.map((n) => `${n.id}@${n.position.x}`);
    expect(places(lab.fork.canvas)).toEqual(stored);
    expect(places(canvasOf(store().nodes))).toEqual(stored);
  });

  it("a write never answered holds the same account's next editor until 15 seconds after the sign-out, then it opens", async () => {
    const lab = serve();
    await openAsAlice();
    await WRITES["a draft"].start(lab, new Promise<void>(() => {}));
    await waitFor(() => expect(writes).toEqual([PUT]));
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const turn = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
        await new Promise((resolve) => realSetTimeout(resolve, 5));
      });
    act(() => useAuthStore.getState().clearAuth());
    await turn(1000);
    signIn(ALICE_NEXT, "RA2");
    await turn(FORK_RESTORE_TIMEOUT_MS - 1001);
    for (let i = 0; i < 20; i++) await turn(0);
    expect(lab.sent.forkReads).toBe(1);
    await turn(1);
    const offered = () => screen.queryByRole<HTMLButtonElement>("button", { name: "Commit to reservation" });
    for (let i = 0; i < 300 && offered()?.disabled !== false; i++) await turn(1);
    expect(offered()).toBeEnabled();
    expect(lab.sent.forkReads).toBe(2);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  describe("a restore's bounds", () => {
    const WAITS = ["a draft", "the version", "the restore"] as const;
    const turn = (ms: number) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
        await new Promise((resolve) => realSetTimeout(resolve, 5));
      });
    async function until(done: () => boolean) {
      for (let i = 0; i < 300 && !done(); i++) await turn(0);
      expect(done()).toBe(true);
    }

    async function restoreWaitingFor(unanswered: (typeof WAITS)[number]) {
      const lab = serve();
      await openAsAlice();
      let asked = false;
      const never = () => {
        asked = true;
        return new Promise<void>(() => {});
      };
      if (unanswered === "a draft") {
        moveOwnNode(40);
        lab.answer.draft = never;
      } else if (unanswered === "the version") lab.answer.version = never;
      else lab.answer.restore = never;
      await clickInHistory("Restore");
      const dialog = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
      vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await until(() => asked);
      return [...writes];
    }

    it.each(WAITS)("%s unanswered: the bound says and holds nothing once the account changed", async (unanswered) => {
      const before = await restoreWaitingFor(unanswered);
      signIn(CAROL, "RC");
      await until(() => screen.queryByRole("button", { name: "Commit to reservation" }) !== null);
      await turn(FORK_RESTORE_TIMEOUT_MS * 2);
      for (let i = 0; i < 20; i++) await turn(0);
      expect(toastError).not.toHaveBeenCalled();
      expect(writes).toEqual(before);
      expect(button("Commit to reservation")).toBeEnabled();
      expect(screen.queryByRole("alert")).toBeNull();
      expect(flowProps.current).toMatchObject({ nodesDraggable: true });
    });

    it.each(WAITS)("%s unanswered: the bound ends the restore for new tokens of the same account", async (unanswered) => {
      await restoreWaitingFor(unanswered);
      signIn(ALICE_NEXT, "RA2");
      await turn(FORK_RESTORE_TIMEOUT_MS);
      await until(() => toastError.mock.calls.length > 0);
      expect(toastText(toastError.mock.calls[0][0])).toMatch(
        unanswered === "the restore" ? /^No usable answer came back/ : /^v1 was not restored/,
      );
      await until(() => screen.queryByRole("button", { name: "Restoring version..." }) === null);
    });
  });

  it.each([
    ["another account", CAROL, 0],
    ["new tokens of the same account", ALICE_NEXT, 1],
  ])("the editor's wait for earlier writes goes on to its read by account: %s", async (_name, next, reads) => {
    const lab = serve();
    const client = newClient();
    stopReset = resetOnSignOut(client);
    const write = held();
    void trackForkWrite(RES_ID, write.until);
    const view = renderHook(() => useReservationForkToEdit(RES_ID), {
      wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>,
    });
    await wait(50);
    view.unmount();
    signIn(next, "R2");
    write.release();
    await wait(100);
    expect(lab.sent.forkReads).toBe(reads);
  });
});
