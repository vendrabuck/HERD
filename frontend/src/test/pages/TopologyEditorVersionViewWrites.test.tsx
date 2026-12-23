import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Routes, Route } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeChangeset, type Node } from "@xyflow/react";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryDataRouter } from "../dataRouter";
import type { AIGenerateResponse } from "@/types/ai.types";
import type { CanvasData, CanvasNodeData } from "@/types/topology.types";

// Issues #2241 and #2242: while a stored version (or a diff) is on screen, no write and
// no booking the editor can make acts on it. Through the real page, store, and hooks,
// with every request read at the network.

const { toastError, toastSuccess } = vi.hoisted(() => ({ toastError: vi.fn(), toastSuccess: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastSuccess(msg), {
    error: toastError,
    success: toastSuccess,
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

const flowProps = vi.hoisted(() => ({ current: {} as Record<string, unknown> }));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: Record<string, unknown> & { children?: React.ReactNode }) => {
      flowProps.current = props;
      return <div data-testid="react-flow">{props.children}</div>;
    },
    Background: () => null,
    Controls: () => null,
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
import { waitForCanvasReady } from "../canvasReady";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { FORK_RESTORE_TIMEOUT_MS } from "@/api/reservations";
import { FORK_AUTOSAVE_DELAY_MS } from "@/hooks/useForkAutosave";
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
  };
  // Settled before each answer; a Response is the answer. Replaced by the tests.
  const answer = {
    put: async (): Promise<Response | void> => {},
    draft: async (): Promise<Response | void> => {},
    forkSave: async (): Promise<void> => {},
    restore: async (): Promise<Response | void> => {},
    version: async (): Promise<Response | void> => {},
  };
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
        status: "ACTIVE",
        canvas_data: OWN,
        created_at: "2026-06-01T00:00:00Z",
        updated_at: "2026-06-01T00:00:00Z",
        connections: [],
        versions,
        draft_restored_from_id: null,
      }),
    ),
    http.get(`/api/reservations/${RES_ID}/fork/versions/:version`, readVersion),
    http.put(`/api/reservations/${RES_ID}/fork/canvas`, async ({ request }) => {
      sent.drafts.push(((await request.json()) as { canvas_data: CanvasData }).canvas_data);
      sent.log.push("draft");
      const other = await answer.draft();
      sent.log.push("draft answered");
      return other ?? HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: null });
    }),
    http.post(`/api/reservations/${RES_ID}/fork/save`, async ({ request }) => {
      sent.forkSaves.push(((await request.json()) as { canvas_data: CanvasData }).canvas_data);
      await answer.forkSave();
      return HttpResponse.json({ fork_id: "fork-1", version_number: 3, released: [], built: [], unchanged_count: 0 });
    }),
    http.post(`/api/reservations/${RES_ID}/fork/versions/:version/restore`, async () => {
      sent.restores += 1;
      sent.log.push("restore");
      const other = await answer.restore();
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
    // Another person saves the topology: this page's next Save is refused.
    someoneElseSaves: () => {
      topology = { ...topology, revision: topology.revision + 1, canvas_data: THEIRS };
    },
    stored: () => topology,
  };
}

async function open(path: "live" | "plain") {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 }, mutations: { retry: false } },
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
function propose() {
  act(() =>
    (aiDialogProps.current?.onProposal as (r: AIGenerateResponse) => void)({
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
    await waitFor(() => expect(lab.sent.patches).toHaveLength(1));
    await wait(50);
    version.release();
    await waitFor(() => expect(onScreen()).toEqual(idsOf(V1_CANVAS)));
    view.unmount();
    await wait(200);
    expect(lab.sent.drafts).toEqual([]);
    expect(lab.sent.forkSaves.map(idsOf)).toEqual([["n-own"]]);
    expect(lab.sent.patches).toEqual([{ device_ids: ["d-own"] }]);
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

  describe("the hold always ends", () => {
    const NOT_SENT =
      "v1 was not restored, because the server did not answer in time. Your canvas is unchanged. You can try the restore again.";
    const LOST =
      "No usable answer came back, so the draft may have been replaced with the restored version. Reload the page before editing to see the stored draft.";
    const UNSETTLED =
      "The restored version may already be stored as the draft, so this canvas is read-only and cannot be committed. Reload the page to see the stored draft, or restore the version again.";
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
