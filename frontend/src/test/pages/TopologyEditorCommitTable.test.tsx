// Live edit's Commit as a table: for each state of the page, whether Commit is offered and
// what a press does; for each press that commits, every request with its body, every toast,
// the conflict dialog, the marks on the canvas, the canvas in the store, and what is still
// owed to the server afterwards; and one row for each answer a step can get in place of
// the good one, with the earlier steps landed. The rows say what the page does, not what
// it should do: a row named `today` records a behavior that has an issue of its own.
//
// The real page, store, and hooks, over a small reservations service at the network.
import { http, HttpResponse } from "msw";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { Routes, Route } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";
import type { AIGenerateResponse } from "@/types/ai.types";
import type { ForkSaveResult } from "@/types/reservation.types";
import { MemoryDataRouter } from "../dataRouter";

// What the person is told, in order, in the same log as the requests.
const log = vi.hoisted(() => [] as string[]);
const toasts = vi.hoisted(() => ({
  error: vi.fn(),
  custom: vi.fn(),
  dismiss: vi.fn(),
  other: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(toasts.other, {
    error: toasts.error,
    success: toasts.other,
    custom: toasts.custom,
    dismiss: toasts.dismiss,
  }),
}));

const flow = vi.hoisted(() => ({ props: {} as Record<string, unknown> }));
vi.mock("@xyflow/react", async () => ({
  ...(await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react")),
  ReactFlow: (props: Record<string, unknown>) => {
    flow.props = props;
    return <div data-testid="react-flow" />;
  },
  Background: () => null,
  Controls: () => null,
  MiniMap: () => null,
}));
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({ EquipmentBrowser: () => null }));
vi.mock("@/api/inventory", async () => ({
  ...(await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory")),
  hydrateCanvasNodes: (canvas: unknown) => Promise.resolve(canvas),
}));
const aiDialog = vi.hoisted(() => ({ onProposal: (_: AIGenerateResponse) => {} }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: typeof aiDialog) => {
    aiDialog.onProposal = props.onProposal;
    return null;
  },
}));
// The real bar. Its handler is kept as well, so a press can also be made where the bar
// offers none: the page judges every press itself.
const bar = vi.hoisted(() => ({ press: () => {} }));
vi.mock("@/components/topology-editor/LiveEditBar", async () => {
  const actual = await vi.importActual<typeof import("@/components/topology-editor/LiveEditBar")>(
    "@/components/topology-editor/LiveEditBar",
  );
  return {
    ...actual,
    LiveEditBar: (props: React.ComponentProps<typeof actual.LiveEditBar>) => {
      bar.press = props.onCommit;
      return <actual.LiveEditBar {...props} />;
    },
  };
});

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { FORK_AUTOSAVE_DELAY_MS } from "@/hooks/useForkAutosave";
import { ASK_FOR_ACCESS_TEXT } from "@/lib/deviceSetAfterSave";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";

const TOPO_ID = "topo-1";
const RES_ID = "res-1";
const BOOKED_AT = "2026-06-01T00:00:00.000Z";
const SAVED_AT = "2026-06-01T01:00:00.000Z";
const JOINED_LATER = "2026-06-01T02:00:00.000Z";

interface Line {
  id: string;
  source: string;
  target: string;
  type: string;
  data: Record<string, unknown>;
}
interface Canvas {
  nodes: ReturnType<typeof node>[];
  edges: Line[];
  selectedEdgeLayer: string;
  draftOfVersion?: number;
}

const node = (deviceId: string) => ({
  id: `n-${deviceId}`,
  type: "deviceNode",
  position: { x: 0, y: 0 },
  data: {
    device: { id: deviceId, name: `name-of-${deviceId}`, topology_type: "PHYSICAL" },
    label: `name-of-${deviceId}`,
    topologyType: "PHYSICAL",
  },
});
const line = (from: string, to: string, data: Record<string, unknown> = {}): Line => ({
  id: `${from}-${to}`,
  source: `n-${from}`,
  target: `n-${to}`,
  type: "layerEdge",
  data: { layer: "L2", ...data },
});
const canvasOf = (ids: string[], edges: Line[] = []): Canvas => ({
  nodes: ids.map(node),
  edges,
  selectedEdgeLayer: "L2",
});
const drawnIn = (canvas: Canvas) => canvas.nodes.map((n) => n.data.device.id);
const named = (canvas: Canvas) =>
  [...drawnIn(canvas), ...canvas.edges.map((e) => e.id)].join(" ") || "nothing";

/** An answer in place of the service's own. */
type Answer = () => Response | Promise<Response>;
const says =
  (status: number, detail?: unknown): Answer =>
  () =>
    HttpResponse.json(detail === undefined ? {} : { detail }, { status });
const noAnswer: Answer = () => HttpResponse.error();
const htmlPage =
  (status: number): Answer =>
  () =>
    new HttpResponse("<html></html>", { status, headers: { "Content-Type": "text/html" } });

// The steps of a Commit, in the order it takes them.
const STEPS = [
  "version read",
  "second read",
  "read before the add",
  "add",
  "save",
  "read before the removal",
  "removal",
] as const;
type Step = (typeof STEPS)[number];

interface LabStart {
  booked?: Record<string, string>;
  draft?: Canvas;
  saved?: Canvas;
  /** Another user's: only the admin lookup answers it. */
  someoneElses?: boolean;
}

/** The reservation of a and b; v1 and the draft draw both, with a line. */
function startLab({ booked, draft, saved, someoneElses = false }: LabStart = {}) {
  const v1 = saved ?? canvasOf(["a", "b"], [line("a", "b")]);
  const lab = {
    booked: { ...(booked ?? { a: BOOKED_AT, b: BOOKED_AT }) } as Record<string, string>,
    draft: draft ?? v1,
    versions: [v1],
    /** One answer in place of the service's own at that step of the next Commit. */
    instead: {} as Partial<Record<Step, Answer>>,
    /** The answer of an ordinary read, while the page opens. */
    forkRead: null as Answer | null,
    reservationRead: null as Answer | null,
    restore: null as Answer | null,
    drafts: [] as string[],
    /** The devices whose names were read from the inventory. */
    namesRead: [] as string[],
    /** Waited for before the answer at that step. */
    hold: {} as Partial<Record<Step, Promise<void>>>,
    arrived: [] as Step[],
    skipped: [] as { edge_id: string }[],
    /** Runs right before the next save is answered. */
    whileSaving: null as (() => void) | null,
    /** Whether a Commit is out, and what it has read and sent so far. */
    committing: false,
    saves: 0,
    /** The reads of the reservation no Commit waits for. */
    backgroundReads: 0,
  };
  const at = async (step: Step, own: () => Response): Promise<Response> => {
    lab.arrived.push(step);
    await lab.hold[step];
    const instead = lab.instead[step];
    delete lab.instead[step];
    return instead ? instead() : own();
  };
  const reservation = () => ({
    id: RES_ID,
    user_id: "u",
    owner_name: "u",
    device_ids: Object.keys(lab.booked),
    device_added_at: lab.booked,
    topology_id: TOPO_ID,
    topology_type: "PHYSICAL",
    purpose: "p",
    start_time: BOOKED_AT,
    end_time: "2026-06-02T00:00:00Z",
    status: "ACTIVE",
    created_at: BOOKED_AT,
  });
  const summary = (_: Canvas, index: number) => ({
    id: `fv-${index + 1}`,
    fork_id: "fork-1",
    version_number: index + 1,
    restored_from_id: null,
    created_at: index === 0 ? SAVED_AT : `2026-06-01T03:00:0${index}.000Z`,
  });
  const forkNow = () => ({
    id: "fork-1",
    reservation_id: RES_ID,
    parent_topology_id: TOPO_ID,
    parent_version_id: null,
    status: "ACTIVE",
    canvas_data: lab.draft,
    created_at: BOOKED_AT,
    updated_at: SAVED_AT,
    connections: [],
    versions: lab.versions.map(summary).reverse(),
    draft_restored_from_id: null,
  });
  const readReservation = (asked: string, answerOf: (found: ReturnType<typeof reservation>) => object) => {
    const own = () => HttpResponse.json(answerOf(reservation()));
    if (!lab.committing) return lab.reservationRead?.() ?? own();
    const step = readOf(lab);
    // The page also reads the reservation again by itself after each change it sent.
    if (step === undefined) {
      lab.backgroundReads += 1;
      return own();
    }
    log.push(asked);
    return at(step, own);
  };
  const base = `/api/reservations/${RES_ID}`;
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
    http.get("/api/inventory/templates", () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 })),
    http.post("/api/cabling/pathfind/batch", () => HttpResponse.json({ results: [] })),
    http.post("/api/inventory/devices/batch", async ({ request }) => {
      const ids = ((await request.json()) as { device_ids: string[] }).device_ids;
      lab.namesRead.push(...ids);
      return HttpResponse.json({ items: ids.map((id) => ({ id, name: `name-of-${id}` })) });
    }),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
      HttpResponse.json({
        id: TOPO_ID,
        name: "Parent",
        created_by: "u",
        owner_name: "u",
        created_at: BOOKED_AT,
        updated_at: BOOKED_AT,
        canvas_data: canvasOf(["parent"]),
      }),
    ),
    http.get(base, () =>
      someoneElses
        ? HttpResponse.json({ detail: "Reservation not found" }, { status: 404 })
        : readReservation("GET reservation", (found) => found),
    ),
    http.get("/api/reservations/", ({ request }) => {
      const asked = new URL(request.url).searchParams;
      if (asked.get("id") !== RES_ID) return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 1 });
      return readReservation("LOOK UP reservation", (found) => ({ items: [found], total: 1, skip: 0, limit: 1 }));
    }),
    http.get(`${base}/fork`, () => lab.forkRead?.() ?? HttpResponse.json(forkNow())),
    http.get(`${base}/fork/versions/:id`, ({ params }) => {
      const index = Number(String(params.id).slice("fv-".length)) - 1;
      const answer = () => HttpResponse.json({ ...summary(lab.versions[index], index), canvas_data: lab.versions[index] });
      if (!lab.committing) return answer();
      log.push(`GET version ${index + 1}`);
      return at("version read", answer);
    }),
    http.post(`${base}/fork/versions/:id/restore`, () =>
      lab.restore?.() ?? HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: "fv-1" }),
    ),
    http.put(`${base}/fork/canvas`, async ({ request }) => {
      const canvas = ((await request.json()) as { canvas_data: Canvas }).canvas_data;
      lab.drafts.push(`${named(canvas)}, of v${canvas.draftOfVersion}`);
      return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [] });
    }),
    http.patch(base, async ({ request }) => {
      const body = (await request.json()) as { device_ids: string[] };
      expect(Object.keys(body)).toEqual(["device_ids"]);
      log.push(`PATCH devices ${body.device_ids.join(" ")}`);
      return at(lab.saves > 0 ? "removal" : "add", () => {
        lab.booked = Object.fromEntries(body.device_ids.map((id) => [id, lab.booked[id] ?? JOINED_LATER]));
        return HttpResponse.json(reservation());
      });
    }),
    http.post(`${base}/fork/save`, async ({ request }) => {
      const body = (await request.json()) as { canvas_data: Canvas };
      log.push(`SAVE ${named(body.canvas_data)}`);
      // Exactly the canvas on screen, and the order of the write.
      expect(body).toEqual({
        canvas_data: canvasOnScreen(),
        write_order: { session_id: expect.any(String), number: expect.any(Number) },
        made_from: { version: expect.any(Number), canvas_id: expect.any(String) },
      });
      const answer = await at("save", () => {
        lab.versions.push(body.canvas_data);
        lab.draft = body.canvas_data;
        return HttpResponse.json({
          fork_id: "fork-1",
          version_number: lab.versions.length,
          released: [],
          built: [],
          unchanged_count: 0,
          constrained_edges_skipped: lab.skipped,
        });
      });
      lab.whileSaving?.();
      if (answer.ok) lab.saves += 1;
      return answer;
    }),
  );
  return lab;
}
type Lab = ReturnType<typeof startLab>;

/** Which step a read of the reservation is, or undefined for one the Commit does not wait for. */
function readOf({ arrived, saves }: { arrived: Step[]; saves: number }): Step | undefined {
  const next: Step =
    saves > 0
      ? "read before the removal"
      : arrived.at(-1) === "version read"
        ? "second read"
        : "read before the add";
  return arrived.includes(next) || (saves === 0 && arrived.includes("add")) ? undefined : next;
}

const store = () => useTopologyStore.getState();
// The canvas a save is sent when the store holds nothing but the person's own drawing. Kept
// from the press on, since the page empties the store when it is left.
let pressedWith: Canvas | null = null;
const canvasOnScreen = () => pressedWith!;

const COMMIT = "Commit to reservation";
const commitButton = () => screen.getByRole("button", { name: COMMIT });

/** Opens the editor of the lab's reservation; without a lab, does not wait for Commit. */
async function openEditor(lab?: Lab, at = `/topology/${TOPO_ID}?reservationId=${RES_ID}`) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[at]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  if (!lab) return;
  await waitForCanvasReady();
  await waitFor(() => expect(commitButton()).toBeEnabled());
  // A booked device the draft does not draw is named by the inventory: that answer is here
  // before the test goes on, since a message may name it.
  const unnamed = Object.keys(lab.booked).filter((id) => !drawnIn(lab.draft).includes(id));
  if (unnamed.length === 0) return;
  await waitFor(() => expect(lab.namesRead).toEqual(expect.arrayContaining(unnamed)));
  await settle();
}

function press(lab: Lab, how: () => void = () => fireEvent.click(commitButton())) {
  log.length = 0;
  Object.assign(lab, { committing: true, saves: 0, backgroundReads: 0, arrived: [] });
  const { nodes, edges, selectedEdgeLayer } = store();
  pressedWith = structuredClone({ nodes, edges, selectedEdgeLayer }) as unknown as Canvas;
  how();
}

/** Presses Commit and waits for its end: the bar offers Commit again. */
async function commit(lab: Lab): Promise<string[]> {
  press(lab);
  await waitFor(() => expect(commitButton()).toBeEnabled(), { timeout: 5000 });
  lab.committing = false;
  return [...log];
}

const settle = () => act(() => new Promise((resolve) => setTimeout(resolve, 30)));

/** Leaves the page and answers which drafts that sent. */
async function leave(lab: Lab): Promise<string[]> {
  const before = lab.drafts.length;
  cleanup();
  await settle();
  return lab.drafts.slice(before);
}

const change = (next: (s: { nodes: unknown[]; edges: unknown[] }) => { nodes?: unknown[]; edges?: unknown[] }) =>
  act(() => useTopologyStore.setState((s) => next(s) as Partial<typeof s>));
const draw = (id: string) => change((s) => ({ nodes: [...s.nodes, node(id)] }));
const takeOff = (...ids: string[]) =>
  change((s) => ({
    nodes: s.nodes.filter((n) => !ids.some((id) => (n as { id: string }).id === `n-${id}`)),
    edges: s.edges.filter((e) => !ids.some((id) => (e as Line).id.split("-").includes(id))),
  }));
const move = (id: string) =>
  change((s) => ({
    nodes: s.nodes.map((n) => ((n as { id: string }).id === `n-${id}` ? { ...(n as object), position: { x: 9, y: 9 } } : n)),
  }));

const conflictDialog = () =>
  screen.queryByText("Ports are claimed")?.closest("dialog")?.hasAttribute("open") ?? false;
const inRed = () => {
  const { nodes, edges } = flow.props as { nodes: { id: string; data: object }[]; edges: { id: string; data: object }[] };
  return [
    ...nodes.filter((n) => (n.data as { l3ValidationInvalid?: boolean }).l3ValidationInvalid),
    ...edges.filter((e) => (e.data as { serverInvalidReason?: string }).serverInvalidReason),
  ].map((item) => item.id);
};
const DRAFT_STATES = ["Draft up to date", "Saving draft...", "Draft saved", "Draft save failed"];
const draftState = () => DRAFT_STATES.find((text) => screen.queryByText(text) !== null);

const described = (options: { id?: string; duration?: number; className?: string } = {}) => {
  const words = [options.duration === Infinity && "stays", options.className && "breaks long words", options.id];
  const told = words.filter(Boolean).join(", ");
  return told ? ` [${told}]` : "";
};

const realSetTimeout = globalThis.setTimeout;
beforeEach(() => {
  store().clearTopology();
  toasts.error.mockImplementation((message: unknown, options?: object) => {
    log.push(`ERROR ${toastText(message)}${described(options)}`);
  });
  toasts.dismiss.mockImplementation((id?: string) => {
    // The page takes this one down when it is left, a Commit out or not.
    if (id !== "left-out-proposal") log.push(`take down ${id}`);
  });
  toasts.other.mockImplementation((message: unknown) => {
    log.push(`TOAST ${toastText(message)}`);
  });
  toasts.custom.mockImplementation((message: unknown, options?: object) => {
    const { result, deviceLabels } = (
      message as (t: { id: string }) => React.ReactElement<{ result: ForkSaveResult; deviceLabels: Record<string, string> }>
    )({ id: "t" }).props;
    const names = Object.entries(deviceLabels).map(([id, name]) => (name === `name-of-${id}` ? id : `${id}=${name}`));
    log.push(`SAVED v${result.version_number}, naming ${names.sort().join(" ")}${described(options)}`);
  });
  // The autosave's own timer never fires here, so on a slow host no draft slips in between:
  // what the page still owes the server is read from the draft it sends when it is left.
  vi.spyOn(globalThis, "setTimeout").mockImplementation(((run: () => void, ms?: number, ...args: []) =>
    ms === FORK_AUTOSAVE_DELAY_MS ? realSetTimeout(() => {}, 0) : realSetTimeout(run, ms, ...args)) as typeof setTimeout);
});
afterEach(() => {
  cleanup();
  onlineManager.setOnline(true);
  useAuthStore.setState({ user: null });
  vi.restoreAllMocks();
  vi.clearAllMocks();
  store().clearTopology();
});

// Every Commit that starts takes down what an earlier one left on screen.
const TAKES_DOWN = [
  "take down device-set-after-save",
  "take down offline-commit",
  "take down commit-may-be-stored",
];

interface Row {
  name: string;
  start?: LabStart;
  /** What the person did since the page opened. */
  edit?: () => void;
  /** What changed elsewhere, or in the service, since the page opened. */
  meanwhile?: (lab: Lab) => void;
  instead?: Partial<Record<Step, Answer>>;
  /** After the lines that take the last Commit's messages down: what went out and was said. */
  sends: string[];
  /** What the next press does, with every step answered. */
  again?: string[];
  /** The drafts sent when the page is left right after the Commit. */
  owes: string[];
  /** What the bar says of the draft: "Draft saved" unless the row says otherwise. */
  draftState?: string;
  conflict?: boolean;
  red?: string[];
}

function pinCommit(row: Row) {
  const { name, start, edit, meanwhile, instead, sends, again, owes, conflict = false, red = [] } = row;
  const upToTheEnd = async () => {
    const lab = startLab(start);
    await openEditor(lab);
    edit?.();
    meanwhile?.(lab);
    Object.assign(lab.instead, instead);
    const before = store();
    const told = await commit(lab);
    return { lab, before, told };
  };
  it(name, async () => {
    const { lab, before, told } = await upToTheEnd();
    expect(told).toEqual([...TAKES_DOWN, ...sends]);
    expect(lab.instead).toEqual({});
    // No Commit writes to the canvas.
    expect(store().nodes).toBe(before.nodes);
    expect(store().edges).toBe(before.edges);
    expect(conflictDialog()).toBe(conflict);
    await waitFor(() => expect(inRed()).toEqual(red));
    expect(draftState()).toBe(row.draftState ?? STORED);
    if (again) expect(await commit(lab)).toEqual([...TAKES_DOWN, ...again]);
    if (again) expect(inRed()).toEqual([]);
  });
  it(`${name}: what leaving the page then sends`, async () => {
    const { lab } = await upToTheEnd();
    expect(await leave(lab)).toEqual(owes);
  });
}

const CLEAN = "Draft up to date";
const STORED = "Draft saved";

describe("a Commit whose every step is answered", () => {
  const rows: Row[] = [
    {
      name: "with nothing changed sends the save alone",
      sends: ["SAVE a b a-b", "SAVED v2, naming a b"],
      again: ["SAVE a b a-b", "SAVED v3, naming a b"],
      owes: [],
    },
    {
      name: "with a node moved sends the save alone",
      edit: () => move("a"),
      sends: ["SAVE a b a-b", "SAVED v2, naming a b"],
      owes: [],
    },
    {
      name: "with a line drawn sends the save alone",
      edit: () => change((s) => ({ edges: [...s.edges, line("b", "a", { layer: "L1" })] })),
      sends: ["SAVE a b a-b b-a", "SAVED v2, naming a b"],
      owes: [],
    },
    {
      name: "with a device drawn adds it to the reservation as it is booked then, and saves after that",
      edit: () => draw("n"),
      meanwhile: (lab) => (lab.booked.c = JOINED_LATER),
      sends: ["GET reservation", "PATCH devices a b c n", "SAVE a b n a-b", "SAVED v2, naming a b n"],
      again: ["SAVE a b n a-b", "SAVED v3, naming a b n"],
      owes: [],
    },
    {
      name: "with a device taken off saves first, and takes it off the reservation as it is booked then",
      edit: () => takeOff("b"),
      meanwhile: (lab) => (lab.booked.c = JOINED_LATER),
      sends: ["SAVE a", "SAVED v2, naming a b", "GET reservation", "PATCH devices a c"],
      again: ["SAVE a", "SAVED v3, naming a"],
      owes: [],
    },
    {
      name: "with one drawn and one taken off adds, saves, and removes, in that order",
      edit: () => {
        draw("n");
        takeOff("b");
      },
      sends: [
        "GET reservation",
        "PATCH devices a b n",
        "SAVE a n",
        "SAVED v2, naming a b n",
        "GET reservation",
        "PATCH devices a n",
      ],
      again: ["SAVE a n", "SAVED v3, naming a n"],
      owes: [],
    },
    {
      name: "with one taken off that somebody else took off the reservation meanwhile sends no removal",
      edit: () => takeOff("b"),
      meanwhile: (lab) => delete lab.booked.b,
      sends: ["SAVE a", "SAVED v2, naming a b", "GET reservation"],
      again: ["SAVE a", "SAVED v3, naming a"],
      owes: [],
    },
    {
      name: "with everything drawn taken off keeps a booked device the canvas never held",
      start: { booked: { a: BOOKED_AT, b: BOOKED_AT, x: BOOKED_AT } },
      edit: () => takeOff("a", "b"),
      sends: ["SAVE nothing", "SAVED v2, naming a b", "GET reservation", "PATCH devices x"],
      again: ["SAVE nothing", "SAVED v3, naming "],
      owes: [],
    },
    {
      name: "with every booked device taken off and one drawn is no empty reservation",
      edit: () => {
        draw("n");
        takeOff("a", "b");
      },
      sends: [
        "GET reservation",
        "PATCH devices a b n",
        "SAVE n",
        "SAVED v2, naming a b n",
        "GET reservation",
        "PATCH devices n",
      ],
      owes: [],
    },
    {
      name: "with a device taken off that the reservation did not hold names it, for the lines the save released",
      start: { booked: { a: BOOKED_AT } },
      edit: () => takeOff("b"),
      sends: ["SAVE a", "SAVED v2, naming a b"],
      again: ["SAVE a", "SAVED v3, naming a"],
      owes: [],
    },
    {
      name: "with one taken off in an earlier visit reads the version and the reservation for it first",
      start: { draft: { ...canvasOf(["a"]), draftOfVersion: 1 } },
      sends: [
        "GET version 1",
        "GET reservation",
        "SAVE a",
        "SAVED v2, naming a b",
        "GET reservation",
        "PATCH devices a",
      ],
      again: ["SAVE a", "SAVED v3, naming a"],
      owes: [],
    },
    {
      name: "with a line the save could not wire says so until dismissed, and marks the line",
      edit: () => move("a"),
      meanwhile: (lab) => lab.skipped.push({ edge_id: "a-b" }),
      sends: ["SAVE a b a-b", "SAVED v2, naming a b [stays]"],
      owes: [],
      red: ["a-b"],
    },
  ];
  rows.forEach(pinCommit);

  it("the draft of an edit made after it names the version it saved", async () => {
    const lab = startLab();
    await openEditor(lab);
    await commit(lab);
    move("b");
    expect(await leave(lab)).toEqual(["a b a-b, of v2"]);
  });

  it("the draft of an edit made after a refused one names the version before", async () => {
    const lab = startLab({ draft: { ...canvasOf(["a", "b"]), draftOfVersion: 1 } });
    await openEditor(lab);
    lab.instead.save = says(409, "Fork is not ACTIVE");
    await commit(lab);
    move("b");
    expect(await leave(lab)).toEqual(["a b, of v1"]);
  });
});

// A Commit that takes every step: e was taken off in an earlier visit, b is taken off now,
// and n is drawn now.
const EVERY_STEP: Pick<Row, "start" | "edit"> = {
  start: {
    booked: { a: BOOKED_AT, b: BOOKED_AT, e: BOOKED_AT },
    saved: canvasOf(["a", "b", "e"]),
    draft: { ...canvasOf(["a", "b"]), draftOfVersion: 1 },
  },
  edit: () => {
    draw("n");
    takeOff("b");
  },
};
const VERSION = "GET version 1";
const READ = "GET reservation";
const ADD = "PATCH devices a b e n";
const SAVE = "SAVE a n";
const REMOVE = "PATCH devices a n";
const DEVICES_ADDED = [VERSION, READ, READ, ADD];
const REMOVED = [READ, REMOVE];
const WHOLE = [...DEVICES_ADDED, SAVE, "SAVED v2, naming a b e n", ...REMOVED];
// The next Commit after one whose devices were added and whose save was refused.
const WHOLE_BUT_THE_ADD = [VERSION, READ, SAVE, "SAVED v2, naming a b e n", ...REMOVED];
const OWED = ["a n, of v1"];

const VERSION_UNREAD =
  "ERROR Could not read the saved version your draft was edited from, so nothing was committed. Commit again to retry.";
const RESERVATION_UNREAD =
  "ERROR Could not load this reservation, so nothing was committed; reload the page to try again";
const WRAPS = " [breaks long words]";
const isolate = (name: string) => `\u2068${name}\u2069`;

describe("a Commit that takes every step", () => {
  pinCommit({ name: "takes them in this order", ...EVERY_STEP, sends: WHOLE, owes: [] });

  it.each(STEPS)("a second press while the %s is out sends nothing, and the canvas waits for the last answer", async (step) => {
    const lab = startLab(EVERY_STEP.start);
    await openEditor(lab);
    EVERY_STEP.edit!();
    let release!: () => void;
    lab.hold[step] = new Promise((resolve) => (release = resolve));
    press(lab);
    await waitFor(() => expect(lab.arrived.at(-1)).toBe(step));
    await settle();
    const committing = screen.getByRole("button", { name: "Committing..." });
    expect(committing).toBeDisabled();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeDisabled();
    expect(flow.props.nodesDraggable).toBe(false);
    fireEvent.click(committing);
    release();
    await waitFor(() => expect(commitButton()).toBeEnabled());
    expect(flow.props.nodesDraggable).toBe(true);
    expect(log).toEqual([...TAKES_DOWN, ...WHOLE]);
  });

  it.each(STEPS)("goes on to its end when the page is left while the %s is out", async (step) => {
    const lab = startLab(EVERY_STEP.start);
    await openEditor(lab);
    EVERY_STEP.edit!();
    let release!: () => void;
    lab.hold[step] = new Promise((resolve) => (release = resolve));
    press(lab);
    await waitFor(() => expect(lab.arrived.at(-1)).toBe(step));
    // The canvas is owed until its save is answered, and no longer.
    expect(await leave(lab)).toEqual(STEPS.indexOf(step) <= STEPS.indexOf("save") ? OWED : []);
    release();
    await waitFor(() => expect(log).toEqual([...TAKES_DOWN, ...WHOLE]));
  });

  it("the message of the save has a button that closes it and no other", async () => {
    const lab = startLab();
    await openEditor(lab);
    await commit(lab);
    const message = toasts.custom.mock.calls[0][0] as (t: { id: string }) => React.ReactElement;
    render(message({ id: "the-saved-toast" }));
    log.length = 0;
    fireEvent.click(screen.getByRole("button", { name: /dismiss/i }));
    expect(log).toEqual(["take down the-saved-toast"]);
  });
});

describe("a read a Commit needs that fails: nothing goes out after it", () => {
  const FAILURES: [string, Answer][] = [
    ["a 503", says(503, "Service unreachable")],
    ["a 404", says(404, "Not found")],
    ["no answer", noAnswer],
  ];
  for (const [answer, instead] of FAILURES) {
    pinCommit({
      name: `the version, with ${answer}`,
      ...EVERY_STEP,
      instead: { "version read": instead },
      sends: [VERSION, VERSION_UNREAD],
      again: WHOLE,
      owes: OWED,
      draftState: CLEAN,
    });
    pinCommit({
      name: `the reservation, read for that version, with ${answer}`,
      ...EVERY_STEP,
      instead: { "second read": instead },
      sends: [VERSION, READ, RESERVATION_UNREAD],
      again: WHOLE,
      owes: OWED,
      draftState: CLEAN,
    });
    pinCommit({
      name: `the reservation, read before the devices are added, with ${answer}`,
      ...EVERY_STEP,
      instead: { "read before the add": instead },
      sends: [VERSION, READ, READ, RESERVATION_UNREAD],
      again: WHOLE,
      owes: OWED,
      draftState: CLEAN,
    });
  }

  it("today: an answer with no list of devices ends that Commit, and every later press does and says nothing", async () => {
    const lab = startLab(EVERY_STEP.start);
    await openEditor(lab);
    EVERY_STEP.edit!();
    lab.instead["read before the add"] = () => HttpResponse.json({ id: RES_ID });
    expect(await commit(lab)).toEqual([...TAKES_DOWN, VERSION, READ, READ, RESERVATION_UNREAD]);
    press(lab);
    await settle();
    expect(log).toEqual([]);
    expect(commitButton()).toBeEnabled();
  });
});

const CHANGED_ELSEWHERE = "Reservation was changed by another edit during the update; nothing was changed";
const LINE_REFUSED = {
  detail: "The reservation's wiring has unreachable edges in the cabling graph: e1 (no_path)",
  unreachable_edges: [{ source_device_id: "a", target_device_id: "b", reason: "no_path" }],
  wiring_of: "reservation",
};

describe("the devices drawn are not added: no save goes out, and the canvas is still owed", () => {
  // The device is booked all the same: by this PATCH, or elsewhere since.
  const CELLS: [string, Answer, boolean][] = [
    ["a refusal", says(403, "Not allowed"), false],
    ["a 503", says(503, "Cabling unreachable"), false],
    ["a 500", says(500, "Internal error"), true],
    ["a 502", htmlPage(502), true],
    ["no answer", noAnswer, true],
  ];
  it.each(CELLS)("after %s, then taken off the canvas again: it leaves the reservation only when this PATCH may have booked it", async (_name, answer, mayBeBooked) => {
    const lab = startLab();
    await openEditor(lab);
    draw("n");
    lab.instead.add = () => {
      lab.booked.n = JOINED_LATER;
      return answer();
    };
    await commit(lab);
    await settle();
    expect(lab.backgroundReads).toBe(mayBeBooked ? 1 : 0);
    takeOff("n");
    // Its name is read, since neither the canvas nor the stored fork has it.
    await settle();
    expect(await commit(lab)).toEqual([
      ...TAKES_DOWN,
      "SAVE a b a-b",
      ...(mayBeBooked
        ? ["SAVED v2, naming a b n", "GET reservation", "PATCH devices a b"]
        : ["SAVED v2, naming a b"]),
    ]);
  });

  const REFUSALS: [string, Answer, string][] = [
    ["a 400 in words", says(400, "Cannot update a COMPLETED reservation"), "Cannot update a COMPLETED reservation"],
    ["a 409 for another edit", says(409, CHANGED_ELSEWHERE), CHANGED_ELSEWHERE],
    ["a 403", says(403, "Not allowed"), "Not allowed"],
    ["no detail", says(400), "Failed to update the reservation's device set"],
    [
      "a 409 for the window, which names a device as the canvas draws it, taken off or not",
      () =>
        HttpResponse.json(
          { detail: "Time conflict: devices ['n', 'e']", conflicts: [{ device_id: "n" }, { device_id: "e" }] },
          { status: 409 },
        ),
      "Update refused: 2 devices are booked in this window\n" +
        `${isolate("name-of-n")}: busy in this window\n${isolate("name-of-e")}: busy in this window${WRAPS}`,
    ],
    [
      "a 400 for a line of the last committed canvas, which names a device taken off and says what to commit first",
      () => HttpResponse.json(LINE_REFUSED, { status: 400 }),
      "Update refused: 1 line of the reservation's wiring cannot be wired\n" +
        `${isolate("name-of-a")} to ${isolate("name-of-b")}: no cable path\n` +
        `The last committed canvas has this line. Commit without the new devices first, then add them.${WRAPS}`,
    ],
  ];
  for (const [answer, instead, text] of REFUSALS) {
    pinCommit({
      name: `after ${answer}`,
      ...EVERY_STEP,
      instead: { add: instead },
      sends: [...DEVICES_ADDED, `ERROR ${text}`],
      again: WHOLE,
      owes: OWED,
      draftState: CLEAN,
    });
  }
  it("names a device as the canvas draws it, not by the name the fork was stored with", async () => {
    const lab = startLab();
    await openEditor(lab);
    // What hydration leaves of a device renamed in the inventory since the fork was stored.
    change((s) => ({
      nodes: (s.nodes as ReturnType<typeof node>[]).map((n) =>
        n.id === "n-a" ? { ...n, data: { ...n.data, device: { ...n.data.device, name: "renamed-a" } } } : n,
      ),
    }));
    draw("n");
    lab.instead.add = () => HttpResponse.json(LINE_REFUSED, { status: 400 });
    expect((await commit(lab)).at(-1)).toContain(`${isolate("renamed-a")} to ${isolate("name-of-b")}: no cable path`);
  });

  // Whether they were added is not known: the reservation is read again without waiting.
  const UNKNOWN: [string, Answer, string][] = [
    ["a 500", says(500, "Internal error"), "Internal error"],
    ["a 502", htmlPage(502), "Failed to update the reservation's device set"],
    ["a 504", says(504, "Timed out"), "Timed out"],
    ["no answer", noAnswer, "Failed to update the reservation's device set"],
    [
      "a 503, which changed nothing",
      says(503, "Cabling unreachable"),
      "The reservation was not changed. Try again in a minute. Reason: Cabling unreachable",
    ],
  ];
  for (const [answer, instead, text] of UNKNOWN) {
    pinCommit({
      name: `after ${answer}`,
      ...EVERY_STEP,
      instead: { add: instead },
      sends: [...DEVICES_ADDED, `ERROR ${text}`],
      again: WHOLE,
      owes: OWED,
      draftState: CLEAN,
    });
  }
});

describe("the save is refused with the devices added: no device is taken off, and the canvas is still owed", () => {
  interface Refused {
    name: string;
    answer: Answer;
    told: string[];
    conflict?: boolean;
    red?: string[];
    draftState?: string;
  }
  const PLAIN = "ERROR Failed to save the reservation fork";
  const MAY_BE_STORED =
    "ERROR No usable answer came back, so this Commit may still be stored. Your canvas is unchanged. Commit again to make sure it is stored. [stays, commit-may-be-stored]";
  const claim = { reservation_id: "res-9", device_id: "a", port: "eth1" };
  const route = (node_id: string, reason: string) => ({ node_id, device_id: "a", index: 0, reason, detail: null });
  const ROWS: Refused[] = [
    {
      name: "a port another reservation claims opens the conflict dialog",
      answer: says(409, { message: "Ports are claimed", conflicts: [claim] }),
      told: [],
      conflict: true,
    },
    {
      name: "a port claim that also names devices opens the conflict dialog alone",
      answer: says(409, { error: "fork_device_not_member", device_ids: ["n"], message: "Ports are claimed", conflicts: [claim] }),
      told: [],
      conflict: true,
    },
    {
      name: "a claim that is not in shape is told by its message",
      answer: says(409, { message: "Ports are claimed", conflicts: [{ ...claim, port: 7 }] }),
      told: ["ERROR Ports are claimed"],
    },
    {
      name: "devices not on the reservation are named, one the canvas does not draw in words",
      answer: says(409, { error: "fork_device_not_member", device_ids: ["n", "b"] }),
      told: [
        `ERROR These devices are not part of the reservation: ${isolate("name-of-n")}, Unknown device${WRAPS}`,
      ],
    },
    {
      name: "routes that cannot work are counted, and their device is marked",
      answer: says(409, {
        error: "l3_intent_invalid",
        invalid_routes: [route("n-a", "l3_bad_destination"), route("n-a", "l3_unknown_interface")],
      }),
      told: ["ERROR Routing intent refused: 2 problems"],
      red: ["n-a"],
    },
    {
      name: "one route that cannot work beside one that is only told twice counts as one problem",
      answer: says(409, {
        error: "l3_intent_invalid",
        invalid_routes: [route("n-a", "l3_bad_destination"), route("n-n", "l3_duplicate_route")],
      }),
      told: ["ERROR Routing intent refused: 1 problem"],
      red: ["n-a"],
    },
    {
      name: "a routing intent that cannot be read names its device",
      answer: says(422, { error: "l3_intent_malformed", node_id: "n-a", message: "switch 3f2b9c1e-1111-4222-8333-444455556666 has 1001 distinct routes" }),
      told: [`ERROR Routing intent malformed: switch ${isolate("name-of-a")} has 1001 distinct routes${WRAPS}`],
    },
    {
      name: "a routing intent that cannot be read, with a blank reason",
      answer: says(422, { error: "l3_intent_malformed", node_id: "n-a", message: " " }),
      told: [`ERROR Routing intent malformed: no reason given${WRAPS}`],
    },
    {
      name: "a routing intent that could not be checked is refused, not called possibly stored",
      answer: says(503, { error: "l3_config_unavailable" }),
      told: ["ERROR Could not verify routing intent: inventory unavailable"],
    },
    { name: "a 409 in words", answer: says(409, "Fork is not ACTIVE"), told: ["ERROR Fork is not ACTIVE"] },
    {
      name: "a canvas older than the stored one",
      answer: says(409, { error: "fork_canvas_superseded", message: "a newer canvas is stored" }),
      told: ["ERROR a newer canvas is stored"],
    },
    {
      name: "a save the server gave up and did not store",
      answer: says(503, { error: "fork_save_too_late", message: "Nothing was stored" }),
      told: ["ERROR Nothing was stored"],
    },
    {
      name: "a 503 of a save that edits of the devices outran stored nothing",
      answer: says(503, { error: "fork_device_set_changed", message: "Nothing was stored. Try again." }),
      told: ["ERROR Nothing was stored. Try again."],
    },
    { name: "a 403 in words", answer: says(403, "Not allowed"), told: ["ERROR Not allowed"] },
    { name: "a 404 with no detail", answer: says(404), told: [PLAIN] },
    { name: "a 422 list", answer: says(422, [{ loc: ["body"], msg: "Field required", type: "missing" }]), told: ["ERROR body: Field required"] },
    { name: "a 500 may be stored", answer: says(500, "Internal error"), told: [MAY_BE_STORED] },
    { name: "a 502 page may be stored", answer: htmlPage(502), told: [MAY_BE_STORED] },
    { name: "a 503 in words may be stored", answer: says(503, "Cabling unreachable"), told: [MAY_BE_STORED] },
    { name: "a 504 may be stored", answer: says(504, "Timed out"), told: [MAY_BE_STORED] },
    { name: "no answer may be stored", answer: noAnswer, told: [MAY_BE_STORED] },
  ];
  for (const { name, answer, told, conflict, red, draftState = CLEAN } of ROWS) {
    pinCommit({
      name,
      ...EVERY_STEP,
      instead: { save: answer },
      sends: [...DEVICES_ADDED, SAVE, ...told],
      // The dialog stays until it is closed.
      again: conflict ? undefined : WHOLE_BUT_THE_ADD,
      owes: OWED,
      draftState,
      conflict,
      red,
    });
  }

  it("the devices it added are the canvas's: taken off again, they leave with the next save", async () => {
    const lab = startLab();
    await openEditor(lab);
    draw("n");
    lab.instead.save = says(409, "Fork is not ACTIVE");
    await commit(lab);
    takeOff("n");
    await settle();
    expect(await commit(lab)).toEqual([
      ...TAKES_DOWN,
      "SAVE a b a-b",
      "SAVED v2, naming a b n",
      "GET reservation",
      "PATCH devices a b",
    ]);
  });

  it("today: a save answered with no result says nothing, and gives the canvas back", async () => {
    const lab = startLab();
    await openEditor(lab);
    lab.instead.save = () => HttpResponse.json(null);
    expect(await commit(lab)).toEqual([...TAKES_DOWN, "SAVE a b a-b"]);
    expect(flow.props.nodesDraggable).toBe(true);
  });

  it("with nothing changed since the last save, a save that may be stored makes the canvas owed, and another refusal does not", async () => {
    for (const [answer, owed] of [
      [says(504), ["a b a-b, of v1"]],
      [says(409, "Fork is not ACTIVE"), []],
    ] as const) {
      const lab = startLab();
      await openEditor(lab);
      lab.instead.save = answer;
      await commit(lab);
      expect(await leave(lab)).toEqual(owed);
    }
  });
});

describe("the canvas is saved and the devices taken off stay: the canvas is not owed, the removal is", () => {
  const STILL_ON = `ERROR Canvas saved, but 2 devices are still on the reservation: ${isolate("name-of-b")}, ${isolate("name-of-e")}.`;
  const NOT_CONFIRMED = `ERROR Canvas saved, but taking 2 devices off the reservation was not confirmed: ${isolate("name-of-b")}, ${isolate("name-of-e")}.`;
  const END = " [stays, breaks long words, device-set-after-save]";
  const RETRY = "Commit again to retry.";
  const RELOAD = "Reload the page to see the reservation as it is now.";
  const ROWS: [string, Step, Answer, string][] = [
    ["the read before it fails", "read before the removal", says(503, "Service unreachable"), `${STILL_ON} Service unreachable. ${RETRY}${END}`],
    ["the read before it gets no answer", "read before the removal", noAnswer, `${NOT_CONFIRMED} The server did not answer. ${RETRY}${END}`],
    ["the reservation has ended", "removal", says(400, "Cannot update a COMPLETED reservation"), `${STILL_ON} Cannot update a COMPLETED reservation. ${RELOAD}${END}`],
    ["another edit came first", "removal", says(409, CHANGED_ELSEWHERE), `${STILL_ON} ${CHANGED_ELSEWHERE}. ${RETRY}${END}`],
    ["a 403", "removal", says(403, "Not allowed"), `${STILL_ON} Not allowed. ${ASK_FOR_ACCESS_TEXT}${END}`],
    ["a 500", "removal", says(500, "Internal error"), `${NOT_CONFIRMED} Internal error. ${RETRY}${END}`],
    ["no answer", "removal", noAnswer, `${NOT_CONFIRMED} The server did not answer. ${RETRY}${END}`],
  ];
  for (const [name, step, answer, text] of ROWS) {
    pinCommit({
      name,
      ...EVERY_STEP,
      instead: { [step]: answer },
      sends: [
        ...DEVICES_ADDED,
        SAVE,
        "SAVED v2, naming a b e n",
        READ,
        ...(step === "removal" ? [REMOVE] : []),
        text,
      ],
      again: [SAVE, "SAVED v3, naming a b e n", ...REMOVED],
      owes: [],
    });
  }
});

describe("who reads the reservation", () => {
  const signInAs = (role: string) =>
    useAuthStore.setState({ user: { id: "someone", role, username: "s", email: "s@example.com" } as never });

  it("an admin reads another user's by the admin lookup, at every read of a Commit", async () => {
    signInAs("admin");
    const lab = startLab({ ...EVERY_STEP.start, someoneElses: true });
    await openEditor(lab);
    EVERY_STEP.edit!();
    // The page's own read after the add takes two requests: it ends before the save does.
    lab.hold.save = waitFor(() => expect(lab.backgroundReads).toBe(1));
    expect(await commit(lab)).toEqual([
      ...TAKES_DOWN,
      ...WHOLE.map((entry) => (entry === READ ? "LOOK UP reservation" : entry)),
    ]);
  });

  it("its owner by id", async () => {
    signInAs("user");
    const lab = startLab(EVERY_STEP.start);
    await openEditor(lab);
    EVERY_STEP.edit!();
    expect(await commit(lab)).toEqual([...TAKES_DOWN, ...WHOLE]);
  });
});

it("a click on the conflict dialog's button closes it, and the next Commit opens it again", async () => {
  const lab = startLab();
  await openEditor(lab);
  const conflict = { message: "Ports are claimed", conflicts: [{ reservation_id: "r", device_id: "a", port: "eth1" }] };
  for (let turn = 0; turn < 2; turn += 1) {
    lab.instead.save = says(409, conflict);
    await commit(lab);
    expect(conflictDialog()).toBe(true);
    const dialog = screen.getByText("Ports are claimed").closest("dialog") as HTMLElement;
    fireEvent.click(within(dialog).getByRole("button", { name: "Back to editing" }));
    await waitFor(() => expect(conflictDialog()).toBe(false));
  }
});

// Whether Commit is offered, in every state the page can be in, and what a press does
// there. Where the bar offers none, the press is made all the same: the page judges it too.
describe("Commit, by the state of the page", () => {
  const FORK_LOADING = "ERROR The reservation fork is still loading; try again in a moment";
  const RED_LINE = "ERROR Fix unreachable edges before committing";
  const OFFLINE =
    "ERROR Nothing was committed, because the browser is offline. Your canvas is unchanged. Commit again once you are back online. [stays, offline-commit]";
  // The page's read of the reservation: what the button says for it, and what a press says.
  const RESERVATION = {
    loading: ["Loading reservation...", "ERROR The reservation is still loading; try again in a moment"],
    loaded: [COMMIT, null],
    "not the caller's": [COMMIT, "ERROR Only the reservation's owner or an admin can commit from this editor"],
    failed: [COMMIT, RESERVATION_UNREAD],
  } as const;
  type ReservationRead = keyof typeof RESERVATION;
  const never: Answer = () => new Promise<Response>(() => {});
  const ANSWERS: Record<ReservationRead, Answer | null> = {
    loading: never,
    loaded: null,
    "not the caller's": says(404, "Reservation not found"),
    failed: says(503, "Service unreachable"),
  };
  const READS = Object.keys(RESERVATION) as ReservationRead[];
  const LINES = { "every line good": {}, "a red line": { portsCabled: false } };
  const LINE_STATES = Object.keys(LINES) as (keyof typeof LINES)[];

  /** Opens the page in that state, with a draft of the one line. */
  async function openIn(read: ReservationRead, lines: keyof typeof LINES, forkRead: Answer | null = null) {
    const lab = startLab({ saved: canvasOf(["a", "b"], [line("a", "b", LINES[lines])]) });
    lab.reservationRead = ANSWERS[read];
    lab.forkRead = forkRead;
    await openEditor();
    if (forkRead) await screen.findByText("EDITING LIVE RESERVATION");
    else await waitForCanvasReady();
    await waitFor(() => {
      const failed = screen.queryAllByRole("alert").length > 0;
      expect(failed).toBe(read === "failed" || read === "not the caller's");
    });
    if (!forkRead) await waitFor(() => expect(screen.getByRole("button", { name: RESERVATION[read][0] })).toBeVisible());
    return lab;
  }
  /** A press that goes past the button. */
  async function pressAnyway(lab: Lab): Promise<string[]> {
    press(lab, () => act(() => bar.press()));
    await settle();
    lab.committing = false;
    return [...log];
  }
  const theButton = () => {
    const { textContent, disabled } = screen.getByRole("button", { name: "Cancel" }).nextElementSibling as HTMLButtonElement;
    return { textContent, disabled };
  };
  const theBar = () => screen.queryByText("EDITING LIVE RESERVATION");
  /** The press says this online and offline, and sends nothing: the state lets no Commit start. */
  async function saysAlways(lab: Lab, told: string[]) {
    expect(await pressAnyway(lab)).toEqual(told);
    onlineManager.setOnline(false);
    expect(await pressAnyway(lab)).toEqual(told);
    onlineManager.setOnline(true);
  }

  it.each(READS)("while the fork loads, with the reservation %s: not offered", async (read) => {
    const lab = await openIn(read, "every line good", never);
    expect(theButton()).toEqual({ textContent: "Loading fork...", disabled: true });
    await saysAlways(lab, [FORK_LOADING]);
  });

  describe.each(READS)("with the reservation %s", (read) => {
    const [label, refusal] = RESERVATION[read];

    it.each(LINE_STATES)("and %s", async (lines) => {
      const lab = await openIn(read, lines);
      const refused = lines === "a red line" ? RED_LINE : refusal;
      expect(theButton()).toEqual({ textContent: label, disabled: refused !== null });
      if (refused !== null) {
        await saysAlways(lab, [refused]);
        return;
      }
      onlineManager.setOnline(false);
      expect(await commit(lab)).toEqual([OFFLINE]);
      expect(theButton()).toEqual({ textContent: label, disabled: false });
      onlineManager.setOnline(true);
      // The page reads again by itself what it shows.
      await settle();
      expect(await commit(lab)).toEqual([...TAKES_DOWN, "SAVE a b a-b", "SAVED v2, naming a b"]);
    });

    describe.each(LINE_STATES)("and %s", (lines) => {
      it.each(["preview", "diff"] as const)("a %s of a version is on screen: no bar, and a press says and does nothing", async (view) => {
        const lab = await openIn(read, lines);
        fireEvent.click(screen.getByRole("button", { name: "History" }));
        if (view === "preview") fireEvent.click(await screen.findByRole("button", { name: "Preview" }));
        else {
          fireEvent.click(await screen.findByRole("button", { name: "Diff" }));
          fireEvent.click(screen.getByRole("button", { name: "Compare" }));
        }
        await waitFor(() => expect(theBar()).not.toBeInTheDocument());
        await settle();
        await saysAlways(lab, []);
        fireEvent.click(screen.getAllByRole("button", { name: new RegExp(`^Exit ${view}`) })[0]);
        await waitFor(() => expect(theBar()).toBeInTheDocument());
        expect(theButton()).toEqual({
          textContent: label,
          disabled: lines === "a red line" || refusal !== null,
        });
      });

      it("a proposal is under review: no bar", async () => {
        await openIn(read, lines);
        act(() =>
          aiDialog.onProposal({
            purpose: "Lab from AI",
            devices: [{ role: "r", device: node("p").data.device }],
            elements: [],
            edges: [],
            notes: "",
            file_summaries: [],
          } as unknown as AIGenerateResponse),
        );
        expect(screen.getByText(/Lab from AI/)).toBeInTheDocument();
        expect(theBar()).not.toBeInTheDocument();
      });
    });
  });

  // A restore is offered for a loaded ACTIVE reservation alone.
  describe.each(LINE_STATES)("with %s", (lines) => {
    const refusedRestore = says(409, "Fork is not ACTIVE");
    it.each([
      ["is under way", "held", "Restoring version...", true],
      ["got no usable answer", says(504, "Timed out"), COMMIT, true],
      ["was refused", refusedRestore, COMMIT, false],
    ] as const)("a restore that %s", async (_state, answer, label, holds) => {
      const lab = await openIn("loaded", lines);
      let end!: () => void;
      const held = new Promise<void>((resolve) => (end = resolve));
      lab.restore = answer === "held" ? () => held.then(refusedRestore) : answer;
      fireEvent.click(screen.getByRole("button", { name: "History" }));
      fireEvent.click(await screen.findByRole("button", { name: "Restore" }));
      const dialog = screen.getByText("Restore v1?").closest("dialog") as HTMLElement;
      fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
      await settle();
      await waitFor(() =>
        expect(theButton()).toEqual({ textContent: label, disabled: holds || lines === "a red line" }),
      );
      if (holds) await saysAlways(lab, []);
      if (answer === "held") {
        // Answered, or the next editor of this fork would wait for it.
        end();
        await waitFor(() => expect(theButton().textContent).toBe(COMMIT));
      }
      if (holds) return;
      if (lines === "a red line") await saysAlways(lab, [RED_LINE]);
      else expect(await commit(lab)).toEqual([...TAKES_DOWN, "SAVE a b a-b", "SAVED v2, naming a b"]);
    });
  });

  it("a canvas with no device is refused before anything goes out, however it came to be empty", async () => {
    const lab = startLab();
    await openEditor(lab);
    takeOff("a", "b");
    const refused = [
      ...TAKES_DOWN,
      "ERROR A reservation needs at least one device. Keep one on the canvas, or end the reservation instead",
    ];
    expect(await commit(lab)).toEqual(refused);
    expect(await commit(lab)).toEqual(refused);
    expect(await leave(lab)).toEqual(["nothing, of v1"]);
  });

  it("two clicks in a row send one Commit", async () => {
    const lab = startLab();
    await openEditor(lab);
    const button = commitButton();
    press(lab, () => {
      fireEvent.click(button);
      fireEvent.click(button);
    });
    await waitFor(() => expect(commitButton()).toBeEnabled());
    await settle();
    expect(log).toEqual([...TAKES_DOWN, "SAVE a b a-b", "SAVED v2, naming a b"]);
  });

  it("a topology opened with no reservation offers no Commit", async () => {
    startLab();
    await openEditor(undefined, `/topology/${TOPO_ID}`);
    await waitForCanvasReady();
    expect(drawnIn(store() as unknown as Canvas)).toEqual(["parent"]);
    expect(theBar()).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COMMIT })).not.toBeInTheDocument();
  });

  it("an ended reservation's fork offers no Commit", async () => {
    startLab();
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, () =>
        HttpResponse.json({
          id: "fork-1",
          reservation_id: RES_ID,
          parent_topology_id: TOPO_ID,
          status: "ARCHIVED",
          canvas_data: canvasOf(["a"]),
          connections: [],
          versions: [],
        }),
      ),
    );
    await openEditor();
    await waitForCanvasReady();
    expect(theBar()).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: COMMIT })).not.toBeInTheDocument();
  });
});
