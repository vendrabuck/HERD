import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { NodeChangeset, type Node } from "@xyflow/react";
import { createQueryClient } from "@/lib/createQueryClient";
import type { AIGenerateResponse } from "@/types/ai.types";
import type { User } from "@/types/auth.types";
import type { CanvasData, CanvasNodeData } from "@/types/topology.types";

// Issue #2343 (TOPO-UI-9): a booking made from the editor holds what the saved topology
// holds. Through the real page, store, reservation form, and hooks, with every request
// read at the network.

const { toastError, toastSuccess } = vi.hoisted(() => ({ toastError: vi.fn(), toastSuccess: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((msg: string) => toastSuccess(msg), {
    error: toastError,
    success: toastSuccess,
    custom: vi.fn(),
    dismiss: vi.fn(),
    remove: vi.fn(),
  }),
}));

const canvasProps = vi.hoisted(() => ({ nodes: [] as { id: string; data: object }[] }));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: { nodes: { id: string; data: object }[]; children?: React.ReactNode }) => {
      canvasProps.nodes = props.nodes;
      return <div data-testid="react-flow">{props.children}</div>;
    },
    Background: () => null,
    Controls: () => null,
    MiniMap: () => null,
  };
});
vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return { ...actual, hydrateCanvasNodes: (canvas: CanvasData) => Promise.resolve(canvas) };
});
vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({ EquipmentBrowser: () => null }));
const aiDialogProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: Record<string, unknown>) => {
    aiDialogProps.current = props;
    return null;
  },
}));

import { server } from "../mocks/server";
import { MemoryDataRouter } from "../dataRouter";
import { waitForCanvasReady } from "../canvasReady";
import { SAVE_UNCONFIRMED_TEXT } from "@/lib/topologySaveConflict";
import { toastText } from "../toastText";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";

const TOPO_ID = "topo-2343";
const CLONE_ID = "topo-2343-clone";
const OTHER_ID = "topo-2343-other";
const OWNER = "u-owner";
const ROUTE = { destination: "10.0.0.0/24", interface: "eth1", next_hop: null, virtual_router: null };
const LOCK_TEXT =
  "Topology is in use by an active reservation owned by another user; editing its wiring is blocked";
const UNREAD_TEXT = "Nothing was reserved, because the saved topology could not be read. Try again.";

function deviceNode(id: string, deviceId: string, data: object = {}): Node<CanvasNodeData> {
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
const elementNode = (id: string, label: string) =>
  ({
    id,
    type: "networkElementNode",
    position: { x: 0, y: 200 },
    data: { element: { id: `el-${id}`, element_type: "vlan_segment", label, attrs: {} } },
  }) as Node<CanvasNodeData>;
const placeholder = (count: number) =>
  ({
    id: "n-plan",
    type: "dynamicPlaceholderNode",
    position: { x: 0, y: 90 },
    data: { templateId: "tpl-1", templateName: "vm", templateIcon: null, count },
  }) as Node<CanvasNodeData>;
const line = (id: string, source: string, target: string, data: object) =>
  ({ id, source, target, type: "layerEdge", data: { layer: "L1", ...data } }) as CanvasData["edges"][number];

const STORED: CanvasData = {
  nodes: [deviceNode("n-a", "d-a"), deviceNode("n-b", "d-b", { l3: { routes: [ROUTE] } }), elementNode("n-v", "VLAN 10")],
  edges: [line("e-ab", "n-a", "n-b", { source_port_name: "eth1", target_port_name: "eth2" })],
  selectedEdgeLayer: "L1",
};
const STORED_ROW = { id: TOPO_ID, name: "Shared lab", canvas_data: STORED };
const THEIRS: CanvasData = { ...STORED, edges: [] };

interface Put {
  id: string;
  canvas_data: CanvasData;
  expected_revision: number;
  description?: string;
}

function held() {
  let release!: () => void;
  const until = new Promise<void>((resolve) => (release = resolve));
  return { until, release };
}

function serve(stored: CanvasData | null = STORED) {
  const row = (id: string, name: string, canvas: CanvasData | null, revision: number, owner: string) => ({
    id,
    name,
    created_by: owner,
    owner_name: owner,
    created_at: "2026-05-01T00:00:00Z",
    updated_at: "2026-05-01T00:00:00Z",
    modified_by: null,
    revision,
    canvas_data: canvas,
  });
  const topologies: Record<string, ReturnType<typeof row>> = {
    [TOPO_ID]: row(TOPO_ID, "Shared lab", stored, 1, OWNER),
    [OTHER_ID]: row(OTHER_ID, "Other lab", STORED, 30, OWNER),
  };
  const sent = { puts: [] as Put[], bookings: [] as Record<string, unknown>[], clones: [] as { name: string }[], reads: 0, validations: 0 };
  // Settled before each answer; a Response is the answer. Replaced by the tests.
  const answer = {
    put: async (): Promise<Response | void> => {},
    read: async (): Promise<Response | void> => {},
    clone: async (): Promise<Response | void> => {},
    validate: async (): Promise<Response | void> => {},
    book: async (): Promise<Response | void> => {},
  };
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
    http.get("/api/inventory/templates", () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 })),
    http.post("/api/cabling/pathfind/batch", async ({ request }) => {
      const { pairs } = (await request.json()) as { pairs: unknown[] };
      return HttpResponse.json({ results: pairs.map(() => ({ reachable: true, hop_count: 1, paths: [] })) });
    }),
    http.get("/api/cabling/topologies/:id/versions", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 200 }),
    ),
    http.get("/api/cabling/topologies/:id", async ({ params }) => {
      sent.reads += 1;
      return (await answer.read()) ?? HttpResponse.json(topologies[params.id as string]);
    }),
    http.put("/api/cabling/topologies/:id", async ({ params, request }) => {
      const id = params.id as string;
      const body = (await request.json()) as Omit<Put, "id">;
      sent.puts.push({ id, ...body });
      const other = await answer.put();
      if (other) return other;
      const now = topologies[id];
      if (body.expected_revision !== now.revision) {
        return HttpResponse.json(
          { detail: { error: "topology_changed", message: "changed", current_revision: now.revision } },
          { status: 409 },
        );
      }
      topologies[id] = { ...now, revision: now.revision + 1, canvas_data: body.canvas_data };
      return HttpResponse.json(topologies[id]);
    }),
    http.post("/api/cabling/topologies/:id/validate", async () => {
      sent.validations += 1;
      return (
        (await answer.validate()) ??
        HttpResponse.json({ valid: true, invalid_edges: [], device_ids: [], invalid_routes: [] })
      );
    }),
    http.post("/api/cabling/topologies/:id/clone", async ({ params, request }) => {
      const body = (await request.json()) as { name: string };
      sent.clones.push(body);
      const other = await answer.clone();
      if (other) return other;
      topologies[CLONE_ID] = row(CLONE_ID, body.name, topologies[params.id as string].canvas_data, 7, "u-other");
      return HttpResponse.json(topologies[CLONE_ID], { status: 201 });
    }),
    http.post("/api/reservations/", async ({ request }) => {
      const body = (await request.json()) as Record<string, unknown>;
      sent.bookings.push(body);
      const other = await answer.book();
      if (other) return other;
      const now = topologies[body.topology_id as string];
      if (body.topology_revision !== now.revision) {
        return HttpResponse.json(
          { detail: { error: "topology_changed", message: "changed", current_revision: now.revision } },
          { status: 409 },
        );
      }
      return HttpResponse.json({ id: "res-new", device_ids: [], status: "PENDING" });
    }),
  );
  const store = (id: string, canvas: CanvasData) => {
    topologies[id] = { ...topologies[id], revision: topologies[id].revision + 1, canvas_data: canvas };
  };
  return {
    sent,
    answer,
    stored: (id = TOPO_ID) => topologies[id],
    store,
    // Another tab or person saves the topology.
    savedElsewhere: (canvas: CanvasData) => store(TOPO_ID, canvas),
  };
}

function Path() {
  return <p data-testid="path">{useLocation().pathname}</p>;
}

async function open() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 30_000 }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[`/topology/${TOPO_ID}`]}>
        <Path />
        <Link to="/elsewhere">Elsewhere</Link>
        <Link to={`/topology/${OTHER_ID}`}>Other lab</Link>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
          <Route
            path="*"
            element={
              <div>
                another page <Link to={`/topology/${TOPO_ID}`}>Shared lab</Link>
              </div>
            }
          />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  await screen.findByText("Shared lab");
  await waitForCanvasReady();
}

const store = () => useTopologyStore.getState();
const button = (name: string | RegExp) => screen.getByRole("button", { name });
const pressReserve = () => fireEvent.click(button(/^Reserve Topology/));
const question = () => screen.queryByRole("dialog", { name: "Save before you reserve?" });
const cloneQuestion = () => screen.queryByRole("dialog", { name: "You cannot save this topology" });
// By role: the closed AI commit dialog holds a start time of its own.
const form = () => screen.queryByRole("dialog", { name: "Create Reservation" });
// The nodes drawn with the red mark of a bad route.
const marked = () =>
  canvasProps.nodes.filter((n) => (n.data as { l3ValidationInvalid?: boolean }).l3ValidationInvalid).map((n) => n.id);
const errors = () => toastError.mock.calls.map(([message]) => toastText(message));
const deviceIdsOf = (canvas: CanvasData | null) =>
  (canvas?.nodes ?? []).flatMap((n) => (n.data as { device?: { id: string } }).device?.id ?? []);
const signInAs = (id: string, role = "user") =>
  act(() => useAuthStore.setState({ isAuthenticated: true, user: { id, role } as User }));

const addDevice = () => act(() => store().addDeviceNode(deviceNode("n-c", "d-c")));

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

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

beforeEach(() => {
  useAuthStore.setState({ isAuthenticated: true, user: { id: OWNER, role: "user" } as User });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ isAuthenticated: false, user: null });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("Reserve Topology asks before it books a canvas that is not the saved one (issue #2343)", () => {
  it.each<[string, () => void, (() => void)?]>([
    ["a device added", () => store().addDeviceNode(deviceNode("n-c", "d-c"))],
    ["a device removed", () => useTopologyStore.setState((s) => ({ nodes: s.nodes.filter((n) => n.id !== "n-a"), edges: [] }))],
    [
      "a device swapped for another",
      () => useTopologyStore.setState((s) => ({ nodes: s.nodes.map((n) => (n.id === "n-a" ? deviceNode("n-a", "d-c") : n)) })),
    ],
    [
      "a line added",
      () =>
        store().addEnrichedEdge(
          { source: "n-a", target: "n-b", sourceHandle: null, targetHandle: null },
          { layer: "L1", source_port_name: "eth7", target_port_name: "eth8" },
        ),
    ],
    [
      "a line drawn to a network element",
      () =>
        store().addEnrichedEdge(
          { source: "n-a", target: "n-v", sourceHandle: null, targetHandle: null },
          { layer: "L2", source_port_name: "eth5" },
        ),
    ],
    ["a line removed", () => store().removeEdge("e-ab")],
    [
      "a line redrawn on another port",
      () => useTopologyStore.setState({ edges: [line("e-2", "n-a", "n-b", { source_port_name: "eth9", target_port_name: "eth2" })] }),
    ],
    [
      "a line redrawn on another layer",
      () =>
        useTopologyStore.setState({
          edges: [line("e-2", "n-a", "n-b", { layer: "L2", source_port_name: "eth1", target_port_name: "eth2" })],
        }),
    ],
    ["a route changed", () => store().setNodeL3Routes("n-b", [{ ...ROUTE, interface: "eth9" }])],
    ["an AI proposal kept with Modify", propose, () => fireEvent.click(button("Modify"))],
  ])("%s: asks, and sends nothing until answered; Keep editing books nothing", async (_label, edit, then) => {
    const { sent } = serve();
    await open();
    act(edit);
    then?.();
    pressReserve();
    expect(question()).toHaveAccessibleDescription(
      "The canvas on screen is not the saved topology. A reservation gets the devices, lines, and routes of the saved one.",
    );
    expect(form()).toBeNull();
    fireEvent.click(within(question()!).getByRole("button", { name: "Keep editing" }));
    expect(question()).toBeNull();
    expect(form()).toBeNull();
    expect(sent.puts).toEqual([]);
    expect(sent.bookings).toEqual([]);
  });

  it.each<[string, () => void, string[]]>([
    ["nothing changed", () => {}, ["d-a", "d-b"]],
    [
      "a node moved",
      () =>
        store().onNodesChange(
          new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-a", type: "position", position: { x: 400, y: 9 }, dragging: false }]),
        ),
      ["d-a", "d-b"],
    ],
    ["a network element renamed", () => store().setNetworkElementLabel("n-v", "VLAN 20"), ["d-a", "d-b"]],
    ["a network element added with no line", () => store().addDeviceNode(elementNode("n-w", "VLAN 30")), ["d-a", "d-b"]],
    ["the layer tool", () => store().setSelectedEdgeLayer("L3"), ["d-a", "d-b"]],
    [
      "a selection",
      () => store().onNodesChange(new NodeChangeset<Node<CanvasNodeData>>([{ id: "n-a", type: "select", selected: true }])),
      ["d-a", "d-b"],
    ],
    ["a dynamic placeholder added", () => store().addDeviceNode(placeholder(2)), ["d-a", "d-b"]],
    ["an AI proposal under review", propose, ["d-a", "d-b"]],
    [
      "a device added and taken off again",
      () => {
        store().addDeviceNode(deviceNode("n-c", "d-c"));
        useTopologyStore.setState((s) => ({ nodes: s.nodes.filter((n) => n.id !== "n-c") }));
      },
      ["d-a", "d-b"],
    ],
  ])("%s: does not ask, and books the saved devices", async (_label, edit, booked) => {
    const { sent } = serve();
    await open();
    act(edit);
    pressReserve();
    expect(question()).toBeNull();
    expect(form()).toBeInTheDocument();
    fireEvent.click(button("Create"));
    await waitFor(() => expect(sent.bookings).toHaveLength(1));
    expect(sent.bookings[0]).toMatchObject({ device_ids: booked, topology_id: TOPO_ID });
    expect(sent.puts).toEqual([]);
  });

  it("Save and reserve stores the canvas, then opens the form, which books what was stored", async () => {
    const lab = serve();
    await open();
    addDevice();
    pressReserve();
    const put = held();
    lab.answer.put = () => put.until;
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    // Both buttons wait for the save, and the form is not there yet.
    for (const name of ["Save and reserve", "Keep editing"]) {
      expect(within(question()!).getByRole("button", { name })).toBeDisabled();
    }
    expect(form()).toBeNull();
    put.release();
    await waitFor(() => expect(form()).toBeInTheDocument());
    expect(question()).toBeNull();
    expect(lab.sent.bookings).toEqual([]);

    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.bookings).toHaveLength(1));
    expect(lab.sent.bookings[0].device_ids).toEqual(["d-a", "d-b", "d-c"]);
    expect(deviceIdsOf(lab.stored().canvas_data)).toEqual(["d-a", "d-b", "d-c"]);
    expect(lab.sent.puts).toHaveLength(1);
  });

  const replacements: [string, (lab: ReturnType<typeof serve>) => Promise<void>][] = [
    [
      "a newer save took the route away",
      async (lab) => {
        act(() => store().setNodeL3Routes("n-b", []));
        fireEvent.click(button("Save"));
        await waitFor(() => expect(lab.sent.puts).toHaveLength(2));
        await waitFor(() => expect(button("Save")).toBeEnabled());
      },
    ],
    [
      "the topology saved elsewhere was loaded",
      async (lab) => {
        lab.savedElsewhere(THEIRS);
        fireEvent.click(button("Save"));
        const changed = await screen.findByRole("dialog", { name: "Topology changed" });
        fireEvent.click(within(changed).getByRole("button", { name: "Reload" }));
        await waitFor(() => expect(store().nodes.map((n) => n.id)).not.toContain("n-c"));
      },
    ],
  ];
  it.each(replacements)("a route check answered after its canvas was replaced says nothing: %s", async (_label, replace) => {
    const lab = serve();
    await open();
    addDevice();
    const check = held();
    lab.answer.validate = async () => {
      await check.until;
      const bad = { node_id: "n-b", device_id: "d-b", index: 0, destination: "10.0.0.0/24", reason: "l3_interface_missing" };
      return HttpResponse.json({ valid: false, invalid_edges: [], device_ids: [], invalid_routes: [bad] });
    };
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(form()).toBeInTheDocument());
    await waitFor(() => expect(lab.sent.validations).toBe(1));
    fireEvent.click(button("Cancel"));
    await replace(lab);
    check.release();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(errors()).toEqual([]);
    expect(marked()).toEqual([]);
  });

  it.each([
    ["names a route, first", [0, 1], false],
    ["names a route, last", [1, 0], false],
    ["says inventory is unavailable, first", [0, 1], true],
    ["says inventory is unavailable, last", [1, 0], true],
  ])("of two saves whose route checks are both out, only the newer one's answer counts, once: the older %s", async (_label, order, outage) => {
    const lab = serve();
    await open();
    const checks = [held(), held()];
    lab.answer.validate = async () => {
      const mine = lab.sent.validations - 1;
      await checks[mine].until;
      if (outage && mine === 0) {
        return HttpResponse.json({ detail: { error: "l3_config_unavailable", message: "x" } }, { status: 503 });
      }
      const bad = { node_id: ["n-b", "n-c"][mine], device_id: ["d-b", "d-c"][mine], index: 0, destination: "10.0.0.0/24", reason: "l3_interface_missing" };
      return HttpResponse.json({ valid: false, invalid_edges: [], device_ids: [], invalid_routes: [bad] });
    };
    const save = async (nth: number) => {
      await waitFor(() => expect(button("Save")).toBeEnabled());
      fireEvent.click(button("Save"));
      await waitFor(() => expect(lab.sent.validations).toBe(nth));
    };
    await save(1);
    addDevice();
    act(() => store().setNodeL3Routes("n-c", [ROUTE]));
    await save(2);
    for (const nth of order) {
      checks[nth].release();
      await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    }
    await waitFor(() => expect(errors()).toEqual([expect.stringMatching(/^Routing intent has 1 problem: .*name-d-c/)]));
    expect(marked()).toEqual(["n-c"]);
  });

  it("Save and reserve does not wait for the check of the saved routes, which still names a bad one", async () => {
    const lab = serve();
    await open();
    addDevice();
    const check = held();
    lab.answer.validate = async () => {
      await check.until;
      const bad = { node_id: "n-b", device_id: "d-b", index: 0, destination: "10.0.0.0/24", reason: "l3_interface_missing" };
      return HttpResponse.json({ valid: false, invalid_edges: [], device_ids: [], invalid_routes: [bad] });
    };
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(lab.sent.validations).toBe(1));
    await waitFor(() => expect(form()).toBeInTheDocument());
    expect(question()).toBeNull();
    expect(errors()).toEqual([]);
    check.release();
    await waitFor(() => expect(errors()).toEqual([expect.stringMatching(/^Routing intent has 1 problem: /)]));
    expect(form()).toBeInTheDocument();
  });

  it.each([
    ["the edit lock", () => HttpResponse.json({ detail: { message: LOCK_TEXT, reservations: [{ status: "ACTIVE" }] } }, { status: 409 }), `${LOCK_TEXT}: another user's reservation, ACTIVE`],
    ["a refusal", () => HttpResponse.json({ detail: "Not authorized to update this topology" }, { status: 403 }), "Not authorized to update this topology"],
    ["no answer", () => HttpResponse.error(), SAVE_UNCONFIRMED_TEXT["not stored"]],
  ])("a save that fails (%s) says why, opens no form, and books nothing", async (_label, respond, text) => {
    const lab = serve();
    await open();
    addDevice();
    lab.answer.put = async () => respond();
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(errors()).toEqual([text]));
    await waitFor(() => expect(question()).toBeNull());
    expect(form()).toBeNull();
    expect(lab.sent.bookings).toEqual([]);
    expect(store().nodes.map((n) => n.id)).toContain("n-c");
  });

  it("a save stored behind a lost answer opens the form, as one that was answered", async () => {
    const lab = serve();
    await open();
    addDevice();
    lab.answer.put = async () => {
      lab.store(TOPO_ID, lab.sent.puts[0].canvas_data);
      return HttpResponse.error();
    };
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(form()).toBeInTheDocument());
    expect(errors()).toEqual([]);
    expect(lab.sent.puts).toHaveLength(1);
  });

  // A Save whose answer is lost once the person has left by the link named `to`.
  async function leaveBeforeASaveIsJudged(lab: ReturnType<typeof serve>, to: string, outcome: { stored: boolean; unread: boolean }) {
    await open();
    addDevice();
    const put = held();
    lab.answer.put = async () => {
      await put.until;
      if (outcome.stored) lab.store(TOPO_ID, lab.sent.puts[0].canvas_data);
      if (outcome.unread) lab.answer.read = async () => HttpResponse.error();
      return HttpResponse.error();
    };
    fireEvent.click(button("Save"));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: to }));
    fireEvent.click(await screen.findByRole("button", { name: "Leave" }));
    return put;
  }
  const LEFT_TEXT =
    "No usable answer came back to your save of \u2068Shared lab\u2069, so it is not known to be stored. Open the topology to see whether it holds your changes.";

  it.each([
    ["was not stored", { stored: false, unread: false }, ["n-a", "n-b", "n-v"]],
    ["could not be read again", { stored: true, unread: true }, ["n-a", "n-b", "n-v", "n-c"]],
  ])("a person who left the editor before their save %s is told of the topology, which opens as it is stored", async (_label, outcome, stored) => {
    const lab = serve();
    const put = await leaveBeforeASaveIsJudged(lab, "Elsewhere", outcome);
    expect(await screen.findByText("another page")).toBeInTheDocument();
    put.release();
    await waitFor(() => expect(errors()).toEqual([LEFT_TEXT]));
    lab.answer.read = async () => {};
    fireEvent.click(screen.getByRole("link", { name: "Shared lab" }));
    await screen.findByRole("button", { name: "Save" });
    await waitForCanvasReady();
    expect(store().nodes.map((n) => n.id)).toEqual(stored);
  });

  it("a save judged once another topology is open leaves that one's canvas, edits, and revision", async () => {
    const lab = serve();
    const put = await leaveBeforeASaveIsJudged(lab, "Other lab", { stored: false, unread: false });
    await waitFor(() => expect(screen.getByTestId("path")).toHaveTextContent(OTHER_ID));
    await screen.findByRole("button", { name: "Save" });
    await waitForCanvasReady();
    addDevice();
    put.release();
    await waitFor(() => expect(errors()).toEqual([LEFT_TEXT]));
    lab.answer.put = async () => {};
    fireEvent.click(button("Save"));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Topology saved"));
    expect(lab.sent.puts[1]).toMatchObject({ id: OTHER_ID, expected_revision: 30 });
    expect(lab.stored(OTHER_ID).canvas_data?.nodes.map((n) => n.id)).toEqual(["n-a", "n-b", "n-v", "n-c"]);
  });

  it("a save refused because the topology changed opens that dialog, not the form", async () => {
    const lab = serve();
    await open();
    addDevice();
    lab.savedElsewhere(THEIRS);
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    expect(await screen.findByRole("dialog", { name: "Topology changed" })).toBeInTheDocument();
    await waitFor(() => expect(question()).toBeNull());
    expect(form()).toBeNull();
    expect(lab.sent.bookings).toEqual([]);
  });

  it("a Save already out when the question opens settles it: no second save is sent", async () => {
    const lab = serve();
    await open();
    addDevice();
    const put = held();
    lab.answer.put = () => put.until;
    fireEvent.click(button("Save"));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    pressReserve();
    const save = within(question()!).getByRole("button", { name: "Save and reserve" });
    await waitFor(() => expect(save).toBeDisabled());
    put.release();
    await waitFor(() => expect(save).toBeEnabled());
    fireEvent.click(save);
    await waitFor(() => expect(form()).toBeInTheDocument());
    expect(lab.sent.puts).toHaveLength(1);
  });

  it("planned instances are kept through Save and reserve", async () => {
    const lab = serve();
    await open();
    addDevice();
    act(() => store().addDeviceNode(placeholder(2)));
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    expect(await screen.findByLabelText("Instance count 1")).toHaveValue(2);
    expect(lab.sent.puts[0].canvas_data.nodes.map((n) => n.id)).not.toContain("n-plan");
  });

  it("a stored device still marked as proposed, which the load leaves off the canvas, is asked about", async () => {
    const lab = serve({ ...STORED, nodes: [...STORED.nodes, deviceNode("n-p", "d-p", { isProposal: true })] });
    await open();
    expect(deviceIdsOf({ nodes: store().nodes, edges: [] })).toEqual(["d-a", "d-b"]);
    pressReserve();
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    await waitFor(() => expect(form()).toBeInTheDocument());
    expect(deviceIdsOf(lab.stored().canvas_data)).toEqual(["d-a", "d-b"]);
  });
});

describe("the topology saved elsewhere while the reservation form is open (issue #2343)", () => {
  it("Create reads the topology again, books nothing, and asks", async () => {
    const lab = serve();
    await open();
    pressReserve();
    lab.savedElsewhere(THEIRS);
    fireEvent.click(button("Create"));
    await waitFor(() => expect(question()).not.toBeNull());
    expect(form()).toBeNull();
    expect(lab.sent.bookings).toEqual([]);
    // Saving would replace the other change, so the editor says so.
    fireEvent.click(within(question()!).getByRole("button", { name: "Save and reserve" }));
    expect(await screen.findByRole("dialog", { name: "Topology changed" })).toBeInTheDocument();
    expect(lab.sent.bookings).toEqual([]);
  });

  it("a save elsewhere that only moved a node does not stop the booking", async () => {
    const lab = serve();
    await open();
    pressReserve();
    lab.savedElsewhere({ ...STORED, nodes: STORED.nodes.map((n) => ({ ...n, position: { x: 7, y: 7 } })) });
    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.bookings).toHaveLength(1));
  });

  it.each([
    ["no answer", () => HttpResponse.error()],
    ["the topology is gone", () => HttpResponse.json({ detail: "Topology not found" }, { status: 404 })],
    ["an answer that is no topology", () => HttpResponse.json(null)],
    ["an answer that names no revision", () => HttpResponse.json({ ...STORED_ROW, revision: undefined })],
  ])("a topology that cannot be read (%s) books nothing, says so, and keeps the form", async (_label, respond) => {
    const lab = serve();
    await open();
    pressReserve();
    lab.answer.read = async () => respond();
    fireEvent.click(button("Create"));
    await waitFor(() => expect(errors()).toEqual([UNREAD_TEXT]));
    expect(form()).toBeInTheDocument();
    expect(lab.sent.bookings).toEqual([]);
    lab.answer.read = async () => {};
    await waitFor(() => expect(button("Create")).toBeEnabled());
    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.bookings).toHaveLength(1));
  });

  it("Cancel while the topology is read again books nothing and asks nothing", async () => {
    const lab = serve();
    await open();
    pressReserve();
    const read = held();
    const reads = lab.sent.reads;
    lab.savedElsewhere(THEIRS);
    lab.answer.read = () => read.until;
    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.reads).toBe(reads + 1));
    fireEvent.click(button("Cancel"));
    expect(form()).toBeNull();
    read.release();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(question()).toBeNull();
    expect(form()).toBeNull();
    expect(lab.sent.bookings).toEqual([]);
  });

  it("a read that fails after Cancel says nothing", async () => {
    const lab = serve();
    await open();
    pressReserve();
    const read = held();
    const reads = lab.sent.reads;
    lab.answer.read = async () => {
      await read.until;
      return HttpResponse.error();
    };
    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.reads).toBe(reads + 1));
    fireEvent.click(button("Cancel"));
    read.release();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(errors()).toEqual([]);
  });

  it("a read answered after Cancel does not replace the topology saved from here since", async () => {
    const lab = serve();
    await open();
    pressReserve();
    const read = held();
    const reads = lab.sent.reads;
    lab.savedElsewhere(THEIRS);
    const older = lab.stored();
    lab.answer.read = async () => {
      await read.until;
      return HttpResponse.json(older);
    };
    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.reads).toBe(reads + 1));
    fireEvent.click(button("Cancel"));
    lab.answer.read = async () => {};
    fireEvent.click(button("Save"));
    fireEvent.click(within(await screen.findByRole("dialog", { name: "Topology changed" })).getByRole("button", { name: "Overwrite" }));
    await waitFor(() => expect(lab.stored().revision).toBe(3));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Topology changed" })).toBeNull());
    read.release();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    pressReserve();
    expect(question()).toBeNull();
    expect(form()).toBeInTheDocument();
  });
});

describe("the topology saved after Create read it, before the booking is judged (issue #2427)", () => {
  // Runs `write` while the first booking is on its way, as the server sees it.
  const writeUnderTheFirstBooking = (lab: ReturnType<typeof serve>, write: () => void) => {
    lab.answer.book = async () => {
      lab.answer.book = async () => {};
      write();
    };
  };
  const revisionsNamed = (lab: ReturnType<typeof serve>) => lab.sent.bookings.map((b) => b.topology_revision);

  it("Create names the revision it read", async () => {
    const lab = serve();
    await open();
    pressReserve();
    lab.savedElsewhere({ ...STORED });
    fireEvent.click(button("Create"));
    await waitFor(() => expect(form()).toBeNull());
    expect(revisionsNamed(lab)).toEqual([2]);
  });

  it.each([
    ["a line taken off", THEIRS],
    ["a device taken off", { ...STORED, nodes: STORED.nodes.slice(0, 1), edges: [] }],
    ["a device added", { ...STORED, nodes: [...STORED.nodes, deviceNode("n-t", "d-t")] }],
  ])("a booking overtaken by %s is not made, and the editor asks", async (_label, theirs) => {
    const lab = serve();
    await open();
    pressReserve();
    writeUnderTheFirstBooking(lab, () => lab.savedElsewhere(theirs));
    fireEvent.click(button("Create"));
    await waitFor(() => expect(question()).not.toBeNull());
    expect(form()).toBeNull();
    expect(revisionsNamed(lab)).toEqual([1]);
    // The question says it; a toast beside it would say it twice.
    expect(errors()).toEqual([]);
    // Compared with what was read after the refusal, not with the page's older read.
    fireEvent.click(within(question()!).getByRole("button", { name: "Keep editing" }));
    pressReserve();
    expect(question()).not.toBeNull();
  });

  it("a write that changes nothing booked, a rename, is booked over on the second try, once", async () => {
    const lab = serve();
    await open();
    pressReserve();
    writeUnderTheFirstBooking(lab, () => lab.savedElsewhere({ ...STORED }));
    fireEvent.click(button("Create"));
    await waitFor(() => expect(form()).toBeNull());
    expect(revisionsNamed(lab)).toEqual([1, 2]);
    expect(question()).toBeNull();
    expect(errors()).toEqual([]);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
  });

  it("a topology written under every booking is tried twice, and the form stays", async () => {
    const lab = serve();
    await open();
    pressReserve();
    lab.answer.book = async () => lab.savedElsewhere({ ...STORED });
    fireEvent.click(button("Create"));
    await waitFor(() => expect(errors()).toHaveLength(1));
    await waitFor(() => expect(button("Create")).toBeEnabled());
    expect(revisionsNamed(lab)).toEqual([1, 2]);
    expect(form()).toBeInTheDocument();
  });

  it("a topology that cannot be read after the refusal books nothing more and says so", async () => {
    const lab = serve();
    await open();
    pressReserve();
    writeUnderTheFirstBooking(lab, () => {
      lab.savedElsewhere({ ...STORED });
      lab.answer.read = async () => HttpResponse.error();
    });
    fireEvent.click(button("Create"));
    await waitFor(() => expect(errors()).toEqual([UNREAD_TEXT]));
    expect(revisionsNamed(lab)).toEqual([1]);
    expect(form()).toBeInTheDocument();
  });

  it("Cancel while the booking is out books nothing more and asks nothing", async () => {
    const lab = serve();
    await open();
    pressReserve();
    const booking = held();
    writeUnderTheFirstBooking(lab, () => lab.savedElsewhere(THEIRS));
    const write = lab.answer.book;
    lab.answer.book = async () => {
      await booking.until;
      return write();
    };
    fireEvent.click(button("Create"));
    await waitFor(() => expect(lab.sent.bookings).toHaveLength(1));
    fireEvent.click(button("Cancel"));
    booking.release();
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(lab.sent.bookings).toHaveLength(1);
    expect([question(), form()]).toEqual([null, null]);
  });
});

describe("a person who may not save the topology (TOPO-EDIT-1, issue #2343)", () => {
  it("is told so and offered Clone, never a save; the clone holds the canvas on screen and opens", async () => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    fireEvent.change(screen.getByLabelText("Version description"), { target: { value: " third device " } });
    pressReserve();
    expect(question()).toBeNull();
    expect(cloneQuestion()).toHaveAccessibleDescription(
      "The canvas on screen is not the saved topology, and a reservation gets the devices, lines, and routes of the saved one. " +
        "Only the person who created this topology or an admin can save it. " +
        "Clone it to keep this canvas as a topology of your own, then reserve the clone. " +
        "To reserve the saved one instead, reload the page first.",
    );
    expect(within(cloneQuestion()!).queryByRole("button", { name: /save/i })).toBeNull();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));

    // It opens without the question about unsaved changes: the clone holds them.
    await waitFor(() => expect(screen.getByTestId("path")).toHaveTextContent(`/topology/${CLONE_ID}`));
    expect(lab.sent.clones).toEqual([{ name: "Shared lab (copy)" }]);
    expect(lab.sent.puts.map((p) => [p.id, p.expected_revision])).toEqual([[CLONE_ID, 7]]);
    expect(lab.sent.puts[0].description).toBe("third device");
    expect(deviceIdsOf(lab.stored(CLONE_ID).canvas_data)).toEqual(["d-a", "d-b", "d-c"]);
    expect(lab.stored().revision).toBe(1);
    expect(lab.sent.bookings).toEqual([]);

    await waitForCanvasReady();
    await waitFor(() => expect(store().nodes.map((n) => n.id)).toContain("n-c"));
    pressReserve();
    expect(form()).toBeInTheDocument();
  });

  it("is asked when only the owner changed the topology, and told how to reserve it as saved", async () => {
    signInAs("u-other");
    const lab = serve();
    await open();
    pressReserve();
    lab.savedElsewhere(THEIRS);
    fireEvent.click(button("Create"));
    await waitFor(() => expect(cloneQuestion()).not.toBeNull());
    expect(cloneQuestion()).toHaveAccessibleDescription(/To reserve the saved one instead, reload the page first\.$/);
    expect(lab.sent.bookings).toEqual([]);
  });

  it.each([
    ["holds a device still marked as proposed", { ...STORED, nodes: [...STORED.nodes, deviceNode("n-p", "d-p", { isProposal: true })] }],
    ["was emptied", { nodes: [], edges: [] }],
    ["has a line with no path, which disables Reserve", { ...STORED, edges: [line("e-ab", "n-a", "n-b", { pathValid: false })] }],
    ["has a line on an uncabled port, which disables Reserve", { ...STORED, edges: [line("e-ab", "n-a", "n-b", { portsCabled: false })] }],
  ])("is not told to reload when that would not help: the saved topology %s", async (_label, canvas: CanvasData) => {
    signInAs("u-other");
    const lab = serve();
    await open();
    pressReserve();
    lab.savedElsewhere(canvas);
    fireEvent.click(button("Create"));
    await waitFor(() => expect(cloneQuestion()).not.toBeNull());
    expect(cloneQuestion()).toHaveAccessibleDescription(/then reserve the clone\.$/);
    expect(lab.sent.bookings).toEqual([]);
  });

  it("is told to reload when the only line with no path is a proposed one, which the load leaves out", async () => {
    signInAs("u-other");
    serve({ ...STORED, edges: [...STORED.edges, line("e-p", "n-a", "n-b", { pathValid: false, isProposal: true })] });
    await open();
    addDevice();
    pressReserve();
    expect(cloneQuestion()).toHaveAccessibleDescription(/To reserve the saved one instead, reload the page first\.$/);
  });

  it("reserves an unchanged canvas with no question", async () => {
    signInAs("u-other");
    serve();
    await open();
    pressReserve();
    expect(cloneQuestion()).toBeNull();
    expect(form()).toBeInTheDocument();
  });

  it.each(["admin", "superadmin"])("an %s may save it, and is asked to", async (role) => {
    signInAs("u-other", role);
    serve();
    await open();
    addDevice();
    pressReserve();
    expect(cloneQuestion()).toBeNull();
    expect(question()).not.toBeNull();
  });

  it.each([
    ["and planned instances, which it does not hold", true, " Dynamic placeholders are not saved; add them again before you reserve."],
    ["and nothing else", false, ""],
  ])("the clone opens with a message that names it: with an edit %s", async (_label, planned, more) => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    if (planned) act(() => store().addDeviceNode(placeholder(2)));
    pressReserve();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));
    await waitFor(() => expect(screen.getByTestId("path")).toHaveTextContent(CLONE_ID));
    // No description was typed, so none is sent.
    expect(lab.sent.puts.map((p) => "description" in p)).toEqual([false]);
    expect(toastSuccess.mock.calls.map(([message]) => toastText(message))).toEqual([
      "Topology cloned as \u2068Shared lab (copy)\u2069, with this canvas. You can reserve it from here." + more,
    ]);
    expect(cloneQuestion()).toBeNull();
  });

  it("a person who left the editor while the clone was being saved is not taken to it", async () => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    const put = held();
    lab.answer.put = () => put.until;
    pressReserve();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
    fireEvent.click(await screen.findByRole("button", { name: "Leave" }));
    expect(await screen.findByText("another page")).toBeInTheDocument();
    put.release();
    await waitFor(() => expect(lab.stored(CLONE_ID).revision).toBe(8));
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(screen.getByTestId("path")).toHaveTextContent("/elsewhere");
  });

  it("a person who left the editor before the clone's save failed is told of the clone, not of a page they left", async () => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    const put = held();
    lab.answer.put = async () => {
      await put.until;
      return HttpResponse.error();
    };
    pressReserve();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));
    await waitFor(() => expect(lab.sent.puts).toHaveLength(1));
    fireEvent.click(screen.getByRole("link", { name: "Elsewhere" }));
    fireEvent.click(await screen.findByRole("button", { name: "Leave" }));
    expect(await screen.findByText("another page")).toBeInTheDocument();
    put.release();
    await waitFor(() => expect(errors()).toHaveLength(1));
    expect(errors()[0]).toMatch(/^Topology cloned as \u2068Shared lab \(copy\)\u2069, .* Open it to see before you clone again\.$/);
  });

  it("a clone that fails says why and changes nothing", async () => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    lab.answer.clone = async () => HttpResponse.json({ detail: "Topology not found" }, { status: 404 });
    pressReserve();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));
    await waitFor(() => expect(errors()).toEqual(["Topology not found"]));
    await waitFor(() => expect(cloneQuestion()).toBeNull());
    expect(lab.sent.puts).toEqual([]);
    expect(screen.getByTestId("path")).toHaveTextContent(`/topology/${TOPO_ID}`);
  });

  it.each([
    ["the save was not stored", false, false],
    ["the clone could not be read again, and holds the canvas", true, true],
    ["the clone could not be read again, and does not hold it", false, true],
  ])("a clone whose save failed is named once, with what it may hold, and the canvas stays: %s", async (_label, wasStored, unread) => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    lab.answer.put = async () => {
      if (wasStored) lab.store(CLONE_ID, lab.sent.puts[0].canvas_data);
      if (unread) lab.answer.read = async () => HttpResponse.error();
      return HttpResponse.error();
    };
    pressReserve();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));
    await waitFor(() =>
      expect(errors()).toEqual([
        "Topology cloned as \u2068Shared lab (copy)\u2069, but saving the canvas in it was not confirmed. The clone holds either that canvas or the topology as it was last saved. Open it in another tab to see before you clone again: this page still has the canvas.",
      ]),
    );
    expect(deviceIdsOf(lab.stored(CLONE_ID).canvas_data)).toEqual(wasStored ? ["d-a", "d-b", "d-c"] : ["d-a", "d-b"]);
    expect(cloneQuestion()).toBeNull();
    expect(screen.getByTestId("path")).toHaveTextContent(`/topology/${TOPO_ID}`);
    expect(store().nodes.map((n) => n.id)).toContain("n-c");
  });

  it("a clone whose save was stored behind a lost answer opens, as one whose save was answered", async () => {
    signInAs("u-other");
    const lab = serve();
    await open();
    addDevice();
    lab.answer.put = async () => {
      lab.store(CLONE_ID, lab.sent.puts[0].canvas_data);
      return HttpResponse.error();
    };
    pressReserve();
    fireEvent.click(within(cloneQuestion()!).getByRole("button", { name: "Clone topology" }));
    await waitFor(() => expect(screen.getByTestId("path")).toHaveTextContent(CLONE_ID));
    expect(errors()).toEqual([]);
    expect(toastSuccess.mock.calls.map(([message]) => toastText(message))).toEqual([
      "Topology cloned as \u2068Shared lab (copy)\u2069, with this canvas. You can reserve it from here.",
    ]);
  });
});
