import { delay, http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import type { Node } from "@xyflow/react";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// Issues #2398, #2399, #2400: a read that failed is never shown as "none" or as a
// wait. One row per read a screen shows; every row is driven through the real
// hooks and API client with its request late, lost, refused, answered by a server
// error, answered in another shape, refreshed in vain, and answered after the
// screen is gone.

vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), dismiss: vi.fn() }),
}));

// jsdom has no layout, so the canvas is a plain box; the editor around it is real.
vi.mock("@xyflow/react", async () => ({
  ...(await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react")),
  ReactFlow: () => <div data-testid="react-flow" />,
  Background: () => null,
  Controls: () => null,
  MiniMap: () => null,
}));

import { server } from "../mocks/server";
import { MemoryDataRouter } from "../dataRouter";
import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { useTopologyStore } from "@/stores/topologyStore";
import { AIApplyConfirmModal } from "@/components/reservations/AIApplyConfirmModal";
import { ActivitySection } from "@/components/reservations/ActivitySection";
import { CreateReservationModal } from "@/components/reservations/CreateReservationModal";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import { ReservationRoutesTab } from "@/components/reservations/ReservationRoutesTab";
import { ReservationWiringTab } from "@/components/reservations/ReservationWiringTab";
import { EquipmentBrowser } from "@/components/equipment-browser/EquipmentBrowser";
import { HistoryPanel } from "@/components/topology-editor/HistoryPanel";
import { RoutingPanel } from "@/components/topology-editor/RoutingPanel";
import { AppLayout } from "@/components/layout/AppLayout";
import { TemplateEditorPage } from "@/pages/TemplateEditorPage";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { DriversPage } from "@/pages/admin/DriversPage";
import { PurposeReviewPage } from "@/pages/admin/PurposeReviewPage";
import type { Reservation } from "@/types/reservation.types";
import type { DeviceNodeData } from "@/types/topology.types";

const DATES = { created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-02T00:00:00Z" };
const DEVICE_A = "dddddddd-0000-0000-0000-00000000000a";
const DEVICE_B = "dddddddd-0000-0000-0000-00000000000b";

const RESERVATION = {
  id: "res-1",
  user_id: "me-1",
  owner_name: "alice",
  status: "ACTIVE",
  topology_id: "topo-1",
  topology_type: "PHYSICAL",
  device_ids: [],
  dynamic_requests: [],
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2099-06-02T00:00:00Z",
  purpose: "lab work",
  purpose_category: "retired_category",
  ...DATES,
} as unknown as Reservation;

const ACCOUNT = {
  id: "me-1",
  email: "a@b.c",
  username: "alice",
  full_name: "Alice Admin",
  contact_email: null,
  phone: null,
  is_active: true,
  role: "admin",
  ...DATES,
};

const page = (items: object[]) => ({ items, total: items.length, skip: 0, limit: 500 });
const template = (name: string) => ({ id: `t-${name}`, name, sections: [], icon: null, ...DATES });
const device = (id: string) => ({
  id,
  name: `leaf-${id.slice(-1)}`,
  template_id: "t-Switch",
  template_name: "Switch",
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
  exclusive: true,
  field_data: {},
  ...DATES,
});
const job = (over: object = {}) => ({
  id: "job-1",
  device_id: DEVICE_A,
  version_id: "ver-1",
  scheduled_for: DATES.created_at,
  reservation_id: null,
  dry_run: true,
  status: "success",
  run_id: "run-1",
  error: null,
  created_by: "me-1",
  author_name: "ai",
  created_at: DATES.created_at,
  fired_at: DATES.created_at,
  ...over,
});

/** What each route answers unless the row under test says otherwise. */
const ANSWERS: Record<string, unknown> = {
  "GET /auth/me": ACCOUNT,
  "GET /ai/status": { enabled: true, recipe_authoring: true },
  "GET /inventory/apply-jobs/job-1": job(),
  "GET /execution/runs/run-1/commands": [
    { id: "c1", run_id: "run-1", seq: 1, command: "vlan 200", response: "", exit_status: "ok" },
  ],
  "GET /reservations/purpose-categories": { categories: ["qa_regression"] },
  "GET /reservations/res-1": RESERVATION,
  "GET /reservations/res-1/fork": { id: "fork-1", versions: [] },
  "GET /reservations/res-1/activity": {
    reservation_id: "res-1",
    measured: true,
    since: DATES.created_at,
    reserved_device_hours: 6,
    active_device_hours: 2,
    devices: [],
  },
  "GET /reservations/res-1/wiring-status": null,
  "GET /reservations/admin/purpose-review": {
    ...page([
      {
        reservation_id: "res-1",
        user_id: "me-1",
        purpose: "lab work",
        purpose_category: null,
        purpose_suggestion: { top_category: "training", distribution: [], rationale: "" },
        status: "COMPLETED",
        start_time: DATES.created_at,
        end_time: DATES.updated_at,
        device_count: 1,
      },
    ]),
  },
  "GET /auth/users": page([ACCOUNT]),
  "GET /inventory/templates device": page([template("Switch")]),
  "GET /inventory/templates dynamic": page([template("Ubuntu VM")]),
  "GET /inventory/devices": page([device(DEVICE_A)]),
  "POST /inventory/devices/batch": { items: [device(DEVICE_A), device(DEVICE_B)] },
  [`GET /inventory/devices/${DEVICE_A}/config-versions`]: page([{ id: "ver-1", version_number: 1, ...DATES }]),
  "GET /inventory/drivers": page([]),
  "POST /cabling/pathfind/batch": {
    results: [
      {
        source_device_id: DEVICE_A,
        target_device_id: DEVICE_B,
        reachable: true,
        hop_count: 1,
        paths: [[{ device_id: DEVICE_A }, { device_id: DEVICE_B }]],
      },
    ],
  },
  "GET /cabling/topologies/topo-1": {
    id: "topo-1",
    name: "Lab",
    created_by: "me-1",
    owner_name: "alice",
    modified_by: null,
    revision: 1,
    canvas_data: {
      nodes: [DEVICE_A, DEVICE_B].map((id, i) => ({
        id: `n${i}`,
        type: "deviceNode",
        position: { x: 0, y: 0 },
        data: { device: device(id), label: id, topologyType: "PHYSICAL" },
      })),
      edges: [{ id: "e1", source: "n0", target: "n1", type: "layerEdge", data: { layer: "L2" } }],
      selectedEdgeLayer: "L2",
    },
    ...DATES,
  },
  "GET /cabling/topologies/topo-1/versions": page([
    { id: "v1", topology_id: "topo-1", version_number: 7, description: null, created_by: "me-1", ...DATES },
  ]),
  "GET /user-profile/preferences": { user_id: "me-1", saved_filters: {}, page_sizes: {}, extras: {}, updated_at: "" },
  "GET /notifications/unread-count": { count: 0 },
};

type Answer = () => Response | Promise<Response>;
/** What happened to the read, its answer, and what the screen then says. */
type Case = [string, Answer, string];
type OptionsCase = [string, Answer, string[]];
/** The row's own route while a test holds it; every other route answers from ANSWERS. */
let instead: { route: string; answer: Answer } | null;
let asked: string[];

function routeOf(request: Request): string {
  const url = new URL(request.url);
  const type = url.searchParams.get("template_type");
  return `${request.method} ${url.pathname.replace(/^\/api/, "")}${type ? ` ${type}` : ""}`;
}

const NODE = {
  id: "n1",
  type: "deviceNode",
  position: { x: 0, y: 0 },
  data: { device: { id: DEVICE_A, name: "core", connection_type: "Layer 3 Switch" }, label: "core", topologyType: "PHYSICAL" },
} as unknown as Node<DeviceNodeData>;

const PENDING = { job_id: "job-1", version_id: "ver-1", device_id: DEVICE_A, dry_run: true, scheduled_for: DATES.created_at };
const nothing = () => {};
const EDITOR = (
  <Routes>
    <Route path="/topology/:id" element={<TopologyEditorPage />} />
  </Routes>
);

interface Row {
  read: string;
  route: string;
  /** What `LoadError` calls it. */
  what: string;
  screen: () => ReactElement;
  /** The address it is opened at, where the screen reads one. */
  path?: string;
  /** On screen once the read has answered. */
  shown: () => void;
  /** What only an answer may say: never while the read is out, nor after it failed. */
  claims: RegExp;
  /** An answer the screen cannot use. */
  misshapen: unknown;
}

const option = (name: string) => () =>
  expect(screen.getAllByRole("option", { name }).length).toBeGreaterThan(0);

const ROWS: Row[] = [
  {
    read: "the dry-run job of the AI review",
    route: "GET /inventory/apply-jobs/job-1",
    what: "the dry-run job",
    screen: () => <AIApplyConfirmModal pendingApply={PENDING} planText="plan" onClose={nothing} />,
    shown: () => expect(screen.getByText("Dry-run succeeded.")).toBeInTheDocument(),
    claims: /Waiting for dry-run|No run yet|No commands recorded|Dry-run succeeded/,
    misshapen: {},
  },
  {
    read: "the commands of the AI review's run",
    route: "GET /execution/runs/run-1/commands",
    what: "the captured commands",
    screen: () => <AIApplyConfirmModal pendingApply={PENDING} planText="plan" onClose={nothing} />,
    shown: () => expect(screen.getByText("vlan 200")).toBeInTheDocument(),
    claims: /No run yet|No commands recorded/,
    misshapen: { commands: [] },
  },
  {
    read: "the categories of the reservation dialog",
    route: "GET /reservations/purpose-categories",
    what: "the purpose categories",
    screen: () => <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} />,
    shown: option("QA and regression"),
    claims: /No categories/,
    misshapen: { items: [] },
  },
  {
    read: "the AI status in the reservation dialog",
    route: "GET /ai/status",
    what: "the AI status",
    screen: () => <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} />,
    shown: () => expect(screen.getByRole("button", { name: "AI Assistant" })).toBeInTheDocument(),
    claims: /AI is not/,
    misshapen: "on",
  },
  {
    read: "the activity of a reservation",
    route: "GET /reservations/res-1/activity",
    what: "activity",
    screen: () => <ActivitySection reservation={RESERVATION} canView deviceLabel={(id) => id} />,
    shown: () => expect(screen.getByText(/2 of 6 device-hours/)).toBeInTheDocument(),
    claims: /Not measured|device-hours had/,
    misshapen: { unexpected: true },
  },
  {
    read: "the categories of the purpose review",
    route: "GET /reservations/purpose-categories",
    what: "the purpose categories",
    screen: () => <PurposeReviewPage />,
    shown: option("QA and regression"),
    claims: /No categories/,
    misshapen: { items: [] },
  },
  {
    read: "the template filter of the equipment browser",
    route: "GET /inventory/templates device",
    what: "templates",
    screen: () => <EquipmentBrowser />,
    shown: option("Switch"),
    claims: /No templates/,
    misshapen: { unexpected: true },
  },
  {
    read: "the dynamic templates of the equipment browser",
    route: "GET /inventory/templates dynamic",
    what: "dynamic templates",
    screen: () => <EquipmentBrowser />,
    shown: () => expect(screen.getByRole("button", { name: /Dynamic templates \(1\)/ })).toBeInTheDocument(),
    claims: /Dynamic templates \(/,
    misshapen: { unexpected: true },
  },
  {
    read: "the devices of the equipment browser",
    route: "GET /inventory/devices",
    what: "devices",
    screen: () => <EquipmentBrowser />,
    shown: () => expect(screen.getByText("leaf-a")).toBeInTheDocument(),
    claims: /No devices/,
    misshapen: { unexpected: true },
  },
  {
    read: "the dynamic templates of a new reservation",
    route: "GET /inventory/templates dynamic",
    what: "dynamic templates",
    screen: () => <CreateReservationModal open deviceIds={[]} onClose={nothing} />,
    shown: () => expect(screen.getByRole("button", { name: "Add dynamic instance" })).toBeEnabled(),
    claims: /No dynamic templates available/,
    misshapen: { unexpected: true },
  },
  {
    read: "the categories of a new reservation",
    route: "GET /reservations/purpose-categories",
    what: "the purpose categories",
    screen: () => <CreateReservationModal open deviceIds={[]} onClose={nothing} />,
    shown: option("QA and regression"),
    claims: /No categories/,
    misshapen: { items: [] },
  },
  {
    read: "the config versions of the routing panel",
    route: `GET /inventory/devices/${DEVICE_A}/config-versions`,
    what: "this switch's config versions",
    screen: () => <RoutingPanel node={NODE} problems={[]} />,
    shown: () => expect(screen.getByRole("button", { name: "Import from device config" })).toBeEnabled(),
    claims: /This switch has no config version/,
    misshapen: { versions: [] },
  },
  {
    read: "the versions of a topology",
    route: "GET /cabling/topologies/topo-1/versions",
    what: "versions",
    screen: () => <HistoryPanel topologyId="topo-1" onClose={nothing} onPreview={nothing} onRestore={nothing} onCompare={nothing} />,
    shown: () => expect(screen.getByText("v7")).toBeInTheDocument(),
    claims: /No versions yet/,
    misshapen: { unexpected: true },
  },
  {
    read: "the routes of a reservation",
    route: "POST /cabling/pathfind/batch",
    what: "routes",
    screen: () => <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} />,
    shown: () => expect(screen.getByText(/1 hop/)).toBeInTheDocument(),
    claims: /No physical routes/,
    misshapen: { unexpected: true },
  },
  {
    read: "the wiring rows of a reservation",
    route: "GET /reservations/res-1/wiring-status",
    what: "wiring status",
    screen: () => <ReservationWiringTab reservation={RESERVATION} statusLive />,
    shown: () => expect(screen.getByText(/No per-connection wiring/)).toBeInTheDocument(),
    claims: /No per-connection wiring/,
    misshapen: {},
  },
  {
    read: "the newest saved wiring of a reservation",
    route: "GET /reservations/res-1/fork",
    what: "the newest saved wiring",
    screen: () => <ReservationWiringTab reservation={RESERVATION} statusLive />,
    shown: () => expect(screen.getByText(/No per-connection wiring/)).toBeInTheDocument(),
    claims: /Applied fork version: \d/,
    misshapen: { unexpected: true },
  },
  {
    read: "the AI status of the drivers page",
    route: "GET /ai/status",
    what: "the AI status",
    screen: () => <DriversPage />,
    shown: () => expect(screen.getByRole("button", { name: "Draft with AI" })).toBeInTheDocument(),
    claims: /AI is not/,
    misshapen: "on",
  },
  {
    read: "the AI status of the template editor",
    route: "GET /ai/status",
    what: "the AI status",
    screen: () => (
      <Routes>
        <Route path="/templates/new" element={<TemplateEditorPage />} />
      </Routes>
    ),
    path: "/templates/new",
    shown: () => expect(screen.getByRole("button", { name: "Suggest with AI" })).toBeInTheDocument(),
    claims: /AI is not/,
    misshapen: "on",
  },
  {
    read: "the AI status of the topology editor",
    route: "GET /ai/status",
    what: "the AI status",
    screen: () => EDITOR,
    path: "/topology/topo-1",
    shown: () => expect(screen.getByRole("button", { name: "Use AI" })).toBeInTheDocument(),
    claims: /AI is not/,
    misshapen: "on",
  },
  {
    read: "the path check of the topology editor",
    route: "POST /cabling/pathfind/batch",
    what: "the path check of the connections",
    screen: () => EDITOR,
    path: "/topology/topo-1",
    shown: () => expect(useTopologyStore.getState().edges[0]?.data?.pathValid).toBe(true),
    claims: /no physical path/,
    misshapen: { unexpected: true },
  },
  {
    read: "the signed-in account",
    route: "GET /auth/me",
    what: "your account",
    screen: () => (
      <Routes>
        <Route element={<AppLayout />}>
          <Route path="*" element={<div>page content</div>} />
        </Route>
      </Routes>
    ),
    shown: () => expect(screen.getByRole("button", { name: "Administration" })).toBeInTheDocument(),
    claims: /Alice Admin/,
    misshapen: { ok: true },
  },
];

function mount(row: Row): QueryClient & { leave: () => void } {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  const { unmount } = render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[row.path ?? "/"]}>{row.screen()}</MemoryDataRouter>
    </QueryClientProvider>,
  );
  return Object.assign(client, { leave: unmount });
}

const bodyText = () => document.body.textContent ?? "";
/** The strips that speak of the row's read; another read of the same screen has its own. */
const strips = (role: "alert" | "status", what: string) =>
  screen.queryAllByRole(role).filter((strip) => strip.textContent?.includes(` ${what}. `));
const refused = (status: number, detail: string): Answer => () => HttpResponse.json({ detail }, { status });

const WIRING = { reservation_id: "res-1", last_applied_fork_version: null, frozen: false, connections: [] };

beforeEach(() => {
  instead = null;
  asked = [];
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
  useAuthStore.setState({ user: ACCOUNT, isAuthenticated: true, accessToken: "t", refreshToken: "r" });
  server.use(
    http.all("*/api/*", ({ request }) => {
      const route = routeOf(request);
      asked.push(route);
      if (instead?.route === route) return instead.answer();
      const answer = route.includes("wiring") ? WIRING : ANSWERS[route];
      return answer === undefined
        ? HttpResponse.json({ detail: `no answer for ${route}` }, { status: 404 })
        : HttpResponse.json(answer as object);
    }),
  );
});

afterEach(() => {
  // No read, and no Retry, names a thing that is not there.
  expect(asked.filter((route) => /\/(null|undefined)(\/|$)/.test(route))).toEqual([]);
});

const FAILURES: Case[] = [
  ["lost", () => HttpResponse.error(), "The server did not answer."],
  ["refused with a 403", refused(403, "not for you"), "not for you"],
  ["refused with a 404", refused(404, "no such thing"), "no such thing"],
  ["answered by a 503", refused(503, "restarting"), "restarting"],
  ["answered by a bare 502", () => new HttpResponse(null, { status: 502 }), "The server answered with HTTP 502."],
  [
    "answered with a page of HTML",
    () => new HttpResponse("<html></html>", { headers: { "Content-Type": "text/html" } }),
    "The server's answer could not be read.",
  ],
];

describe.each(ROWS)("$read", (row) => {
  it("answered: shown, and nothing says it failed", async () => {
    mount(row);
    await waitFor(row.shown);
    expect(strips("alert", row.what)).toEqual([]);
    expect(strips("status", row.what)).toEqual([]);
  });

  it("late: neither absent nor failed is said while it is out", async () => {
    let answer = nothing;
    instead = { route: row.route, answer: () => new Promise((r) => (answer = () => r(HttpResponse.json(route(row)) as Response))) };
    mount(row);
    await waitFor(() => expect(asked).toContain(row.route));
    await act(() => delay(20));
    expect(bodyText()).not.toMatch(row.claims);
    expect(strips("alert", row.what)).toEqual([]);
    await act(async () => answer());
    await waitFor(row.shown);
  });

  it.each(FAILURES)("%s: said with its reason, never as absent, and Retry brings it", async (_how, answer, reason) => {
    instead = { route: row.route, answer };
    mount(row);
    await waitFor(() => expect(strips("alert", row.what)).toHaveLength(1));
    expect(strips("alert", row.what)[0]).toHaveTextContent(`Could not load ${row.what}. ${reason}`);
    expect(bodyText()).not.toMatch(row.claims);
    instead = null;
    fireEvent.click(screen.getByRole("button", { name: `Retry loading ${row.what}` }));
    await waitFor(row.shown);
    await waitFor(() => expect(strips("alert", row.what)).toEqual([]));
  });

  it("answered in another shape: a failed read", async () => {
    instead = { route: row.route, answer: () => HttpResponse.json(row.misshapen as object) };
    mount(row);
    await waitFor(() => expect(strips("alert", row.what)).toHaveLength(1));
    expect(strips("alert", row.what)[0]).toHaveTextContent("The server's answer could not be read.");
    expect(bodyText()).not.toMatch(row.claims);
    instead = null;
    fireEvent.click(screen.getByRole("button", { name: `Retry loading ${row.what}` }));
    await waitFor(row.shown);
  });

  it("a refresh that fails keeps what was read and says it is not new; the next good one clears that", async () => {
    const client = mount(row);
    await waitFor(row.shown);
    instead = { route: row.route, answer: refused(503, "restarting") };
    await act(() => client.refetchQueries({ type: "active" }));
    await waitFor(() => expect(strips("status", row.what)).toHaveLength(1));
    expect(strips("status", row.what)[0]).toHaveTextContent(`Could not refresh ${row.what}. restarting`);
    row.shown();
    expect(strips("alert", row.what)).toEqual([]);
    instead = null;
    fireEvent.click(screen.getByRole("button", { name: `Retry loading ${row.what}` }));
    await waitFor(() => expect(strips("status", row.what)).toEqual([]));
    row.shown();
  });

  it("answered after the screen is gone: nothing is drawn and nothing throws", async () => {
    let answer = nothing;
    instead = { route: row.route, answer: () => new Promise((r) => (answer = () => r(HttpResponse.error() as Response))) };
    const errors = vi.spyOn(console, "error").mockImplementation(nothing);
    const { leave } = mount(row);
    await waitFor(() => expect(asked).toContain(row.route));
    await act(() => delay(20));
    leave();
    await act(async () => answer());
    await act(() => delay(20));
    expect(bodyText()).toBe("");
    expect(errors).not.toHaveBeenCalled();
    errors.mockRestore();
  });
});

/** The row's own good answer. */
function route(row: Row): object {
  return (row.route.includes("wiring") ? WIRING : ANSWERS[row.route]) as object;
}

// The dialog opens on the row the person clicked, so its own read that failed is a
// refresh of what is on screen, also when it never answered.
describe("the reservation behind the dialog", () => {
  const LIVE = "GET /reservations/res-1";
  const dialog = () => <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} />;
  const row = { screen: dialog } as Row;
  // An admin's by-id read falls back to the admin lookup on a 404; an owner's does not.
  beforeEach(() => useAuthStore.setState({ user: { ...ACCOUNT, role: "user" } }));

  it.each([
    ...FAILURES,
    ["answered with another reservation", () => HttpResponse.json({ ...RESERVATION, id: "res-9" }), "The server's answer could not be read."] as Case,
  ])("%s: the clicked row stays and is said not to be new; Retry clears that", async (_how, answer, reason) => {
    instead = { route: LIVE, answer };
    mount(row);
    await waitFor(() => expect(strips("status", "this reservation")).toHaveLength(1));
    expect(strips("status", "this reservation")[0]).toHaveTextContent(`Could not refresh this reservation. ${reason}`);
    expect(screen.getByText("lab work")).toBeInTheDocument();
    instead = null;
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this reservation" }));
    await waitFor(() => expect(strips("status", "this reservation")).toEqual([]));
  });

  it("a new attempt that is out does not take the notice away", async () => {
    instead = { route: LIVE, answer: refused(503, "restarting") };
    mount(row);
    await waitFor(() => expect(strips("status", "this reservation")).toHaveLength(1));
    instead = { route: LIVE, answer: () => new Promise(() => {}) };
    asked = [];
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this reservation" }));
    await waitFor(() => expect(asked).toContain(LIVE));
    await act(() => delay(20));
    expect(strips("status", "this reservation")[0]).toHaveTextContent("restarting");
  });

  it("while it is out, nothing says it failed", async () => {
    instead = { route: LIVE, answer: () => new Promise(() => {}) };
    mount(row);
    await waitFor(() => expect(asked).toContain(LIVE));
    await act(() => delay(20));
    expect(strips("status", "this reservation")).toEqual([]);
  });
});

describe("a stored category (issue #2399)", () => {
  const CATEGORIES = "GET /reservations/purpose-categories";
  const cases: OptionsCase[] = [
    ["the list is out", () => new Promise<Response>(() => {}), ["Retired Category", "Loading choices..."]],
    ["the list could not be read", refused(503, "restarting"), ["Retired Category", "Choices could not be loaded"]],
    ["the list no longer holds it", () => HttpResponse.json({ categories: ["training"] }), ["Training", "Retired Category"]],
    ["the list holds it", () => HttpResponse.json({ categories: ["retired_category"] }), ["Retired Category"]],
    ["the list is empty", () => HttpResponse.json({ categories: [] }), ["Retired Category"]],
  ];
  it.each(cases)("reads as what it is when %s", async (_when, answer, options) => {
    instead = { route: CATEGORIES, answer };
    mount({ screen: () => <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} /> } as Row);
    const select = await screen.findByRole("combobox", { name: "Purpose category" });
    await waitFor(() =>
      expect([...select.querySelectorAll("option")].map((o) => o.textContent)).toEqual(["Unclassified", ...options]),
    );
    expect(select).toHaveValue("retired_category");
  });

  it("only who may change the category is told that the list failed", async () => {
    useAuthStore.setState({ user: { ...ACCOUNT, id: "someone", role: "user" } });
    instead = { route: CATEGORIES, answer: refused(503, "restarting") };
    mount({ screen: () => <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} /> } as Row);
    await waitFor(() => expect(asked).toContain(CATEGORIES));
    await act(() => delay(20));
    expect(screen.getByText("Retired Category")).toBeInTheDocument();
    expect(strips("alert", "the purpose categories")).toEqual([]);
  });

  it("only the owner, who alone gets the assistant, is told that the AI status failed", async () => {
    useAuthStore.setState({ user: { ...ACCOUNT, id: "someone" } });
    instead = { route: "GET /ai/status", answer: refused(503, "restarting") };
    mount({ screen: () => <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} /> } as Row);
    await waitFor(() => expect(asked).toContain("GET /ai/status"));
    await act(() => delay(20));
    expect(strips("alert", "the AI status")).toEqual([]);
  });
});

describe("a dynamic template the canvas brought into a new reservation (issue #2399)", () => {
  const cases: Case[] = [
    ["the list is out", () => new Promise<Response>(() => {}), "Loading name"],
    ["the list could not be read", refused(503, "restarting"), "Unknown template"],
    ["the list lacks it", () => HttpResponse.json(page([template("Ubuntu VM")])), "Unknown template"],
  ];
  it.each(cases)("is never shown as another one when %s", async (_when, answer, text) => {
    instead = { route: "GET /inventory/templates dynamic", answer };
    mount({
      screen: () => (
        <CreateReservationModal open deviceIds={[]} initialDynamicEntries={[{ templateId: "gone", count: 1 }]} onClose={nothing} />
      ),
    } as Row);
    await waitFor(() => expect(asked).toContain("GET /inventory/templates dynamic"));
    const select = screen.getByRole("combobox", { name: "Dynamic template 1" });
    await waitFor(() => expect(select.querySelector("option:checked")).toHaveTextContent(text));
    await act(() => delay(20));
    expect(select).toHaveValue("gone");
    expect(select.querySelector("option:checked")).toHaveTextContent(text);
    expect(screen.queryAllByText("Loading dynamic templates...")).toHaveLength(text === "Loading name" ? 1 : 0);
  });

  it("is offered once when the list holds it", async () => {
    mount({
      screen: () => (
        <CreateReservationModal open deviceIds={[]} initialDynamicEntries={[{ templateId: "t-Ubuntu VM", count: 1 }]} onClose={nothing} />
      ),
    } as Row);
    const select = screen.getByRole("combobox", { name: "Dynamic template 1" });
    await waitFor(() =>
      expect([...select.querySelectorAll("option")].map((o) => o.textContent)).toEqual(["Ubuntu VM"]),
    );
  });
});

describe("routes that were read and are none", () => {
  it("a refresh that fails says so beside the empty text", async () => {
    const PATHS = "POST /cabling/pathfind/batch";
    instead = { route: PATHS, answer: () => HttpResponse.json({ results: [] }) };
    const client = mount({ screen: () => <ReservationRoutesTab deviceIds={[DEVICE_A, DEVICE_B]} /> } as Row);
    expect(await screen.findByText(/No physical routes/)).toBeInTheDocument();
    instead = { route: PATHS, answer: refused(503, "restarting") };
    await act(() => client.refetchQueries({ type: "active" }));
    await waitFor(() => expect(strips("status", "routes")).toHaveLength(1));
    expect(screen.getByText(/No physical routes/)).toBeInTheDocument();
  });
});

describe("a fork that cannot be read because its wiring was refused", () => {
  it("is explained by the refusal alone", async () => {
    const refusal = { reason: "other", retrying: false, ports: [], other_ports: 0, refused_at: DATES.created_at };
    instead = { route: "GET /reservations/res-1/fork", answer: refused(503, "refused") };
    mount({
      screen: () => <ReservationWiringTab reservation={{ ...RESERVATION, wiring_refusal: refusal } as Reservation} statusLive />,
    } as Row);
    expect(await screen.findByTestId("wiring-refusal-notice")).toBeInTheDocument();
    await waitFor(() => expect(asked).toContain("GET /reservations/res-1/fork"));
    await act(() => delay(20));
    expect(strips("alert", "the newest saved wiring")).toEqual([]);
  });
});

describe("the purpose review's rows", () => {
  const cases: Case[] = [
    ["is out", () => new Promise<Response>(() => {}), "Loading choices..."],
    ["could not be read", refused(503, "restarting"), "Choices could not be loaded"],
  ];
  it.each(cases)("say so in Accept as... when the category list %s", async (_how, answer, text) => {
    instead = { route: "GET /reservations/purpose-categories", answer };
    mount({ screen: () => <PurposeReviewPage /> } as Row);
    const select = await screen.findByRole("combobox", { name: "Accept a different category" });
    await waitFor(() =>
      expect([...select.querySelectorAll("option")].map((o) => o.textContent)).toEqual(["Accept as...", text]),
    );
    expect(select.querySelectorAll("option")[1]).toBeDisabled();
  });
});

describe("the routing panel's Import (issue #2399)", () => {
  const cases: Case[] = [
    ["is out", () => new Promise<Response>(() => {}), "Checking whether this switch has a config version"],
    ["could not be read", refused(503, "restarting"), "HERD could not read this switch's config versions"],
    ["is empty", () => HttpResponse.json(page([])), "This switch has no config version to import routes from"],
  ];
  it.each(cases)("is disabled with the true reason when the list %s", async (_how, answer, reason) => {
    instead = { route: `GET /inventory/devices/${DEVICE_A}/config-versions`, answer };
    mount({ screen: () => <RoutingPanel node={NODE} problems={[]} /> } as Row);
    const button = screen.getByRole("button", { name: "Import from device config" });
    await waitFor(() => expect(button).toHaveAttribute("title", reason));
    expect(button).toBeDisabled();
  });
});

describe("the equipment browser's device list", () => {
  it("holds a failure only for the filter it was a failure of", async () => {
    instead = { route: "GET /inventory/devices", answer: refused(503, "restarting") };
    mount({ screen: () => <EquipmentBrowser /> } as Row);
    await waitFor(() => expect(strips("alert", "devices")).toHaveLength(1));
    instead = { route: "GET /inventory/devices", answer: () => new Promise(() => {}) };
    fireEvent.change(screen.getByLabelText("Topology type filter"), { target: { value: "CLOUD" } });
    expect(await screen.findByText("Loading devices...")).toBeInTheDocument();
    expect(strips("alert", "devices")).toEqual([]);
  });
});

describe("the signed-in account (issue #2400)", () => {
  const ME = "GET /auth/me";
  /** A page with a button only an admin gets, as every page asks for the role. */
  function AdminButton() {
    const role = useAuthStore((s) => s.user?.role);
    return role === "admin" ? <button>Delete everything</button> : <p>page content</p>;
  }
  function open(retry: number | false) {
    useAuthStore.setState({ user: null });
    const client = createQueryClient({ defaultOptions: { queries: { retry, retryDelay: 1 } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={["/inventory"]}>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="*" element={<AdminButton />} />
            </Route>
          </Routes>
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    return client;
  }

  it("one lost request is asked again like any other read, and nothing is said", async () => {
    let lost = 0;
    instead = { route: ME, answer: () => (lost++ === 0 ? HttpResponse.error() : HttpResponse.json(ACCOUNT)) };
    open(1);
    expect(await screen.findByRole("button", { name: "Administration" })).toBeInTheDocument();
    expect(asked.filter((route) => route === ME)).toHaveLength(2);
    expect(strips("alert", "your account")).toEqual([]);
  });

  it("Retry brings the name, the menu, and the page's admin buttons without a reload; its focus and strip stay while it runs", async () => {
    instead = { route: ME, answer: refused(503, "auth is restarting") };
    open(false);
    await waitFor(() => expect(strips("alert", "your account")).toHaveLength(1));
    const strip = strips("alert", "your account")[0];
    expect(screen.getByText("page content")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Administration" })).not.toBeInTheDocument();

    let answer = nothing;
    instead = { route: ME, answer: () => new Promise((r) => (answer = () => r(HttpResponse.json(ACCOUNT) as Response))) };
    const retry = screen.getByRole("button", { name: "Retry loading your account" });
    retry.focus();
    fireEvent.click(retry);
    await waitFor(() => expect(retry).toHaveTextContent("Retrying..."));
    expect(strips("alert", "your account")[0]).toBe(strip);
    expect(retry).toHaveFocus();

    await waitFor(() => expect(asked.filter((route) => route === ME)).toHaveLength(2));
    await act(async () => answer());
    expect(await screen.findByRole("button", { name: "Delete everything" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Administration" })).toBeInTheDocument();
    expect(screen.getByText("Alice Admin")).toBeInTheDocument();
    expect(strips("alert", "your account")).toEqual([]);
  });

  it("a refresh that fails takes no right away", async () => {
    const client = open(false);
    await screen.findByRole("button", { name: "Delete everything" });
    instead = { route: ME, answer: refused(503, "auth is restarting") };
    await act(() => client.refetchQueries({ queryKey: ["currentUser"] }));
    await waitFor(() => expect(strips("status", "your account")).toHaveLength(1));
    expect(screen.getByRole("button", { name: "Delete everything" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Administration" })).toBeInTheDocument();
  });
});

describe("a read that failed and is asked for no more", () => {
  it("the path check: with the last connection removed, nothing is said to have failed", async () => {
    const what = "the path check of the connections";
    instead = { route: "POST /cabling/pathfind/batch", answer: refused(503, "restarting") };
    mount({ screen: () => EDITOR, path: "/topology/topo-1" } as Row);
    await waitFor(() => expect(strips("alert", what)).toHaveLength(1));
    act(() => useTopologyStore.setState({ edges: [] }));
    await waitFor(() => expect(strips("alert", what)).toEqual([]));
  });

  it("the path check: while the connections that are left are asked about, the strip stays; their answer ends it", async () => {
    const what = "the path check of the connections";
    const PATHS = "POST /cabling/pathfind/batch";
    instead = { route: PATHS, answer: refused(503, "restarting") };
    mount({ screen: () => EDITOR, path: "/topology/topo-1" } as Row);
    await waitFor(() => expect(strips("alert", what)).toHaveLength(1));
    const strip = strips("alert", what)[0];
    let answer = nothing;
    instead = {
      route: PATHS,
      answer: () => new Promise((r) => (answer = () => r(HttpResponse.json(ANSWERS[PATHS] as object) as Response))),
    };
    asked = [];
    const [edge] = useTopologyStore.getState().edges;
    act(() => useTopologyStore.setState({ edges: [{ ...edge, source: edge.target, target: edge.source }] }));
    await waitFor(() => expect(asked).toContain(PATHS));
    await act(() => delay(20));
    expect(strips("alert", what)[0]).toBe(strip);
    await act(async () => answer());
    await waitFor(() => expect(strips("alert", what)).toEqual([]));
  });

  it("the newest saved wiring: once the reservation has ended, it is no failure any more", async () => {
    const what = "the newest saved wiring";
    instead = { route: "GET /reservations/res-1/fork", answer: refused(503, "restarting") };
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const tab = (status: string) => (
      <QueryClientProvider client={client}>
        <ReservationWiringTab reservation={{ ...RESERVATION, status } as Reservation} statusLive />
      </QueryClientProvider>
    );
    const { rerender } = render(tab("ACTIVE"));
    await waitFor(() => expect(strips("alert", what)).toHaveLength(1));
    rerender(tab("COMPLETED"));
    await waitFor(() => expect(strips("alert", what)).toEqual([]));
  });
});

// A screen that stays mounted while the person goes on to another thing: the failure of the
// one before is not said of the one that is still being read.
describe("a failure is not carried over to the next thing", () => {
  const second = { ...RESERVATION, id: "res-2" } as Reservation;
  const node = (id: string) => ({ ...NODE, id: `n-${id}`, data: { ...NODE.data, device: { ...NODE.data.device, id } } }) as Node<DeviceNodeData>;
  const cases: [string, string, string, "alert" | "status", ReactElement, ReactElement][] = [
    [
      "the activity",
      "GET /reservations/res-1/activity",
      "activity",
      "alert",
      <ActivitySection reservation={RESERVATION} canView deviceLabel={(id) => id} />,
      <ActivitySection reservation={second} canView deviceLabel={(id) => id} />,
    ],
    [
      "the newest saved wiring",
      "GET /reservations/res-1/fork",
      "the newest saved wiring",
      "alert",
      <ReservationWiringTab reservation={RESERVATION} statusLive />,
      <ReservationWiringTab reservation={second} statusLive />,
    ],
    [
      "the reservation behind the dialog",
      "GET /reservations/res-1",
      "this reservation",
      "status",
      <ReservationDetailModal reservation={RESERVATION} deviceNames={new Map()} onClose={nothing} />,
      <ReservationDetailModal reservation={second} deviceNames={new Map()} onClose={nothing} />,
    ],
    [
      "the config versions",
      `GET /inventory/devices/${DEVICE_A}/config-versions`,
      "this switch's config versions",
      "alert",
      <RoutingPanel node={node(DEVICE_A)} problems={[]} />,
      <RoutingPanel node={node(DEVICE_B)} problems={[]} />,
    ],
  ];
  it.each(cases)("%s", async (_which, failing, what, role, first, next) => {
    useAuthStore.setState({ user: { ...ACCOUNT, role: "user" } });
    const nextRoute = failing.replace("res-1", "res-2").replace(DEVICE_A, DEVICE_B);
    server.use(
      http.all("*/api/*", ({ request }) => {
        const route = routeOf(request);
        asked.push(route);
        if (route === failing) return HttpResponse.json({ detail: "restarting" }, { status: 503 });
        if (route === nextRoute) return new Promise<Response>(() => {});
        const answer = route.includes("wiring") ? WIRING : ANSWERS[route];
        return HttpResponse.json((answer ?? {}) as object);
      }),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const on = (screen: ReactElement) => (
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={["/"]}>{screen}</MemoryDataRouter>
      </QueryClientProvider>
    );
    const { rerender } = render(on(first));
    await waitFor(() => expect(strips(role, what)).toHaveLength(1));
    rerender(on(next));
    await waitFor(() => expect(asked).toContain(nextRoute));
    await act(() => delay(20));
    expect(strips(role, what)).toEqual([]);
  });

  it("the equipment browser's search", async () => {
    instead = { route: "GET /inventory/devices", answer: refused(503, "restarting") };
    mount({ screen: () => <EquipmentBrowser /> } as Row);
    await waitFor(() => expect(strips("alert", "devices")).toHaveLength(1));
    instead = { route: "GET /inventory/devices", answer: () => new Promise(() => {}) };
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "leaf" } });
    expect(await screen.findByText("Loading devices...")).toBeInTheDocument();
    expect(strips("alert", "devices")).toEqual([]);
  });

  it("the account of the next person", async () => {
    instead = { route: "GET /auth/me", answer: refused(503, "restarting") };
    useAuthStore.setState({ user: null, lastSubject: "me-1" });
    const client = mount(ROWS.find((row) => row.route === "GET /auth/me") as Row);
    await waitFor(() => expect(strips("alert", "your account")).toHaveLength(1));
    instead = { route: "GET /auth/me", answer: () => new Promise(() => {}) };
    asked = [];
    act(() => {
      useAuthStore.setState({ lastSubject: "someone" });
      void client.resetQueries();
    });
    await waitFor(() => expect(asked).toContain("GET /auth/me"));
    await act(() => delay(20));
    expect(strips("alert", "your account")).toEqual([]);
  });
});
