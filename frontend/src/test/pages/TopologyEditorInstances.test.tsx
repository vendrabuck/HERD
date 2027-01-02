// The dynamic instances of a reservation in the live editor (TOPO-INST-4, issue #2652): a
// Commit never takes one off, because that destroys it, whatever became of its node, and the
// page keeps its node on the canvas. A physical device taken off the same way still leaves.
// The real page, with a small reservations service at the network and the props the page
// hands React Flow driven as React Flow drives them.
import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { NodeChangeset, type Edge, type Node, type ReactFlowProps } from "@xyflow/react";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

const { toastError, flow } = vi.hoisted(() => ({
  toastError: vi.fn(),
  flow: { props: null as unknown },
}));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), { error: toastError, success: vi.fn(), custom: vi.fn(), dismiss: vi.fn() }),
}));
vi.mock("@xyflow/react", async () => ({
  ...(await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react")),
  ReactFlow: (props: unknown) => {
    flow.props = props;
    return <div data-testid="react-flow" />;
  },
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
import { DEVICES_UNREAD_COMMIT_TEXT } from "@/lib/deviceSetAfterSave";

const RES_ID = "res-1";
const AT = "2026-06-01T00:00:00.000Z";
const LATER = "2026-06-01T01:00:00.000Z";
const isVm = (id: string) => id.startsWith("vm");

const node = (id: string) => ({
  id: `n-${id}`,
  type: "deviceNode",
  position: { x: 0, y: 0 },
  data: { device: { id, name: `name-of-${id}`, topology_type: isVm(id) ? "CLOUD" : "PHYSICAL" } },
});
const canvasOf = (...ids: string[]) => ({ nodes: ids.map(node), edges: [], selectedEdgeLayer: "L2" });
type Canvas = ReturnType<typeof canvasOf> & { draftOfVersion?: number };
const drawnIn = (canvas: { nodes?: unknown[] } | null) =>
  (canvas?.nodes ?? []).map((n) => (n as ReturnType<typeof node>).data.device.id);

interface Start {
  booked: string[];
  draft: Canvas | null;
  /** The saved versions' canvases, the first one first. */
  saved: (Canvas | null)[];
  /** False: a server that stores a canvas as it was sent, without the instances it lacks. */
  draws?: boolean;
  topology?: string | null;
  /** How many dynamic requests it has; one for each instance when not given. */
  requests?: number;
}

function startLab({ booked, draft, saved, draws = true, topology = null, requests }: Start) {
  const lab = {
    booked: [...booked],
    draft,
    sent: [] as (string | string[])[],
    /** What inventory answers a batch read, in place of every device asked for. */
    inventory: null as null | ((ids: string[]) => Response),
    forkReads: 0,
    refuseForkRead: [] as (() => Response)[],
    topologyReads: 0,
  };
  const complete = (canvas: Canvas | null): Canvas => {
    const sent = canvas ?? canvasOf();
    const missing = lab.booked.filter((id) => draws && isVm(id) && !drawnIn(sent).includes(id));
    return { ...sent, nodes: [...sent.nodes, ...missing.map(node)] };
  };
  const reservation = () => ({
    id: RES_ID,
    user_id: "u",
    owner_name: "u",
    device_ids: lab.booked,
    device_added_at: Object.fromEntries(lab.booked.map((id) => [id, AT])),
    dynamic_requests: booked.filter(isVm).slice(0, requests).map((id) => ({ id: `r-${id}`, template_id: "t" })),
    topology_id: topology,
    topology_type: "PHYSICAL",
    purpose: "p",
    start_time: AT,
    end_time: "2026-06-02T00:00:00Z",
    status: "ACTIVE",
    created_at: AT,
  });
  const versions = saved.map((canvas, index) => ({
    id: `fv-${index + 1}`,
    fork_id: "fork-1",
    version_number: index + 1,
    restored_from_id: null,
    created_at: LATER,
    canvas,
  }));
  const base = `/api/reservations/${RES_ID}`;
  server.use(
    http.get(`${base}/fork`, () => {
      lab.forkReads += 1;
      const refused = lab.refuseForkRead.shift();
      if (refused) return refused();
      return HttpResponse.json({
        id: "fork-1",
        reservation_id: RES_ID,
        parent_topology_id: topology,
        parent_version_id: null,
        status: "ACTIVE",
        canvas_data: lab.draft,
        created_at: AT,
        updated_at: AT,
        connections: [],
        versions: [...versions].reverse(),
        draft_restored_from_id: null,
      });
    }),
    http.get(`${base}/fork/versions/:id`, ({ params }) => {
      const { canvas, ...found } = versions.find((v) => v.id === params.id)!;
      return HttpResponse.json({ ...found, canvas_data: canvas });
    }),
    http.post(`${base}/fork/versions/:id/restore`, ({ params }) => {
      lab.draft = complete(versions.find((v) => v.id === params.id)!.canvas);
      return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [], draft_restored_from_id: params.id });
    }),
    http.put(`${base}/fork/canvas`, async ({ request }) => {
      lab.draft = complete(((await request.json()) as { canvas_data: Canvas }).canvas_data);
      return HttpResponse.json({ id: "fork-1", valid: true, invalid_edges: [] });
    }),
    http.post(`${base}/fork/save`, async ({ request }) => {
      lab.draft = complete(((await request.json()) as { canvas_data: Canvas }).canvas_data);
      lab.sent.push("save");
      return HttpResponse.json({ fork_id: "fork-1", version_number: 9, released: [], built: [], unchanged_count: 0 });
    }),
    http.patch(base, async ({ request }) => {
      lab.booked = ((await request.json()) as { device_ids: string[] }).device_ids;
      lab.sent.push(lab.booked);
      return HttpResponse.json(reservation());
    }),
    http.get(base, () => HttpResponse.json(reservation())),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get("/api/cabling/topologies/:id", ({ params }) => {
      lab.topologyReads += 1;
      return HttpResponse.json({ id: params.id, name: "Parent", created_by: "u", canvas_data: canvasOf() });
    }),
    http.post("/api/inventory/devices/batch", async ({ request }) => {
      const ids = ((await request.json()) as { device_ids: string[] }).device_ids;
      if (lab.inventory) return lab.inventory(ids);
      return HttpResponse.json({ items: ids.map(inInventory) });
    }),
  );
  return lab;
}
type Lab = ReturnType<typeof startLab>;
const inInventory = (id: string) => ({
  ...node(id).data.device,
  connection_type: isVm(id) ? "Hypervisor" : "Management",
  request_id: isVm(id) ? `r-${id}` : null,
});

async function openEditor(topology: string | null = null) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[forkEditorPath({ id: RES_ID, topology_id: topology })]}>
        <Routes>
          <Route path="/topology/:id" element={<p>another page</p>} />
          <Route path="/topology/topo-1" element={<TopologyEditorPage />} />
          <Route path="/topology/reservation" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  await waitForCanvasReady();
  await waitFor(() => expect(commitButton()).toBeEnabled());
}

const commitButton = () => screen.getByRole("button", { name: "Commit to reservation" });
async function commit(lab: Lab) {
  const before = lab.sent.length;
  fireEvent.click(commitButton());
  await waitFor(() => expect(lab.sent.length + toastError.mock.calls.length).toBeGreaterThan(before));
  await waitFor(() => expect(commitButton()).toBeEnabled());
  return lab.sent.slice(before);
}

const onScreen = () => drawnIn(useTopologyStore.getState());
const errorTexts = () => toastError.mock.calls.map(([message]) => toastText(message));

/** A press of Delete with these selected: React Flow asks the page, then reports what goes. */
async function pressDelete(...ids: string[]) {
  const props = flow.props as ReactFlowProps<Node, Edge>;
  const nodes = (props.nodes ?? []).filter((n) => ids.includes(n.id.slice(2)));
  const edges = (props.edges ?? []).filter((e) => nodes.some((n) => [e.source, e.target].includes(n.id)));
  await act(async () => {
    const answer = await props.onBeforeDelete!({ nodes, edges });
    const going = typeof answer === "boolean" ? { nodes: answer ? nodes : [] } : answer;
    if (going.nodes.length === 0) return;
    props.onNodesDelete?.(going.nodes);
    props.onNodesChange?.(new NodeChangeset(going.nodes.map(({ id }) => ({ type: "remove" as const, id }))));
  });
}
const takeOffBehindThePage = (id: string) =>
  act(() => useTopologyStore.setState((s) => ({ nodes: s.nodes.filter((n) => n.id !== `n-${id}`) })));

function clearCanvas() {
  fireEvent.click(screen.getByRole("button", { name: "Clear canvas" }));
  const dialog = screen.getByText("Clear canvas?").closest("dialog") as HTMLElement;
  const says = dialog.textContent;
  fireEvent.click(within(dialog).getByRole("button", { name: "Clear" }));
  return says;
}

async function restore(lab: Lab, name: string) {
  const before = lab.forkReads;
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  const row = (await screen.findByText(name, { selector: "span" })).closest("div.px-4") as HTMLElement;
  fireEvent.click(within(row).getByRole("button", { name: "Restore" }));
  const dialog = (await screen.findByText(`Restore ${name}?`)).closest("dialog") as HTMLElement;
  fireEvent.click(within(dialog).getByRole("button", { name: "Restore" }));
  await waitFor(() => expect(lab.forkReads).toBeGreaterThan(before));
  fireEvent.click(screen.getByRole("button", { name: "History" }));
  await waitFor(() => expect(commitButton()).toBeEnabled());
}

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
  vi.clearAllMocks();
  emptyStore();
});

const ALL = ["a", "b", "vm1", "vm2"];
const full = (): Start => ({ booked: ALL, draft: canvasOf(...ALL), saved: [canvasOf(...ALL)] });
const ONE_STAYS =
  "\u2068name-of-vm1\u2069 stays on the canvas: this reservation made it, and only Edit Resources on the reservation gives it up.";

describe("Delete", () => {
  it("leaves an instance where it is and says why, and a Commit takes nothing off", async () => {
    const lab = startLab(full());
    await openEditor();
    await pressDelete("vm1");
    expect(onScreen()).toEqual(ALL);
    expect(errorTexts()).toEqual([ONE_STAYS]);
    toastError.mockClear();
    expect(await commit(lab)).toEqual(["save"]);
    expect(lab.booked).toEqual(ALL);
  });

  it("takes the physical devices of a selection and leaves its instances", async () => {
    const lab = startLab(full());
    await openEditor();
    await pressDelete("a", "vm1", "vm2");
    expect(onScreen()).toEqual(["b", "vm1", "vm2"]);
    expect(errorTexts()).toEqual([
      "2 dynamic instances stay on the canvas: this reservation made them, and only Edit Resources on the reservation gives them up.",
    ]);
    toastError.mockClear();
    expect(await commit(lab)).toEqual(["save", ["b", "vm1", "vm2"]]);
  });

  it("takes a physical device alone and says nothing", async () => {
    startLab(full());
    await openEditor();
    await pressDelete("a");
    expect(onScreen()).toEqual(["b", "vm1", "vm2"]);
    expect(errorTexts()).toEqual([]);
  });

  it("takes a device of that kind from a reservation that booked no instance", async () => {
    const lab = startLab({ ...full(), requests: 0 });
    await openEditor();
    await pressDelete("vm1");
    expect(onScreen()).toEqual(["a", "b", "vm2"]);
    expect(await commit(lab)).toEqual(["save", ["a", "b", "vm2"]]);
  });

  it("takes an instance the reservation does not hold any more", async () => {
    startLab({ ...full(), booked: ["a", "b", "vm2"] });
    await openEditor();
    await pressDelete("vm1");
    expect(onScreen()).toEqual(["a", "b", "vm2"]);
  });
});

it("Clear canvas leaves the instances, says so, and a Commit takes off the physical devices alone", async () => {
  const lab = startLab(full());
  await openEditor();
  expect(clearCanvas()).toContain(
    "This will remove all other devices and all connections from the canvas. 2 dynamic instances stay: only Edit Resources on the reservation gives them up.",
  );
  expect(onScreen()).toEqual(["vm1", "vm2"]);
  expect(await commit(lab)).toEqual(["save", ["vm1", "vm2"]]);
});

it("Clear canvas beside no instance clears everything and says what it always did", async () => {
  startLab({ booked: ["a"], draft: canvasOf("a"), saved: [canvasOf("a")], topology: "topo-1" });
  await openEditor("topo-1");
  expect(clearCanvas()).toContain("This will remove all devices and connections from the canvas.");
  expect(onScreen()).toEqual([]);
});

describe("a canvas that lacks an instance takes none off", () => {
  it("after a restored version without them, which comes back on screen with them", async () => {
    const lab = startLab({ ...full(), saved: [canvasOf("a")] });
    await openEditor();
    await restore(lab, "v1");
    await waitFor(() => expect(onScreen()).toEqual(["a", "vm1", "vm2"]));
    expect(await commit(lab)).toEqual(["save", ["a", "vm1", "vm2"]]);
  });

  it("after a restored version without them, when the draft cannot be read back", async () => {
    const lab = startLab({ ...full(), saved: [canvasOf("a")] });
    await openEditor();
    lab.refuseForkRead = [500, 500, 500, 500].map((status) => () => HttpResponse.json({}, { status }));
    await restore(lab, "v1");
    await waitFor(() => expect(onScreen()).toEqual(["a"]));
    expect(await commit(lab)).toEqual(["save", ["a", "vm1", "vm2"]]);
  });

  it("with a draft from an earlier visit without one the last version draws", async () => {
    const draft = { ...canvasOf("a", "vm2"), draftOfVersion: 1 };
    const lab = startLab({ ...full(), draft, draws: false });
    await openEditor();
    // `b` was taken off in that visit too, and leaves as ever.
    expect(await commit(lab)).toEqual(["save", ["a", "vm1", "vm2"]]);
  });

  const withoutInstances = (ids: string[]) =>
    HttpResponse.json({ items: ids.filter((id) => !isVm(id)).map(inInventory) });

  it.each([
    ["inventory answers it", null],
    ["inventory leaves it out", withoutInstances],
  ])("when its node is gone from the canvas all the same and %s", async (_when, inventory) => {
    const lab = startLab(full());
    await openEditor();
    takeOffBehindThePage("vm1");
    takeOffBehindThePage("a");
    lab.inventory = inventory;
    expect(await commit(lab)).toEqual(["save", ["b", "vm1", "vm2"]]);
  });

  // The nodes of this lab say an id and a name alone, so only inventory tells what they are.
  it.each([
    ["left it out", withoutInstances],
    ["did not answer", () => HttpResponse.json({}, { status: 503 })],
  ])("when inventory %s as the page opened, and leaves it out of the Commit's read", async (_when, opening) => {
    const lab = startLab(full());
    lab.inventory = opening;
    await openEditor();
    await pressDelete("a", "vm1");
    lab.inventory = withoutInstances;
    expect(await commit(lab)).toEqual(["save", ["b", "vm1", "vm2"]]);
  });

  it("sends nothing when inventory cannot be read, and the next Commit carries it out", async () => {
    const lab = startLab(full());
    await openEditor();
    await pressDelete("a");
    lab.inventory = () => HttpResponse.json({}, { status: 503 });
    expect(await commit(lab)).toEqual([]);
    expect(errorTexts()).toEqual([DEVICES_UNREAD_COMMIT_TEXT]);
    lab.inventory = null;
    toastError.mockClear();
    expect(await commit(lab)).toEqual(["save", ["b", "vm1", "vm2"]]);
  });
});

it("a reservation that booked no instance asks inventory nothing more when a device leaves", async () => {
  const lab = startLab({ booked: ["a", "b"], draft: canvasOf("a", "b"), saved: [canvasOf("a", "b")], topology: "topo-1" });
  await openEditor("topo-1");
  await pressDelete("a");
  lab.inventory = () => HttpResponse.json({}, { status: 503 });
  expect(await commit(lab)).toEqual(["save", ["b"]]);
});

it("opens with no topology to read, for a reservation that names none", async () => {
  const lab = startLab({ booked: ["vm1", "vm2"], draft: canvasOf("vm1", "vm2"), saved: [null] });
  await openEditor();
  expect(onScreen()).toEqual(["vm1", "vm2"]);
  expect(lab.topologyReads).toBe(0);
  expect(await commit(lab)).toEqual(["save"]);
});

describe("a line to an instance", () => {
  const SENTENCE = "\u2068name-of-vm1\u2069 has no network port HERD can connect.";
  const props = () => flow.props as ReactFlowProps<Node, Edge>;
  const select = (...ids: string[]) =>
    act(() => useTopologyStore.setState((s) => ({ nodes: s.nodes.map((n) => ({ ...n, selected: ids.includes(n.id.slice(2)) })) })));
  const nothingDrawn = () => {
    expect(useTopologyStore.getState().edges).toEqual([]);
    expect(document.querySelector("dialog[open]")).toBeNull();
  };

  it.each([
    ["two instances", ["vm1", "vm2"]],
    ["an instance and a physical device", ["a", "vm1"]],
  ])("Connect selected with %s is off, described by the sentence, and draws nothing", async (_what, ids) => {
    startLab(full());
    await openEditor();
    select(...ids);
    const button = screen.getByRole("button", { name: "Connect selected" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toHaveAccessibleDescription(SENTENCE);
    const note = screen.getByText(SENTENCE);
    expect(note).toHaveAttribute("aria-live", "polite");
    expect(note).toHaveClass("[overflow-wrap:anywhere]");
    fireEvent.click(button);
    nothingDrawn();
  });

  it("a drag that ends on one, or two clicks, says the sentence and draws nothing", async () => {
    startLab(full());
    await openEditor();
    const [from, to] = ["a", "vm1"].map((id) => ({ id: `n-${id}` }));
    const ended = { isValid: false, fromNode: from, toNode: to } as unknown as Parameters<NonNullable<ReactFlowProps["onConnectEnd"]>>[1];
    act(() => props().onConnectEnd!(new MouseEvent("mouseup"), ended));
    expect(errorTexts()).toEqual([SENTENCE]);
    act(() => {
      props().onClickConnectStart!(new MouseEvent("click"), { nodeId: from.id, handleId: "right", handleType: "source" });
      props().onNodeClick!({} as React.MouseEvent, props().nodes!.find((n) => n.id === to.id)!);
    });
    expect(errorTexts()).toEqual([SENTENCE, SENTENCE]);
    nothingDrawn();
  });

  it("opens no dialog even when React Flow hands the page such a line", async () => {
    startLab(full());
    await openEditor();
    act(() => props().onConnect!({ source: "n-vm1", target: "n-vm2", sourceHandle: null, targetHandle: null }));
    nothingDrawn();
  });

  // React Flow gives a node `pointer-events: all` as soon as it has a click handler, also on
  // a canvas where nothing can be selected or moved.
  it("is listened for while the canvas takes edits, and not on a read-only one", async () => {
    startLab(full());
    await openEditor();
    expect(props().onNodeClick).toBeDefined();
    fireEvent.click(screen.getByRole("button", { name: "History" }));
    fireEvent.click(await screen.findByRole("button", { name: /^Preview/ }));
    await screen.findByRole("button", { name: /^Exit preview/ });
    expect(props().nodesConnectable).toBe(false);
    expect(props().onNodeClick).toBeUndefined();
  });

  it("that the stored canvas holds is still drawn", async () => {
    const line = { id: "l", source: "n-a", target: "n-vm1", data: { layer: "L2" } };
    const draft = { ...canvasOf(...ALL), edges: [line] } as unknown as Canvas;
    startLab({ ...full(), draft });
    await openEditor();
    expect(props().edges!.map((e) => e.id)).toEqual(["l"]);
    expect(errorTexts()).toEqual([]);
  });
});
