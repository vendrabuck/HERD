// A Commit names the version its canvas was made from, and one that is refused for a newer
// version offers Reload and Overwrite (TOPO-UIFORK-20, issue #2387). The real page, with a
// small reservations service at the network that judges a save as cabling does: refused when
// a version the page has not seen changed the lines. `another editor` writes to it directly.
import { delay, http, HttpResponse } from "msw";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

const { toastError, toastSuccess, toastCustom } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
  toastCustom: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), {
    error: toastError,
    success: toastSuccess,
    custom: toastCustom,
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

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";
import { forkEditorPath } from "@/lib/reservationStatus";
import { INSTANCES_TEXT, startFork, type Fork, type ForkStart } from "./forkVersionServer";
import { OFFLINE_COMMIT_TEXT } from "@/lib/deviceSetAfterSave";

let unmount: () => void = () => {};
async function openEditor(fork: Fork) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  ({ unmount } = render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[forkEditorPath({ id: fork.rid, topology_id: null })]}>
        <Routes>
          <Route path="/topology/reservation" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  ));
  await waitForCanvasReady();
  await waitFor(() => expect(commitButton()).toBeEnabled());
}
const start = (given: Partial<ForkStart> = {}) => {
  const fork = startFork({ lines: ["ab"], booked: ["a", "b", "c", "d"], ...given });
  server.use(...fork.handlers);
  return fork;
};

const commitButton = () => screen.getByRole("button", { name: "Commit to reservation" });
/** Presses Commit and waits for the last answer of it. */
async function commit(fork: Fork) {
  const before = fork.saves.length;
  fireEvent.click(commitButton());
  await waitFor(() => expect(fork.saves.length).toBeGreaterThan(before));
  await waitFor(() => expect(commitButton()).toBeEnabled());
  return fork.saves.at(-1)!;
}
const dialog = () =>
  screen.queryByText("A newer version was committed")?.closest("dialog[open]") as HTMLElement | null;
const inDialog = () => within(dialog()!);
const press = (name: string) => fireEvent.click(inDialog().getByRole("button", { name }));
const listed = () =>
  inDialog()
    .queryAllByRole("listitem")
    .map((item) => item.textContent);
const closes = () => waitFor(() => expect(dialog()).toBeNull());

const draw = (fork: Fork, ...lines: string[]) =>
  act(() => {
    const { nodes, edges } = fork.canvas(...lines);
    useTopologyStore.setState({ nodes, edges } as never);
  });
const takeOff = (...names: string[]) =>
  act(() =>
    useTopologyStore.setState((s) => ({
      nodes: s.nodes.filter((n) => !names.includes(n.id)),
      edges: s.edges.filter((e) => !names.includes(e.source) && !names.includes(e.target)),
    })),
  );
const onScreen = () =>
  useTopologyStore
    .getState()
    .edges.map((e) => `${e.source}${e.target}`)
    .sort();
const errorTexts = () => toastError.mock.calls.map(([message]) => toastText(message));

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = function () {
    this.open = true;
  };
  HTMLDialogElement.prototype.close = function () {
    this.open = false;
  };
});
const emptyStore = () => useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
beforeEach(emptyStore);
afterEach(() => {
  onlineManager.setOnline(true);
  cleanup();
  vi.clearAllMocks();
  emptyStore();
});

/** An editor opened at version 1, whose person drew ac, and a line cd committed meanwhile. */
async function refused(given: Partial<ForkStart> = {}) {
  const fork = start(given);
  await openEditor(fork);
  draw(fork, "ab", "ac");
  fork.anotherEditorCommits("ab", "cd");
  const save = await commit(fork);
  expect(save.status).toBe(409);
  return fork;
}

describe("a Commit made from an older version", () => {
  it("is refused, keeps the drawing, says so in a dialog and in no toast", async () => {
    const fork = await refused();
    expect(dialog()!.textContent).toContain(
      "v2 of this reservation's wiring was committed after the canvas on this screen was made, so this Commit stored nothing. Reload puts v2 on the canvas and drops the changes on this screen. Overwrite commits this canvas in place of v2.",
    );
    expect(inDialog().getAllByRole("button").map((b) => b.textContent)).toEqual([
      "×",
      "Keep editing",
      "Reload",
      "Overwrite",
    ]);
    expect(onScreen()).toEqual(["ab", "ac"]);
    expect(toastError).not.toHaveBeenCalled();
    expect(toastCustom).not.toHaveBeenCalled();
    expect(fork.wired()).toEqual(["ab", "cd"]);
  });

  it("lists each line, route, and device Overwrite would release, by name", async () => {
    const fork = start();
    await openEditor(fork);
    takeOff("b");
    draw(fork, "ac");
    takeOff("b");
    fork.anotherEditorCommits("ab", "cd");
    fork.releasedRoutes = [{ device_id: "d", destination: "10.0.0.0/24" }];
    await commit(fork);
    await waitFor(() =>
      expect(listed()).toEqual([
        "Line name-of-a to-b to name-of-b to-a",
        "Line name-of-c to-d to name-of-d to-c",
        "Route to 10.0.0.0/24 on name-of-d",
        "Device name-of-b, from the reservation",
      ]),
    );
    expect(inDialog().getByRole("list", { name: "Overwrite releases:" })).toHaveAttribute("tabindex", "0");
  });

  it("names a port nobody chose as any port, and a device only the newer version draws", async () => {
    const fork = start({ lines: [] });
    await openEditor(fork);
    takeOff("d");
    draw(fork);
    takeOff("d");
    fork.booked = ["a", "b", "c", "d"];
    fork.anotherEditorCommits("cd");
    fork.releasedLines = [{ device_a_id: "c", port_a: null, device_b_id: "e", port_b: "x1" }];
    await commit(fork);
    await waitFor(() => expect(listed()).toContain("Line name-of-c any port to name-of-e x1"));
  });

  it.each([
    ["a device", ["Device name-of-d, from the reservation"]],
    ["a route", ["Route to 10.0.0.0/24 on name-of-a"]],
  ])("lists %s when that is all Overwrite would release", async (kind, expected) => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ab", "ac");
    if (kind === "a device") takeOff("d");
    else fork.releasedRoutes = [{ device_id: "a", destination: "10.0.0.0/24" }];
    fork.anotherEditorCommits("ab", "ac");
    await commit(fork);
    await waitFor(() => expect(listed()).toEqual(expected));
    expect(dialog()!.textContent).not.toContain("Overwrite releases no line, route, or device.");
  });

  it("says so when Overwrite would release nothing", async () => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ab", "ac");
    fork.anotherEditorCommits("ab", "ac");
    await commit(fork);
    expect(dialog()!.textContent).toContain("Overwrite releases no line, route, or device.");
    expect(inDialog().queryByRole("list")).toBeNull();
  });
});

describe("Keep editing", () => {
  it.each(["Keep editing", "Close dialog"])("%s sends nothing, and the next Commit asks again", async (name) => {
    const fork = await refused();
    press(name);
    await closes();
    expect(fork.saves).toHaveLength(1);
    expect(onScreen()).toEqual(["ab", "ac"]);
    expect((await commit(fork)).made_from.version).toBe(1);
    expect(dialog()).not.toBeNull();
  });
});

it("the newer version is in the History panel once the Commit was refused", async () => {
  await refused();
  press("Keep editing");
  await closes();
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  expect(await screen.findByText("v2", { selector: "span" })).toBeInTheDocument();
});

describe("Overwrite", () => {
  it("sends the same canvas naming the version it was shown, and the next Commit names its own", async () => {
    const fork = await refused();
    const first = fork.saves[0];
    press("Overwrite");
    await closes();
    const [, second] = fork.saves;
    expect(second.canvas).toEqual(first.canvas);
    expect(second.made_from).toEqual({ ...first.made_from, version: 2 });
    expect(fork.wired()).toEqual(["ab", "ac"]);
    expect(toastCustom).toHaveBeenCalledTimes(1);
    draw(fork, "ab");
    expect((await commit(fork)).made_from.version).toBe(3);
    expect(dialog()).toBeNull();
  });

  it("is refused again for a still newer version, and then shows that one's list", async () => {
    const fork = await refused();
    await waitFor(() => expect(listed()).toEqual(["Line name-of-c to-d to name-of-d to-c"]));
    fork.anotherEditorCommits("ab", "bd");
    press("Overwrite");
    await waitFor(() => expect(listed()).toEqual(["Line name-of-b to-d to name-of-d to-b"]));
    expect(dialog()!.textContent).toContain("v3 of this reservation's wiring");
    expect(fork.wired()).toEqual(["ab", "bd"]);
    await waitFor(() => expect(inDialog().getByRole("button", { name: "Overwrite" })).toBeEnabled());
    press("Overwrite");
    await closes();
    expect(fork.saves.at(-1)!.made_from.version).toBe(3);
  });

  it("takes off the devices it listed, after the save, and no other", async () => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ac");
    takeOff("b");
    fork.anotherEditorCommits("ab", "cd");
    await commit(fork);
    expect(fork.patches).toEqual([]);
    // Added with Edit Resources while the dialog is open: on no list, so it stays.
    fork.booked.push("e");
    press("Overwrite");
    await closes();
    expect(fork.patches).toEqual([["a", "c", "d", "e"]]);
  });

  it.each([
    ["another refusal", 409, { detail: INSTANCES_TEXT }, INSTANCES_TEXT],
    ["an answer that says nothing", 502, null, "No usable answer came back, so this Commit may still be stored."],
  ])("that ends with %s closes the dialog, says why, and the next Commit asks again", async (_case, status, body, text) => {
    const fork = await refused();
    fork.answerNextSave = () => HttpResponse.json(body, { status });
    press("Overwrite");
    await closes();
    expect(errorTexts()).toEqual([expect.stringContaining(text)]);
    expect(onScreen()).toEqual(["ab", "ac"]);
    expect((await commit(fork)).made_from.version).toBe(1);
  });

  it("sends nothing while the browser is offline, and the dialog stays", async () => {
    const fork = await refused();
    act(() => onlineManager.setOnline(false));
    press("Overwrite");
    await waitFor(() => expect(errorTexts()).toEqual([OFFLINE_COMMIT_TEXT]));
    expect(dialog()).not.toBeNull();
    expect(fork.saves).toHaveLength(1);
  });

  it("holds the dialog while it is out", async () => {
    const fork = await refused();
    let answer: () => void = () => {};
    const held = new Promise<void>((resolve) => (answer = resolve));
    fork.beforeSave = () => held;
    press("Overwrite");
    await waitFor(() => expect(inDialog().getByRole("button", { name: "Keep editing" })).toBeDisabled());
    for (const name of ["Reload", "Overwrite"]) {
      expect(inDialog().getByRole("button", { name })).toBeDisabled();
    }
    press("Close dialog");
    fireEvent.keyDown(dialog()!, { key: "Escape" });
    expect(dialog()).not.toBeNull();
    answer();
    await closes();
  });

  it("is waited for by the editor opened again while it is out", async () => {
    const fork = await refused();
    let answer: () => void = () => {};
    const held = new Promise<void>((resolve) => (answer = resolve));
    const out = new Promise<void>((resolve) => {
      fork.beforeSave = () => (resolve(), held);
    });
    press("Overwrite");
    await out;
    unmount();
    emptyStore();
    let reads = 0;
    server.use(http.get(`/api/reservations/${fork.rid}/fork`, () => void reads++));
    const opened = openEditor(fork);
    await delay(50);
    expect(reads).toBe(0);
    answer();
    await opened;
    expect(onScreen()).toEqual(["ab", "ac"]);
  });
});

describe("Reload", () => {
  it("puts the newer version on the canvas and the next Commit of it is taken and releases nothing", async () => {
    const fork = await refused();
    press("Reload");
    await closes();
    expect(onScreen()).toEqual(["ab", "cd"]);
    expect(toastSuccess.mock.calls).toEqual([
      ["v2 is on the canvas. The changes that were on this screen were dropped."],
    ]);
    expect(fork.restores).toEqual([{ version: "fv-2", made_from: expect.objectContaining({ version: 1 }) }]);
    const save = await commit(fork);
    expect([save.status, save.made_from.version]).toEqual([200, 2]);
    expect(fork.wired()).toEqual(["ab", "cd"]);
    expect(fork.patches).toEqual([]);
  });

  it("makes an edit after it a draft of the newer version", async () => {
    const fork = await refused();
    press("Reload");
    await closes();
    draw(fork, "ab", "cd", "bd");
    unmount();
    await waitFor(() => expect(fork.drafts.at(-1)?.made_from.version).toBe(2));
    expect(fork.drafts.at(-1)!.canvas).toMatchObject({ draftOfVersion: 2 });
  });

  it("draws an instance the newer version lacks", async () => {
    const fork = await refused({ booked: ["a", "b", "c", "d", "vm1"], instances: ["vm1"] });
    press("Reload");
    await closes();
    expect(useTopologyStore.getState().nodes.map((n) => n.id)).toContain("vm1");
    expect((await commit(fork)).status).toBe(200);
  });

  it("drops what the person took off: a device the newer version does not draw stays booked", async () => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ab", "ac");
    // The other editor's canvas does not draw d, and its person did not take d off either.
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    await commit(fork);
    press("Reload");
    await closes();
    expect((await commit(fork)).status).toBe(200);
    expect(fork.patches).toEqual([]);
  });

  it("leaves a device on that an earlier visit's draft had taken off, when the newer version does not draw it", async () => {
    const fork = start();
    fork.draft.canvas = Object.assign(fork.canvas("ab", "ac"), { draftOfVersion: 1 });
    fork.undrawn = ["d"];
    await openEditor(fork);
    takeOff("d");
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    await commit(fork);
    await waitFor(() => expect(listed()).toContain("Device name-of-d, from the reservation"));
    press("Reload");
    await closes();
    expect((await commit(fork)).status).toBe(200);
    expect(fork.patches).toEqual([]);
  });

  it("holds the dialog while it is out", async () => {
    const fork = await refused();
    let answer: () => void = () => {};
    const held = new Promise<void>((resolve) => (answer = resolve));
    server.use(http.post(`/api/reservations/${fork.rid}/fork/versions/:id/restore`, () => held));
    press("Reload");
    for (const name of ["Keep editing", "Reload", "Overwrite"]) {
      await waitFor(() => expect(inDialog().getByRole("button", { name })).toBeDisabled());
    }
    answer();
    await closes();
  });

  it("lets the person take a device of the newer version off afterwards", async () => {
    const fork = await refused();
    press("Reload");
    await closes();
    takeOff("d");
    await commit(fork);
    await waitFor(() => expect(fork.patches).toEqual([["a", "b", "c"]]));
  });

  it("keeps what an earlier Commit still owes: a device it could not take off", async () => {
    const fork = start();
    await openEditor(fork);
    takeOff("d");
    server.use(http.patch(`/api/reservations/${fork.rid}`, () => new HttpResponse(null, { status: 503 }), { once: true }));
    await commit(fork);
    await waitFor(() => expect(commitButton()).toBeEnabled());
    expect(fork.booked).toContain("d");
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    await commit(fork);
    press("Reload");
    await closes();
    await commit(fork);
    await waitFor(() => expect(fork.booked).toEqual(["a", "b", "c"]));
  });

  it("does not take off a device that a stored Commit had added", async () => {
    const fork = start({ booked: ["a", "b", "c"] });
    fork.undrawn = ["d"];
    await openEditor(fork);
    draw(fork, "ab", "cd");
    await commit(fork);
    expect(fork.booked).toEqual(["a", "b", "c", "d"]);
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    draw(fork, "ab", "ac");
    await commit(fork);
    press("Reload");
    await closes();
    expect((await commit(fork)).status).toBe(200);
    expect(fork.booked).toEqual(["a", "b", "c", "d"]);
  });

  it("names the devices the refused Commit had added, and the next Commit takes them off again", async () => {
    const fork = start({ booked: ["a", "b", "c"] });
    fork.undrawn = ["d"];
    await openEditor(fork);
    draw(fork, "ab", "cd");
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    await commit(fork);
    expect(fork.patches).toEqual([["a", "b", "c", "d"]]);
    await waitFor(() =>
      expect(dialog()!.textContent).toContain(
        "Added to the reservation before this Commit was refused. Your next Commit from this editor takes off each one the canvas does not draw then: name-of-d",
      ),
    );
    press("Reload");
    await closes();
    await commit(fork);
    await waitFor(() => expect(fork.patches.at(-1)).toEqual(["a", "b", "c"]));
  });

  it.each([
    ["", "cd"],
    [", though the canvas spells its id in capitals", "cD"],
  ])("leaves a device somebody else booked meanwhile on the reservation, and the dialog does not claim it%s", async (_how, line) => {
    const fork = start({ booked: ["a", "b", "c"] });
    fork.undrawn = ["d"];
    await openEditor(fork);
    draw(fork, "ab", line);
    // Booked with Edit Resources, and not drawn by the version committed after it.
    fork.booked.push("d");
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    await commit(fork);
    expect(dialog()!.textContent).not.toContain("Added to the reservation");
    press("Reload");
    await closes();
    expect((await commit(fork)).status).toBe(200);
    expect(new Set(fork.booked.map((id) => id.toLowerCase()))).toEqual(new Set(["a", "b", "c", "d"]));
  });

  it.each([
    ["the Commit added", false, ["a", "b", "c"]],
    ["somebody else booked meanwhile", true, ["a", "b", "c", "d"]],
  ])("after an add with no answer, the next Commit knows a device %s", async (_who, isBookedMeanwhile, left) => {
    const fork = start({ booked: ["a", "b", "c"] });
    fork.undrawn = ["d"];
    await openEditor(fork);
    draw(fork, "ab", "cd");
    if (isBookedMeanwhile) fork.booked.push("d");
    let isStored = false;
    server.use(
      http.patch(
        `/api/reservations/${fork.rid}`,
        async ({ request }) => {
          fork.booked = ((await request.json()) as { device_ids: string[] }).device_ids;
          isStored = true;
          return new HttpResponse(null, { status: 502 });
        },
        { once: true },
      ),
    );
    fireEvent.click(commitButton());
    await waitFor(() => expect(isStored).toBe(true));
    await waitFor(() => expect(commitButton()).toBeEnabled());
    expect(fork.saves).toEqual([]);
    fork.anotherEditorCommits("ab", "bc");
    fork.versions.at(-1)!.canvas.nodes = fork.canvas().nodes.filter((n) => n.id !== "d");
    expect((await commit(fork)).status).toBe(409);
    press("Reload");
    await closes();
    await commit(fork);
    await waitFor(() => expect(fork.booked).toEqual(left));
  });

  it("that fails keeps the dialog and the drawing", async () => {
    const fork = await refused();
    fork.answerNextRestore = () => HttpResponse.json({ detail: "Version not found" }, { status: 404 });
    press("Reload");
    await waitFor(() => expect(errorTexts()).toEqual(["Version not found"]));
    await waitFor(() => expect(inDialog().getByRole("button", { name: "Reload" })).toBeEnabled());
    expect(onScreen()).toEqual(["ab", "ac"]);
  });

  it("with no usable answer closes the dialog over a canvas that cannot be sent", async () => {
    const fork = await refused();
    fork.answerNextRestore = () => HttpResponse.error();
    press("Reload");
    await closes();
    expect(screen.getByText(/v2 may already be stored as the draft, so this canvas is read-only/)).toBeInTheDocument();
    expect(commitButton()).toBeDisabled();
  });
});

describe("a lone editor never meets it", () => {
  it("edit, Commit, edit, Commit: each names the version the one before it stored", async () => {
    const fork = start();
    await openEditor(fork);
    const named = [];
    for (const lines of [["ab", "ac"], ["ac"], [], ["ab"]]) {
      draw(fork, ...lines);
      const save = await commit(fork);
      expect(save.status).toBe(200);
      named.push(save.made_from.version);
    }
    expect(named).toEqual([1, 2, 3, 4]);
    expect(new Set(fork.saves.map((s) => s.made_from.canvas_id)).size).toBe(1);
  });

  it("a Commit whose answer was lost does not refuse the next one", async () => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ab", "ac");
    fork.loseNextAnswer = true;
    await commit(fork);
    expect(fork.wired()).toEqual(["ab", "ac"]);
    draw(fork, "cd");
    const save = await commit(fork);
    expect([save.status, save.made_from.version]).toEqual([200, 1]);
    expect(dialog()).toBeNull();
  });

  it("a draft of an earlier visit names the version it was made from, and its canvas is a new one", async () => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ab", "ac");
    const first = await commit(fork);
    draw(fork, "ab", "ac", "cd");
    unmount();
    await waitFor(() => expect(fork.drafts.at(-1)?.made_from).toEqual({ ...first.made_from, version: 2 }));
    await openEditor(fork);
    expect(onScreen()).toEqual(["ab", "ac", "cd"]);
    const second = await commit(fork);
    expect([second.status, second.made_from.version]).toEqual([200, 2]);
    expect(second.made_from.canvas_id).not.toBe(first.made_from.canvas_id);
  });

  it("a restored version is committed over the newest one the page holds", async () => {
    const fork = start();
    await openEditor(fork);
    draw(fork, "ab", "ac");
    await commit(fork);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const row = (await screen.findByText("v1", { selector: "span" })).closest("div.px-4") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Restore" }));
    const confirm = (await screen.findByText("Restore v1?")).closest("dialog") as HTMLElement;
    fireEvent.click(within(confirm).getByRole("button", { name: "Restore" }));
    await waitFor(() => expect(onScreen()).toEqual(["ab"]));
    expect(toastSuccess.mock.calls).toEqual([
      ["Draft replaced with the restored version. Nothing is wired until you Save."],
    ]);
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const save = await commit(fork);
    expect([save.status, save.made_from.version]).toEqual([200, 2]);
  });
});

it("the draft another editor left is committed as made from its own version, and is refused", async () => {
  const fork = start();
  fork.anotherEditorCommits("ab", "cd");
  fork.draft = { canvas: fork.canvas("ab", "ac"), from: 1 };
  await openEditor(fork);
  const save = await commit(fork);
  expect([save.status, save.made_from.version]).toEqual([409, 1]);
  expect(dialog()).not.toBeNull();
});

it("a refusal that arrives over a version's preview ends it: the person decides on their own canvas", async () => {
  const fork = start();
  await openEditor(fork);
  draw(fork, "ab", "ac");
  fork.anotherEditorCommits("ab", "cd");
  fork.beforeSave = () => delay(150);
  fireEvent.click(commitButton());
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  const row = (await screen.findByText("v1", { selector: "span" })).closest("div.px-4") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name: "Preview" }));
  await waitFor(() => expect(onScreen()).toEqual(["ab"]));
  await waitFor(() => expect(dialog()).not.toBeNull());
  expect(onScreen()).toEqual(["ab", "ac"]);
});

it("a fork answered without the version it was made from is committed as made from the first", async () => {
  const fork = start();
  fork.saysOrigin = false;
  await openEditor(fork);
  expect((await commit(fork)).made_from.version).toBe(1);
});
