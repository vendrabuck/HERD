// What a live-edit Commit does to the reservation's device set (TOPO-UIFORK-17): only
// what the person did on the canvas. The real page, with a small reservations service
// answering at the network: it holds the booked set with when each device joined, the
// draft, and the saved versions, so a second Commit is judged on what the first left.
import { delay, http, HttpResponse } from "msw";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), {
    error: toastError,
    success: vi.fn(),
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock("@xyflow/react", async () => ({
  ...(await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react")),
  ReactFlow: () => <div data-testid="react-flow" />,
  Background: () => null,
  Controls: () => null,
  MiniMap: () => null,
}));
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({ EquipmentBrowser: () => null }));
vi.mock("@/api/inventory", async () => ({
  ...(await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory")),
  hydrateCanvasNodes: (canvas: unknown) => Promise.resolve(canvas),
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import {
  NO_DEVICE_COMMIT_TEXT,
  RESERVATION_UNREAD_COMMIT_TEXT,
} from "@/lib/deviceSetAfterSave";

const TOPO_ID = "topo-1";
const RES_ID = "res-1";
const BOOKED_AT = "2026-06-01T00:00:00.000Z";
const SAVED_AT = "2026-06-01T01:00:00.000Z";
const JOINED_LATER = "2026-06-01T02:00:00.000Z";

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
const canvasOf = (...ids: string[]) => ({ nodes: ids.map(node), edges: [], selectedEdgeLayer: "L2" });
type Canvas = ReturnType<typeof canvasOf> & { draftOfVersion?: number };
/** The draft as an earlier visit left it after an edit of v1. */
const editedV1 = (...ids: string[]): Canvas => ({ ...canvasOf(...ids), draftOfVersion: 1 });
const drawnIn = (canvas: Canvas) => canvas.nodes.map((n) => n.data.device.id);

interface LabStart {
  /** Each booked device and when it joined; null: the answer does not say. */
  booked: Record<string, string | null>;
  draft?: Canvas | null;
  /** The last saved version's canvas. */
  saved: Canvas;
}

function startLab({ booked, draft, saved }: LabStart) {
  const lab = {
    booked: { ...booked },
    draft: draft === undefined ? saved : draft,
    restoredFrom: null as string | null,
    versions: [{ id: "fv-1", canvas: saved, created_at: SAVED_AT }],
    /** What was sent, in order. A PATCH is the device set it named. */
    sent: [] as (string | string[])[],
    versionReads: 0,
    refuseReservation: [] as (() => Response)[],
    restores: 0,
    // An answer put in place of the service's own, once each.
    refusePatch: [] as (() => Response)[],
    refuseSave: [] as (() => Response)[],
    refuseVersion: [] as (() => Response | Promise<Response>)[],
    beforePatch: [] as (() => void)[],
  };
  const reservation = () => ({
    id: RES_ID,
    user_id: "u",
    owner_name: "u",
    device_ids: Object.keys(lab.booked),
    device_added_at: Object.fromEntries(Object.entries(lab.booked).filter(([, at]) => at !== null)),
    topology_id: TOPO_ID,
    topology_type: "PHYSICAL",
    purpose: "p",
    start_time: BOOKED_AT,
    end_time: "2026-06-02T00:00:00Z",
    status: "ACTIVE",
    created_at: BOOKED_AT,
  });
  const summary = (v: (typeof lab.versions)[number], index: number) => ({
    id: v.id,
    fork_id: "fork-1",
    version_number: index + 1,
    restored_from_id: null,
    created_at: v.created_at,
  });
  const base = `/api/reservations/${RES_ID}`;
  server.use(
    http.get(`${base}/fork`, () =>
      HttpResponse.json({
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
        draft_restored_from_id: lab.restoredFrom,
      }),
    ),
    http.get(`${base}/fork/versions/:versionId`, ({ params }) => {
      lab.versionReads += 1;
      const refusal = lab.refuseVersion.shift();
      if (refusal) return refusal();
      const index = lab.versions.findIndex((v) => v.id === params.versionId);
      return HttpResponse.json({
        ...summary(lab.versions[index], index),
        canvas_data: lab.versions[index].canvas,
      });
    }),
    http.post(`${base}/fork/versions/:versionId/restore`, ({ params }) => {
      lab.restores += 1;
      lab.draft = lab.versions.find((v) => v.id === params.versionId)!.canvas;
      lab.restoredFrom = params.versionId as string;
      return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: params.versionId });
    }),
    http.put(`${base}/fork/canvas`, async ({ request }) => {
      lab.draft = ((await request.json()) as { canvas_data: Canvas }).canvas_data;
      return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [] });
    }),
    http.post(`${base}/fork/save`, async ({ request }) => {
      const canvas = ((await request.json()) as { canvas_data: Canvas }).canvas_data;
      lab.sent.push("save");
      const refusal = lab.refuseSave.shift();
      if (refusal) return refusal();
      const outsider = drawnIn(canvas).filter((d) => !(d in lab.booked));
      if (outsider.length > 0) {
        return HttpResponse.json(
          { detail: { error: "fork_device_not_member", device_ids: outsider } },
          { status: 409 },
        );
      }
      lab.draft = canvas;
      lab.restoredFrom = null;
      const number = lab.versions.length + 1;
      lab.versions.push({ id: `fv-${number}`, canvas, created_at: `2026-06-01T03:00:0${number}.000Z` });
      return HttpResponse.json({ fork_id: "fork-1", version_number: number, released: [], built: [], unchanged_count: 0 });
    }),
    http.patch(base, async ({ request }) => {
      const ids = ((await request.json()) as { device_ids: string[] }).device_ids;
      lab.sent.push(ids);
      const refusal = lab.refusePatch.shift();
      if (refusal) return refusal();
      lab.booked = Object.fromEntries(ids.map((id) => [id, lab.booked[id] ?? JOINED_LATER]));
      return HttpResponse.json(reservation());
    }),
    http.get(base, () => lab.refuseReservation.shift()?.() ?? HttpResponse.json(reservation())),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
      HttpResponse.json({
        id: TOPO_ID,
        name: "Parent",
        created_by: "u",
        owner_name: "u",
        created_at: BOOKED_AT,
        updated_at: BOOKED_AT,
        canvas_data: canvasOf("d-parent"),
      }),
    ),
    http.post("/api/inventory/devices/batch", async ({ request }) => {
      const ids = ((await request.json()) as { device_ids: string[] }).device_ids;
      return HttpResponse.json({ items: ids.map((id) => ({ id, name: `name-of-${id}` })) });
    }),
  );
  return lab;
}
type Lab = ReturnType<typeof startLab>;

async function openEditor() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}?reservationId=${RES_ID}`]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  await waitForCanvasReady();
  await waitFor(() => expect(commitButton()).toBeEnabled());
}

const commitButton = () => screen.getByRole("button", { name: "Commit to reservation" });

/** Presses Commit and waits for its last answer: the bar offers Commit again. */
async function commit(lab: Lab): Promise<(string | string[])[]> {
  const before = lab.sent.length;
  fireEvent.click(commitButton());
  await waitFor(() => expect(commitButton()).toBeEnabled());
  return lab.sent.slice(before);
}

const draw = (id: string) =>
  act(() => useTopologyStore.setState((s) => ({ nodes: [...s.nodes, node(id)] as typeof s.nodes })));
const takeOff = (id: string) =>
  act(() => useTopologyStore.setState((s) => ({ nodes: s.nodes.filter((n) => n.id !== `n-${id}`) })));

/** Restores a version from the history panel and waits until its canvas is on screen. */
async function restore(lab: Lab, name: string) {
  const before = lab.restores;
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  const row = (await screen.findByText(name, { selector: "span" })).closest("div.px-4") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name: "Restore" }));
  const dialog = (await screen.findByText(`Restore ${name}?`)).closest("dialog") as HTMLElement;
  fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
  await waitFor(() => expect(lab.restores).toBe(before + 1));
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  await waitFor(() => expect(commitButton()).toBeEnabled());
}

const errorTexts = () => toastError.mock.calls.map(([message]) => toastText(message));
const refusal = (status: number, detail: unknown) => () => HttpResponse.json({ detail }, { status });

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});
beforeEach(() => useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" }));
afterEach(() => {
  vi.clearAllMocks();
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

const OTHER_EDIT = "Reservation was changed by another edit during the update; nothing was changed";

// Each kind of booked device the fork's canvas may not hold, as the page finds it: `x`,
// beside `a` and `b`, which the canvas draws.
const drawnTwo = { a: BOOKED_AT, b: BOOKED_AT };
const UNDRAWN: [string, LabStart][] = [
  [
    "a dynamic instance, or a device the topology stopped drawing before activation",
    { booked: { ...drawnTwo, x: BOOKED_AT }, saved: canvasOf("a", "b") },
  ],
  [
    "a device added with Edit Resources, by its owner or an admin",
    { booked: { ...drawnTwo, x: JOINED_LATER }, saved: canvasOf("a", "b") },
  ],
  [
    "a device removed and added again in Edit Resources, still in the last version",
    { booked: { ...drawnTwo, x: JOINED_LATER }, draft: editedV1("a", "b"), saved: canvasOf("a", "b", "x") },
  ],
  [
    "a device the draft lost, when the answer does not say when it joined",
    { booked: { ...drawnTwo, x: null }, draft: editedV1("a", "b"), saved: canvasOf("a", "b", "x") },
  ],
];

describe.each(UNDRAWN)("%s, which the canvas does not hold (issue #2320)", (_kind, start) => {
  it("stays through a Commit with nothing changed, and through the next one", async () => {
    const lab = startLab(start);
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
    expect(await commit(lab)).toEqual(["save"]);
    expect(Object.keys(lab.booked)).toEqual(["a", "b", "x"]);
    expect(errorTexts()).toEqual([]);
  });

  it("stays through a Commit that adds one device and takes one off", async () => {
    const lab = startLab(start);
    await openEditor();
    draw("n");
    takeOff("b");
    expect(await commit(lab)).toEqual([["a", "b", "x", "n"], "save", ["a", "x", "n"]]);
    expect(Object.keys(lab.booked)).toEqual(["a", "x", "n"]);
  });

  it("stays through a Commit pressed again after a refused save", async () => {
    const lab = startLab(start);
    lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    await openEditor();
    takeOff("b");
    expect(await commit(lab)).toEqual(["save"]);
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("stays through a Commit pressed again after a refused device change, whose message names only the device taken off", async () => {
    const lab = startLab(start);
    lab.refusePatch.push(refusal(409, OTHER_EDIT));
    await openEditor();
    takeOff("b");
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
    expect(errorTexts()).toEqual([
      "Canvas saved, but 1 device is still on the reservation: \u2068name-of-b\u2069. " +
        `${OTHER_EDIT}. Commit again to retry.`,
    ]);
    // The canvas saved above no longer draws b, which is still booked: it is still owed.
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("stays through a Commit of a restored version", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a", "b") });
    lab.versions.push({ id: "fv-2", canvas: start.saved, created_at: SAVED_AT });
    await openEditor();
    takeOff("b");
    await restore(lab, "v1");
    expect(await commit(lab)).toEqual(["save"]);
    expect(Object.keys(lab.booked)).toEqual(["a", "b", "x"]);
  });

  it("stays when the person takes every device off the canvas", async () => {
    const lab = startLab(start);
    await openEditor();
    takeOff("a");
    takeOff("b");
    expect(await commit(lab)).toEqual(["save", ["x"]]);
  });
});

describe("a device the person took off the canvas leaves the reservation (issue #2320)", () => {
  const start: LabStart = { booked: { ...drawnTwo, x: BOOKED_AT }, saved: canvasOf("a", "b") };

  it("when it was taken off in an earlier visit and left in the draft", async () => {
    const lab = startLab({ ...start, draft: editedV1("a") });
    await openEditor();
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
    // What the last version draws is read once; the Commit after it needs no read.
    expect(lab.versionReads).toBe(1);
    await commit(lab);
    expect(lab.versionReads).toBe(1);
  });

  it("nothing is sent when the draft's version cannot be read, and the next Commit carries it out", async () => {
    const lab = startLab({ ...start, draft: editedV1("a") });
    lab.refuseVersion.push(refusal(503, "Cabling service unreachable"));
    await openEditor();
    expect(await commit(lab)).toEqual([]);
    expect(errorTexts()).toEqual([
      "Could not read the saved version your draft was edited from, so nothing was committed. Commit again to retry.",
    ]);
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("when the draft was stored before a newer version, from one that draws it", async () => {
    const lab = startLab({ ...start, draft: editedV1("a") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: JOINED_LATER });
    await openEditor();
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("when it was taken off in one earlier visit and the draft was edited again in the next", async () => {
    const lab = startLab({ ...start, draft: editedV1("a") });
    await openEditor();
    draw("x");
    cleanup();
    await waitFor(() => expect(drawnIn(lab.draft!)).toEqual(["a", "x"]));
    expect(lab.draft!.draftOfVersion).toBe(1);
    await openEditor();
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("when it joined in the instant the version was saved", async () => {
    const lab = startLab({ ...start, booked: { ...start.booked, b: SAVED_AT }, draft: editedV1("a") });
    await openEditor();
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("nothing is sent when the reservation cannot be read again for it, and the next Commit carries it out", async () => {
    const lab = startLab({ ...start, draft: editedV1("a") });
    await openEditor();
    lab.refuseReservation.push(refusal(503, "Reservations service unavailable"));
    expect(await commit(lab)).toEqual([]);
    expect(errorTexts()).toEqual([RESERVATION_UNREAD_COMMIT_TEXT]);
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("when a version was restored that does not draw it", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    await restore(lab, "v1");
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("when a version was restored that does not draw it, and an edit was stored before the page was left", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    await waitFor(() => expect(lab.versionReads).toBe(1));
    await restore(lab, "v1");
    draw("x");
    cleanup();
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(2));
    await openEditor();
    expect(await commit(lab)).toEqual(["save", ["a", "x"]]);
  });

  it("when only a restored version drew it", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a", "b", "x") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    await restore(lab, "v1");
    takeOff("x");
    expect(await commit(lab)).toEqual(["save", ["a", "b"]]);
  });

  it("when only the stored draft drew it", async () => {
    const lab = startLab({ ...start, draft: canvasOf("a", "b", "x") });
    await openEditor();
    takeOff("x");
    expect(await commit(lab)).toEqual(["save", ["a", "b"]]);
  });

  it("when an earlier Commit put it on the canvas", async () => {
    const lab = startLab(start);
    await openEditor();
    draw("x");
    expect(await commit(lab)).toEqual(["save"]);
    takeOff("x");
    expect(await commit(lab)).toEqual(["save", ["a", "b"]]);
  });

  it.each([
    ["accepted", undefined, true],
    ["left without an answer", () => HttpResponse.error(), false],
  ] as const)("when a Commit added it with a request that was %s, and no save was stored", async (_how, answer, saveRefusal) => {
    const lab = startLab(start);
    // The request without an answer was carried out all the same.
    if (answer) {
      lab.refusePatch.push(() => {
        lab.booked.n = JOINED_LATER;
        return answer();
      });
    }
    if (saveRefusal) lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    await openEditor();
    draw("n");
    await commit(lab);
    await act(() => delay(20));
    takeOff("n");
    expect(await commit(lab)).toEqual(["save", ["a", "b", "x"]]);
  });

  it("when a canvas stored through the API spells its id in capitals", async () => {
    const id = "5d1c7d62-0000-4000-8000-00000000000f";
    const lab = startLab({
      booked: { a: BOOKED_AT, [id]: BOOKED_AT },
      saved: canvasOf("a", id.toUpperCase()),
    });
    await openEditor();
    takeOff(id.toUpperCase());
    expect(await commit(lab)).toEqual(["save", ["a"]]);
  });
});

describe("a device the person did not take off stays (issue #2320)", () => {
  const start: LabStart = { booked: { ...drawnTwo, x: BOOKED_AT }, saved: canvasOf("a", "b") };

  // An editor opened before a Commit elsewhere stores its older canvas over the draft.
  it("committed elsewhere, missing from the draft this page stored since, once opened again", async () => {
    const lab = startLab(start);
    await openEditor();
    lab.booked.n = SAVED_AT;
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b", "n"), created_at: JOINED_LATER });
    lab.draft = lab.versions[1].canvas;
    takeOff("b");
    // Leaving the page stores the draft, which names the version it was edited from.
    cleanup();
    await waitFor(() => expect(drawnIn(lab.draft!)).toEqual(["a"]));
    expect(lab.draft!.draftOfVersion).toBe(1);
    await openEditor();
    expect(await commit(lab)).toEqual(["save", ["a", "x", "n"]]);
    expect(lab.draft!.draftOfVersion).toBeUndefined();
    // The next draft is one of the version that Commit saved.
    draw("x");
    cleanup();
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(3));
  });

  it.each([0, 9])("when the draft names version %d, which is not listed", async (draftOfVersion) => {
    const lab = startLab({ ...start, draft: { ...canvasOf("a"), draftOfVersion } });
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("missing from a draft that names no version, as a page of an older release stores it", async () => {
    const lab = startLab({ ...start, booked: { ...start.booked, n: SAVED_AT }, draft: canvasOf("a", "b") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b", "n"), created_at: JOINED_LATER });
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("missing from a draft that names no version, after an edit and another visit", async () => {
    const lab = startLab({ ...start, booked: { ...start.booked, n: SAVED_AT }, draft: canvasOf("a", "b") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b", "n"), created_at: JOINED_LATER });
    await openEditor();
    await waitFor(() => expect(lab.versionReads).toBe(1));
    takeOff("b");
    cleanup();
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(0));
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("committed elsewhere, when an older version was then restored here and the page opened again, also after an edit", async () => {
    const lab = startLab(start);
    await openEditor();
    lab.booked.n = SAVED_AT;
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b", "n"), created_at: JOINED_LATER });
    lab.draft = lab.versions[1].canvas;
    await restore(lab, "v1");
    cleanup();
    await openEditor();
    await waitFor(() => expect(lab.versionReads).toBeGreaterThan(1));
    await act(() => delay(20));
    draw("x");
    cleanup();
    // The restored draft is a copy of v1, not of the last version.
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(1));
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
    expect(Object.keys(lab.booked)).toEqual(["a", "b", "x", "n"]);
  });

  it("when the version a draft without a name is a copy of cannot be read: the drafts stored then name none", async () => {
    const lab = startLab(start);
    lab.refuseVersion.push(refusal(503, "Cabling service unreachable"));
    await openEditor();
    await waitFor(() => expect(lab.versionReads).toBe(1));
    takeOff("b");
    cleanup();
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(0));
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("a Commit that lands while the opened draft's version is read is the one the next draft names", async () => {
    const lab = startLab(start);
    let answer = () => {};
    const held = new Promise<void>((resolve) => (answer = resolve));
    lab.refuseVersion.push(async () => {
      await held;
      return HttpResponse.json({ id: "fv-1", version_number: 1, created_at: SAVED_AT, canvas_data: start.saved });
    });
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
    answer();
    await act(() => delay(20));
    draw("x");
    cleanup();
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(2));
  });

  it("never drawn: a Commit reads the reservation again for none, so one that cannot be read does not stop it", async () => {
    const lab = startLab({ ...start, draft: editedV1("a", "b") });
    await openEditor();
    lab.refuseReservation.push(refusal(503, "Reservations service unavailable"));
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("drawn only by a version that was restored and then replaced by another", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a", "b", "x") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    await restore(lab, "v1");
    await restore(lab, "v2");
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("drawn only by a restored version and taken off, once the page was left before the Commit", async () => {
    const lab = startLab({ ...start, draft: editedV1("a", "b") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b", "x"), created_at: SAVED_AT });
    await openEditor();
    await restore(lab, "v2");
    takeOff("x");
    cleanup();
    await waitFor(() => expect(lab.draft!.draftOfVersion).toBe(1));
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("added by a Commit whose save was refused, then taken off, once the page was left before the next", async () => {
    const lab = startLab(start);
    lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    await openEditor();
    draw("n");
    expect(await commit(lab)).toEqual([["a", "b", "x", "n"], "save"]);
    takeOff("n");
    cleanup();
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
    expect(Object.keys(lab.booked)).toEqual(["a", "b", "x", "n"]);
  });

  it("drawn by a restored version, taken off by a Commit, then added again elsewhere", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a", "b", "x") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    await restore(lab, "v1");
    takeOff("x");
    expect(await commit(lab)).toEqual(["save", ["a", "b"]]);
    lab.booked.x = JOINED_LATER;
    // The first of these tells the page that x is booked again; its save is refused.
    draw("n");
    lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    expect(await commit(lab)).toEqual([["a", "b", "x", "n"], "save"]);
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("stored as proposed in a restored version, which leaves it out, then added elsewhere", async () => {
    const proposed = canvasOf("a", "b", "p");
    Object.assign(proposed.nodes[2].data, { isProposal: true });
    const lab = startLab({ ...start, saved: proposed });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    await restore(lab, "v1");
    lab.booked.p = JOINED_LATER;
    // The first of these tells the page that p is booked; its save is refused.
    draw("n");
    lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    expect(await commit(lab)).toEqual([["a", "b", "x", "p", "n"], "save"]);
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("taken off in an earlier visit, then removed and added again elsewhere while the page is open", async () => {
    const lab = startLab({ ...start, draft: editedV1("a") });
    await openEditor();
    lab.booked.b = JOINED_LATER;
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("put on the canvas and taken off again with no Commit between", async () => {
    const lab = startLab(start);
    await openEditor();
    draw("x");
    takeOff("x");
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("drawn by an older version and not by the last one", async () => {
    const lab = startLab({ ...start, saved: canvasOf("a", "b", "x") });
    lab.versions.push({ id: "fv-2", canvas: canvasOf("a", "b"), created_at: SAVED_AT });
    lab.draft = canvasOf("a", "b");
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("added elsewhere while the editor is open, through a Commit", async () => {
    const lab = startLab(start);
    await openEditor();
    lab.booked.y = JOINED_LATER;
    draw("n");
    takeOff("b");
    expect(await commit(lab)).toEqual([["a", "b", "x", "y", "n"], "save", ["a", "x", "y", "n"]]);
  });

  it("added elsewhere while the save is out", async () => {
    const lab = startLab(start);
    await openEditor();
    lab.refuseSave.push(() => {
      lab.booked.y = JOINED_LATER;
      return HttpResponse.json({ fork_id: "fork-1", version_number: 2, released: [], built: [], unchanged_count: 0 });
    });
    takeOff("b");
    expect(await commit(lab)).toEqual(["save", ["a", "x", "y"]]);
  });

  it("taken off by a Commit, then added again elsewhere", async () => {
    const lab = startLab(start);
    await openEditor();
    takeOff("b");
    await commit(lab);
    lab.booked.b = JOINED_LATER;
    draw("n");
    // This one tells the page that b is booked again, and its save is refused. Nobody
    // took this b off, so the next one leaves it.
    lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    expect(await commit(lab)).toEqual([["a", "x", "b", "n"], "save"]);
    expect(await commit(lab)).toEqual(["save"]);
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("refused by a Commit, taken off the canvas, then added elsewhere", async () => {
    const lab = startLab(start);
    lab.refusePatch.push(refusal(400, "The following devices are not available: name-of-n"));
    await openEditor();
    draw("n");
    await commit(lab);
    takeOff("n");
    lab.booked.n = JOINED_LATER;
    draw("m");
    // The first of these tells the page that n is booked; its save is refused.
    lab.refuseSave.push(refusal(409, "Reservation is not ACTIVE"));
    expect(await commit(lab)).toEqual([["a", "b", "x", "n", "m"], "save"]);
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("when the stored draft holds no canvas, which nobody emptied", async () => {
    const lab = startLab({ ...start, draft: null });
    await openEditor();
    draw("a");
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("when the stored draft held no canvas, and the page then stored one", async () => {
    const lab = startLab({ ...start, draft: null });
    await openEditor();
    draw("a");
    cleanup();
    await waitFor(() => expect(lab.draft?.draftOfVersion).toBe(0));
    await openEditor();
    expect(await commit(lab)).toEqual(["save"]);
  });

  it("taken off here and already gone elsewhere: nothing is sent for it", async () => {
    const lab = startLab(start);
    await openEditor();
    delete lab.booked.b;
    takeOff("b");
    expect(await commit(lab)).toEqual(["save"]);
    expect(errorTexts()).toEqual([]);
  });
});

it("a Commit that would leave no device is refused before anything is sent", async () => {
  const lab = startLab({ booked: drawnTwo, draft: editedV1("a"), saved: canvasOf("a", "b") });
  await openEditor();
  takeOff("a");
  expect(await commit(lab)).toEqual([]);
  expect(errorTexts()).toEqual([NO_DEVICE_COMMIT_TEXT]);
});
