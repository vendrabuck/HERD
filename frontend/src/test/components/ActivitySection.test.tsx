import { http, HttpResponse, type HttpHandler } from "msw";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), dismiss: vi.fn() }),
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import { CANCELLED_HELD_TEXT } from "@/lib/activity";
import type { Reservation, ReservationActivity } from "@/types/reservation.types";
import { server } from "../mocks/server";

// Reserved against active device-hours on the detail modal's Details tab (issue
// #1946, RES-ACTIVITY-12), driven through the real modal, its real hooks, and the
// real API client; only the network answers are scripted.

const OWNER = "owner-1";
const SINCE = "2026-01-01T00:00:00Z";
const LAST = "2026-06-01T11:55:00Z";
const DEV_A = "aaaaaaaa-0000-0000-0000-000000000001";
const DEV_B = "bbbbbbbb-0000-0000-0000-000000000002";
const SCOPE = "activity through HERD; sessions opened directly on a device are not seen";

const BASE: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: OWNER,
  owner_name: "alice",
  device_ids: [DEV_A, DEV_B],
  topology_id: null,
  topology_type: "PHYSICAL",
  purpose: "soak",
  purpose_category: null,
  start_time: "2026-06-01T10:00:00Z",
  end_time: "2026-06-01T13:00:00Z",
  status: "COMPLETED",
  created_at: "2026-05-30T12:00:00Z",
  long_running_declared_at: null,
  long_running_note: null,
};

const ANSWER: ReservationActivity = {
  reservation_id: BASE.id,
  since: SINCE,
  measured: true,
  window_start: BASE.start_time,
  window_end: BASE.end_time,
  reserved_device_hours: 6,
  active_device_hours: 3,
  devices: [
    { device_id: DEV_A, reserved_hours: 3, active_hours: 2, last_activity_at: LAST },
    { device_id: DEV_B, reserved_hours: 3, active_hours: 1, last_activity_at: null },
  ],
  long_running_declared_at: null,
  long_running_note: null,
  scope: SCOPE,
};

let activityReads: string[];
let answer: ReservationActivity;
// The status the activity read answers with; 200 answers `answer`.
let activityStatus: number;

function setCaller(id: string, role = "user") {
  useAuthStore.setState({
    user: { id, role, username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

function renderModal(
  reservation: Reservation,
  activity: Partial<ReservationActivity> = {},
  extra: HttpHandler[] = [],
  names: Map<string, string> = new Map([[DEV_A, "edge-1"]]),
) {
  answer = { ...ANSWER, ...activity };
  server.use(http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })));
  server.use(
    ...extra,
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.get("/api/reservations/:id/activity", ({ params }) => {
      activityReads.push(String(params.id));
      if (activityStatus !== 200) return HttpResponse.json({ detail: "x" }, { status: activityStatus });
      return HttpResponse.json(answer);
    }),
    http.get("/api/reservations/:id", () => HttpResponse.json(reservation)),
  );
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ReservationDetailModal
          reservation={reservation}
          deviceNames={names}
          onClose={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function group() {
  return within(screen.getByRole("group", { name: "Activity through HERD" }));
}

beforeEach(() => {
  activityReads = [];
  activityStatus = 200;
  setCaller(OWNER);
});

afterEach(() => cleanup());

describe("activity through HERD on the Details tab (RES-ACTIVITY-12)", () => {
  it("shows the figure, since when and what HERD cannot see, byte for byte, and the device table", async () => {
    renderModal(BASE);
    await waitFor(() =>
      expect(group().getByText("3 of 6 device-hours had activity through HERD", { exact: true })).toBeInTheDocument(),
    );
    expect(
      group().getByText(
        `Measured since ${new Date(SINCE).toLocaleDateString()}. HERD sees only actions taken through HERD; sessions opened directly on a device are not seen.`,
        { exact: true },
      ),
    ).toBeInTheDocument();
    const table = group().getByRole("table");
    expect(within(table).getAllByRole("columnheader").map((th) => th.textContent)).toEqual([
      "Device",
      "Active h",
      "Reserved h",
      "Last activity",
    ]);
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows.map((r) => Array.from(r.querySelectorAll("td")).map((td) => td.textContent))).toEqual([
      ["edge-1", "2", "3", new Date(LAST).toLocaleString()],
      ["Unknown device", "1", "3", "-"],
    ]);
    expect(activityReads).toEqual([BASE.id]);
    // How the reserved hours are counted, so "N of R" on a running booking does
    // not read as an arithmetic error (the newcomer walk, obstacle 24).
    expect(
      group().getByText(
        "Reserved hours count each device once for every UTC clock hour the measured booking has reached so far. An hour that has begun counts in full.",
        { exact: true },
      ),
    ).toBeInTheDocument();
    expect(group().queryByText("Long-running test declared")).toBeNull();
    expect(group().queryByText(CANCELLED_HELD_TEXT)).toBeNull();
  });

  it("puts a declared long-running test and its note directly beside the figure", async () => {
    renderModal({ ...BASE, long_running_declared_at: "2026-06-01T09:00:00Z", long_running_note: "soak until Friday" });
    const badge = await waitFor(() => group().getByText("Long-running test declared", { exact: true }));
    const figure = group().getByText("3 of 6 device-hours had activity through HERD");
    const note = group().getByText("soak until Friday", { exact: true });
    // The declaration's line follows the figure's line, before the sentence and the table.
    const lines = Array.from(screen.getByRole("group", { name: "Activity through HERD" }).children);
    const figureLine = lines.findIndex((el) => el.contains(figure));
    expect(lines.findIndex((el) => el.contains(badge))).toBe(figureLine + 1);
    expect(lines.findIndex((el) => el.contains(note))).toBe(figureLine + 1);
  });

  it("labels a cancelled reservation's hours as counted to the earlier end and maybe never activated", async () => {
    renderModal({ ...BASE, status: "CANCELLED", ended_at: "2026-06-01T11:30:00Z" });
    await waitFor(() => expect(group().getByText(CANCELLED_HELD_TEXT, { exact: true })).toBeInTheDocument());
  });

  it("puts no cancelled label on a cancelled reservation that is not measured", async () => {
    renderModal({ ...BASE, status: "CANCELLED", ended_at: "2026-06-01T09:00:00Z" }, {
      measured: false,
      reserved_device_hours: 0,
      active_device_hours: 0,
      window_start: null,
      window_end: null,
    });
    await waitFor(() => expect(group().getByText("Not measured", { exact: true })).toBeInTheDocument());
    expect(group().queryByText(CANCELLED_HELD_TEXT)).toBeNull();
  });

  it("never shows an answer that belongs to another reservation", async () => {
    // The modal switched reservations while the read was in flight: the answer it
    // holds names another id, and none of it is shown.
    renderModal(BASE, { reservation_id: "99999999-8888-7777-6666-555555555555" });
    await waitFor(() => expect(activityReads).toEqual([BASE.id]));
    await waitFor(() => expect(group().queryByText("Loading...")).toBeNull());
    expect(group().queryByText(/device-hours had activity/)).toBeNull();
    expect(group().queryByText("Not measured")).toBeNull();
    expect(group().queryByText(/HERD sees only actions/)).toBeNull();
    expect(group().queryByRole("table")).toBeNull();
  });

  it("says Not measured, with no table, for a reservation that is not measured", async () => {
    renderModal({ ...BASE, status: "PENDING" }, {
      measured: false,
      reserved_device_hours: 0,
      active_device_hours: 0,
      window_start: null,
      window_end: null,
      devices: [
        { device_id: DEV_A, reserved_hours: 0, active_hours: 0, last_activity_at: null },
      ],
    });
    await waitFor(() => expect(group().getByText("Not measured", { exact: true })).toBeInTheDocument());
    expect(group().queryByRole("table")).toBeNull();
    expect(group().queryByText(/device-hours had activity/)).toBeNull();
    expect(group().queryByText(/Reserved hours count/)).toBeNull();
  });

  it("says only what HERD cannot see when the ledger start is unknown", async () => {
    renderModal(BASE, { since: null });
    await waitFor(() =>
      expect(
        group().getByText(
          "HERD sees only actions taken through HERD; sessions opened directly on a device are not seen.",
          { exact: true },
        ),
      ).toBeInTheDocument(),
    );
    expect(group().queryByText(/Measured since/)).toBeNull();
  });

  it("an admin who does not own the reservation reads it", async () => {
    setCaller("admin-9", "admin");
    renderModal(BASE);
    await waitFor(() => expect(group().getByText("3 of 6 device-hours had activity through HERD")).toBeInTheDocument());
    expect(activityReads).toEqual([BASE.id]);
  });

  it("anyone else sees nothing of it, and nothing is asked", async () => {
    setCaller("someone-else");
    renderModal(BASE);
    await screen.findByText("alice");
    expect(screen.queryByRole("group", { name: "Activity through HERD" })).toBeNull();
    expect(activityReads).toEqual([]);
  });

  it("says when the figure could not be loaded", async () => {
    activityStatus = 503;
    renderModal(BASE);
    await waitFor(() =>
      expect(group().getByRole("alert")).toHaveTextContent("Could not load activity."),
    );
    expect(group().getByRole("button", { name: "Retry loading activity" })).toBeInTheDocument();
  });

  it("never calls a reservation idle, inactive, unused, or wasted", async () => {
    renderModal({ ...BASE, status: "CANCELLED" }, { active_device_hours: 0 });
    await waitFor(() => expect(group().getByText("0 of 6 device-hours had activity through HERD")).toBeInTheDocument());
    expect(screen.getByRole("group", { name: "Activity through HERD" }).textContent).not.toMatch(
      /idle|inactive|unused|wasted/i,
    );
  });
});

// Issue #2075: the names map is the device listing, which for a non-admin
// leaves out instance devices; the dialog asks the batch read for the ids the
// map lacks and names them in the Devices list and the Activity table alike.
describe("devices the listing does not name (issue #2075)", () => {
  let batchBodies: string[][];

  function batch(answerWith: (ids: string[]) => Response) {
    return http.post("/api/inventory/devices/batch", async ({ request }) => {
      const { device_ids } = (await request.json()) as { device_ids: string[] };
      batchBodies.push(device_ids);
      return answerWith(device_ids);
    });
  }

  const named = (ids: string[]) =>
    HttpResponse.json({
      items: ids
        .filter((id) => id === DEV_B)
        .map((id) => ({ id, name: "client-vm-584e356a-1", template_name: "vm" })),
    });
  const none = () => HttpResponse.json({ items: [] });

  function devicesList() {
    const heading = screen.getByText(`Devices (${BASE.device_ids.length})`);
    return within(heading.parentElement as HTMLElement)
      .getAllByRole("listitem")
      .map((li) => li.textContent);
  }

  function activityDeviceCells() {
    const table = group().getByRole("table");
    return within(table)
      .getAllByRole("row")
      .slice(1)
      .map((r) => r.querySelector("td")?.textContent);
  }

  beforeEach(() => {
    batchBodies = [];
  });

  it.each(["user", "admin"])(
    "names a device the batch read returns, for its owner who is a %s, in both places",
    async (role) => {
      setCaller(OWNER, role);
      renderModal(BASE, {}, [batch(named)]);
      await waitFor(() => expect(devicesList()).toEqual(["edge-1", "client-vm-584e356a-1"]));
      await waitFor(() =>
        expect(activityDeviceCells()).toEqual(["edge-1", "client-vm-584e356a-1"]),
      );
      expect(batchBodies).toEqual([[DEV_A, DEV_B]]);
    },
  );

  it("says Hidden device to a regular user for an id the batch read answered without", async () => {
    setCaller(OWNER, "user");
    renderModal(BASE, {}, [batch(none)]);
    await waitFor(() => expect(devicesList()).toEqual(["edge-1", "Hidden device"]));
    await waitFor(() => expect(activityDeviceCells()).toEqual(["edge-1", "Hidden device"]));
    expect(document.body.textContent).not.toContain(DEV_B.slice(0, 8));
  });

  it("says Hidden device to a regular user on someone else's reservation (the calendar's dialog) when the batch read leaves the device out", async () => {
    setCaller("someone-else", "user");
    renderModal(BASE, {}, [batch(none)]);
    await waitFor(() => expect(devicesList()).toEqual(["edge-1", "Hidden device"]));
    expect(batchBodies).toEqual([[DEV_A, DEV_B]]);
    expect(screen.queryByRole("group", { name: "Activity through HERD" })).toBeNull();
  });

  it("says Unknown device to an admin for an id the batch read answered without (one that no longer exists)", async () => {
    setCaller(OWNER, "admin");
    renderModal(BASE, {}, [batch(none)]);
    await waitFor(() => expect(batchBodies).toEqual([[DEV_A, DEV_B]]));
    await waitFor(() => expect(activityDeviceCells()).toEqual(["edge-1", "Unknown device"]));
    expect(devicesList()).toEqual(["edge-1", "Unknown device"]);
    expect(screen.queryByText("Hidden device")).toBeNull();
    expect(document.body.textContent).not.toContain(DEV_B.slice(0, 8));
  });

  it.each(["user", "admin"])(
    "names a deleted device, in both places, by the name the reservation kept, to its owner who is a %s (issue #2150)",
    async (role) => {
      setCaller(OWNER, role);
      renderModal({ ...BASE, device_names: { [DEV_A]: "edge-old", [DEV_B]: "vm-1" } }, {}, [batch(none)]);
      await waitFor(() => expect(devicesList()).toEqual(["edge-1", "vm-1"]));
      await waitFor(() => expect(activityDeviceCells()).toEqual(["edge-1", "vm-1"]));
    },
  );

  it("the Inventory and Routes tabs name a deleted device by the kept name too (issue #2150)", async () => {
    const pathfind = http.post("/api/cabling/pathfind/batch", () =>
      HttpResponse.json({
        results: [
          {
            source_device_id: DEV_A,
            target_device_id: DEV_B,
            reachable: true,
            hop_count: 1,
            paths: [[{ device_id: DEV_A, port_in: null, port_out: "eth1" }, { device_id: DEV_B, port_in: "eth0", port_out: null }]],
          },
        ],
      }),
    );
    renderModal({ ...BASE, device_names: { [DEV_B]: "vm-1" } }, {}, [batch(none), pathfind]);
    fireEvent.click(await screen.findByRole("button", { name: "Inventory" }));
    expect(await screen.findByRole("button", { name: /^vm-1/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Routes" }));
    expect(await screen.findAllByText("vm-1")).toHaveLength(2);
  });

  it("says Unknown device, not Hidden device and never the id, when the batch read fails", async () => {
    setCaller(OWNER, "user");
    renderModal(BASE, {}, [
      batch(() => HttpResponse.json({ detail: "Auth service unavailable" }, { status: 503 })),
    ]);
    await waitFor(() => expect(batchBodies).toEqual([[DEV_A, DEV_B]]));
    await waitFor(() => expect(activityDeviceCells()).toEqual(["edge-1", "Unknown device"]));
    expect(devicesList()).toEqual(["edge-1", "Unknown device"]);
    expect(screen.queryByText("Hidden device")).toBeNull();
    expect(document.body.textContent).not.toContain(DEV_B.slice(0, 8));
  });

  it("says Loading name, never the id, while the batch read is out", async () => {
    setCaller(OWNER, "user");
    let release: () => void = () => {};
    const held = new Promise<void>((r) => {
      release = r;
    });
    renderModal(BASE, {}, [
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        batchBodies.push(((await request.json()) as { device_ids: string[] }).device_ids);
        await held;
        return named([DEV_B]);
      }),
    ]);
    await waitFor(() => expect(batchBodies).toEqual([[DEV_A, DEV_B]]));
    expect(devicesList()).toEqual(["edge-1", "Loading name"]);
    expect(document.body.textContent).not.toContain(DEV_B.slice(0, 8));
    release();
    await waitFor(() => expect(devicesList()).toEqual(["edge-1", "client-vm-584e356a-1"]));
  });

  it("asks one batch read for every device, also when the listing names each, and shows the newer name", async () => {
    setCaller(OWNER, "user");
    renderModal(BASE, {}, [batch(named)], new Map([[DEV_A, "edge-1"], [DEV_B, "vm-b"]]));
    await waitFor(() =>
      expect(activityDeviceCells()).toEqual(["edge-1", "client-vm-584e356a-1"]),
    );
    expect(devicesList()).toEqual(["edge-1", "client-vm-584e356a-1"]);
    expect(batchBodies).toEqual([[DEV_A, DEV_B]]);
  });
});
