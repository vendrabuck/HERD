import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Routes, Route } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import type { DragEvent, ReactNode } from "react";

// Issue #2169: the live-edit palette, in the editor page with the real
// equipment browser, marks the devices the reservation's owner cannot see, and
// the one placement path refuses them, so a drop cannot get round the mark; nor
// can an AI proposal taken onto the canvas with Modify.

const { toastError, toastPlain } = vi.hoisted(() => ({ toastError: vi.fn(), toastPlain: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: Object.assign(toastPlain, {
    error: toastError,
    success: vi.fn(),
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

const rfProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: Record<string, unknown> & { children?: ReactNode }) => {
      rfProps.current = props;
      return <div data-testid="react-flow">{props.children}</div>;
    },
    Background: () => null,
    Controls: () => null,
    MiniMap: () => null,
  };
});

vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return { ...actual, hydrateCanvasNodes: (d: unknown) => Promise.resolve(d) };
});

// The generate dialog is stubbed: a test hands the page the proposal itself.
const aiDialogProps = vi.hoisted(() => ({ current: null as Record<string, unknown> | null }));
vi.mock("@/components/topology-editor/AIDialog", () => ({
  AIDialog: (props: Record<string, unknown>) => {
    aiDialogProps.current = props;
    return null;
  },
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { MemoryDataRouter } from "../dataRouter";
import { waitForCanvasReady } from "../canvasReady";
import { flushPending } from "../flushPending";
import { server } from "../mocks/server";

const TOPO_ID = "topo-1";
const RES_ID = "res-1";
const REASON = "\u2068alice\u2069 cannot see this device";

function device(id: string, name: string) {
  return {
    id,
    name,
    template_id: "t",
    template_name: "tpl",
    template_icon: null,
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    exclusive: true,
    field_data: {},
  };
}
// d-held is on the reservation but not on the canvas, and its owner no longer
// sees it.
const DEVICES = [device("d-seen", "fw-seen"), device("d-held", "fw-held"), device("d-hidden", "fw-hidden")];

const RESERVATION = {
  id: RES_ID,
  user_id: "owner-1",
  owner_name: "alice",
  device_ids: ["d-held"],
  topology_id: TOPO_ID,
  topology_type: "PHYSICAL",
  purpose: "a test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2099-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-06-01T00:00:00Z",
};
const EMPTY_CANVAS = { nodes: [], edges: [], selectedEdgeLayer: "L2" };

function page(items: unknown[]) {
  return HttpResponse.json({ items, total: items.length, skip: 0, limit: 500 });
}

type Answer = () => Response | Promise<Response>;
const judged: Answer = () => HttpResponse.json({ judged: true, device_ids: ["d-seen"] });

/** Opens the editor; returns the spy the access route calls. */
async function open(access: Answer, { live = true } = {}) {
  const asked = vi.fn();
  server.use(
    http.get("/api/inventory/devices", () => page(DEVICES)),
    http.get("/api/inventory/templates", () => page([])),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get(`/api/cabling/topologies/${TOPO_ID}`, () =>
      HttpResponse.json({
        id: TOPO_ID,
        name: "Parent",
        created_by: "owner-1",
        owner_name: "alice",
        created_at: "2026-05-01T00:00:00Z",
        updated_at: "2026-05-01T00:00:00Z",
        canvas_data: EMPTY_CANVAS,
      }),
    ),
    http.get(`/api/reservations/${RES_ID}/fork`, () =>
      HttpResponse.json({
        id: "fork-1",
        reservation_id: RES_ID,
        parent_topology_id: TOPO_ID,
        parent_version_id: null,
        status: "ACTIVE",
        canvas_data: EMPTY_CANVAS,
        created_at: "2026-06-01T00:00:00Z",
        updated_at: "2026-06-01T00:00:00Z",
        connections: [],
        versions: [],
        draft_restored_from_id: null,
      }),
    ),
    http.put(`/api/reservations/${RES_ID}/fork/canvas`, () => HttpResponse.json({ invalid_edges: [] })),
    http.get(`/api/reservations/${RES_ID}/owner-device-access`, () => {
      asked();
      return access();
    }),
    http.get(`/api/reservations/${RES_ID}`, () => HttpResponse.json(RESERVATION)),
  );
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter
        initialEntries={[`/topology/${TOPO_ID}${live ? `?reservationId=${RES_ID}` : ""}`]}
      >
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
  await waitForCanvasReady();
  await screen.findByText("fw-hidden");
  return asked;
}

const addButton = (name: string) => screen.getByRole("button", { name: `Add to canvas: ${name}` });
const onCanvas = () =>
  useTopologyStore
    .getState()
    .nodes.map((n) => (n.data as unknown as { device: { id: string } }).device.id);

function drop(id: string) {
  const dragged = JSON.stringify(DEVICES.find((d) => d.id === id));
  act(() => {
    (rfProps.current!.onDrop as (e: DragEvent) => void)({
      preventDefault: () => {},
      clientX: 10,
      clientY: 10,
      dataTransfer: {
        getData: (type: string) => (type === "application/herd-device" ? dragged : ""),
      },
    } as unknown as DragEvent);
  });
}

/** Hands the page an AI proposal of these devices, each joined to one element, and presses Modify. */
async function modifyProposal(...devices: { id: string; name: string }[]) {
  act(() => {
    (aiDialogProps.current!.onProposal as (r: unknown) => void)({
      purpose: "a proposal",
      devices: devices.map((d) => ({ role: d.id, device: d })),
      elements: [{ role: "seg", element_type: "vlan_segment", label: "VLAN A", attrs: {} }],
      edges: devices.map((d) => ({ source_role: d.id, target_role: "seg", layer: "L2" })),
      notes: "",
      file_summaries: [],
    });
  });
  fireEvent.click(await screen.findByRole("button", { name: "Modify" }));
}
/** The devices on the canvas, and how many lines it holds. */
const placed = () => {
  const { nodes, edges } = useTopologyStore.getState();
  return {
    devices: nodes
      .filter((n) => n.type === "deviceNode")
      .map((n) => (n.data as unknown as { device: { id: string } }).device.id),
    lines: edges.length,
  };
};
/** The text of the one error toast, whose body is a component until it is dismissed. */
function refusalText() {
  expect(toastError).toHaveBeenCalledTimes(1);
  const [body, options] = toastError.mock.calls[0];
  expect(options).toMatchObject({ className: "[overflow-wrap:anywhere]", duration: Infinity });
  const { container, unmount } = render(body({ id: "t" }));
  const text = container.querySelector("span span")!.textContent;
  unmount();
  return text;
}

function signIn(id: string, role: string) {
  useAuthStore.setState({ user: { id, role, username: id, email: `${id}@example.com` } as never });
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});
beforeEach(() => {
  toastError.mockClear();
  toastPlain.mockClear();
  signIn("admin-1", "admin");
});
afterEach(() => {
  useAuthStore.setState({ user: null });
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("live edit of another user's reservation (issue #2169)", () => {
  it.each(["admin", "superadmin"])(
    "marks for an %s exactly the devices the owner cannot see and the reservation does not hold",
    async (role) => {
      signIn("admin-1", role);
      await open(judged);
      await waitFor(() => expect(addButton("fw-hidden")).toHaveAttribute("aria-disabled", "true"));
      expect(addButton("fw-hidden")).toHaveAccessibleDescription(REASON);
      expect(addButton("fw-seen")).not.toHaveAttribute("aria-disabled");
      expect(addButton("fw-held")).not.toHaveAttribute("aria-disabled");
      expect(screen.queryByTestId("owner-access-notice")).toBeNull();
    },
  );

  it("refuses a drop of a marked device with the reason, and takes the others", async () => {
    await open(judged);
    await waitFor(() => expect(addButton("fw-hidden")).toHaveAttribute("aria-disabled", "true"));
    drop("d-hidden");
    expect(onCanvas()).toEqual([]);
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith(
      REASON,
      expect.objectContaining({ id: "owner-cannot-see", className: "[overflow-wrap:anywhere]" }),
    );
    drop("d-seen");
    drop("d-held");
    expect(onCanvas()).toEqual(["d-seen", "d-held"]);
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  const NO_ANSWER: [string, Answer, boolean][] = [
    ["the answer is loading", () => new Promise<Response>(() => {}), false],
    ["the read failed", () => HttpResponse.json({ detail: "no" }, { status: 503 }), true],
  ];
  it.each(NO_ANSWER)("while %s, takes every device, and shows the line only after a failure", async (_, access, failed) => {
    const asked = await open(access);
    await waitFor(() => expect(asked).toHaveBeenCalled());
    if (failed) {
      expect((await screen.findByTestId("owner-access-notice")).textContent).toBe(
        "Could not check which devices alice can see. The save checks it.",
      );
    } else {
      expect(screen.queryByTestId("owner-access-notice")).toBeNull();
    }
    expect(addButton("fw-hidden")).not.toHaveAttribute("aria-disabled");
    drop("d-hidden");
    expect(onCanvas()).toEqual(["d-hidden"]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("marks nothing when the owner is an admin", async () => {
    const asked = await open(() => HttpResponse.json({ judged: false }));
    await waitFor(() => expect(asked).toHaveBeenCalled());
    // Nothing shows before the answer either: wait until it was taken in.
    await flushPending();
    expect(screen.queryByTestId("owner-access-notice")).toBeNull();
    fireEvent.click(addButton("fw-hidden"));
    expect(onCanvas()).toEqual(["d-hidden"]);
  });

  it("Modify leaves a proposal's marked devices out, names them, and places the rest", async () => {
    await open(judged);
    await waitFor(() => expect(addButton("fw-hidden")).toHaveAttribute("aria-disabled", "true"));
    await modifyProposal(...DEVICES, device("d-hidden-2", "fw-hidden-2"));
    expect(placed()).toEqual({ devices: ["d-seen", "d-held"], lines: 2 });
    expect(refusalText()).toBe(
      "\u2068alice\u2069 cannot see these devices, so they were not placed: " +
        "\u2068fw-hidden\u2069, \u2068fw-hidden-2\u2069",
    );
    expect(toastPlain).toHaveBeenCalledWith("Proposal accepted for editing");
    expect(screen.queryByRole("button", { name: "Modify" })).toBeNull();
  });

  it("Modify places a proposal whose devices the owner can see, with no refusal", async () => {
    await open(judged);
    await waitFor(() => expect(addButton("fw-hidden")).toHaveAttribute("aria-disabled", "true"));
    await modifyProposal(DEVICES[0]);
    expect(placed()).toEqual({ devices: ["d-seen"], lines: 1 });
    expect(toastError).not.toHaveBeenCalled();
    expect(toastPlain).toHaveBeenCalledWith("Proposal accepted for editing");
  });

  it.each(NO_ANSWER)("Modify places every device of a proposal while %s", async (_, access) => {
    const asked = await open(access);
    await waitFor(() => expect(asked).toHaveBeenCalled());
    await flushPending();
    await modifyProposal(DEVICES[2]);
    expect(placed()).toEqual({ devices: ["d-hidden"], lines: 1 });
    expect(toastError).not.toHaveBeenCalled();
  });
});

describe("where nothing is judged for another owner (issue #2169)", () => {
  it.each([
    ["the owner's own live edit", "owner-1", "user", true],
    ["an admin's live edit of their own", "owner-1", "admin", true],
    ["an admin's plain topology editor", "admin-1", "admin", false],
  ])("%s asks nothing and marks nothing", async (_, id, role, live) => {
    signIn(id, role);
    const asked = await open(judged, { live });
    if (live) await screen.findByText(/^Editing reservation/);
    drop("d-hidden");
    expect(onCanvas()).toEqual(["d-hidden"]);
    expect(addButton("fw-seen")).not.toHaveAttribute("aria-disabled");
    expect(screen.queryByTestId("owner-access-notice")).toBeNull();
    expect(asked).not.toHaveBeenCalled();
  });
});
