import { http, HttpResponse } from "msw";
import { render, screen, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

// The Activity column of the Reservations list (issue #1946, RES-ACTIVITY-12),
// driven through the real page and its real list hook; only the network answers
// are scripted. The detail modal is stubbed: ActivitySection.test.tsx covers it.
vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn().mockResolvedValue({}),
  resetPreferences: vi.fn(),
}));
vi.mock("@/components/reservations/ReservationDetailModal", () => ({
  ReservationDetailModal: () => null,
}));
vi.mock("react-hot-toast", () => ({ default: { success: vi.fn(), error: vi.fn() } }));

import { createQueryClient } from "@/lib/createQueryClient";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { CANCELLED_HELD_SHORT, CANCELLED_HELD_TEXT } from "@/lib/activity";
import type { Reservation } from "@/types/reservation.types";
import { server } from "../mocks/server";

const SCOPE = "activity through HERD; sessions opened directly on a device are not seen";

const BASE: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: "user-1",
  owner_name: "alice",
  status: "ACTIVE",
  topology_id: null,
  topology_type: "PHYSICAL",
  device_ids: ["d-1", "d-2"],
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  purpose: "measured",
  created_at: "2026-05-30T00:00:00Z",
  activity: {
    since: "2026-01-01T00:00:00Z",
    measured: true,
    reserved_device_hours: 6,
    active_device_hours: 3,
    scope: SCOPE,
  },
};

function row(id: string, overrides: Partial<Reservation>): Reservation {
  return { ...BASE, id, ...overrides };
}

const MEASURED = BASE;
const NOT_MEASURED = row("22222222-3333-4444-5555-666666666666", {
  purpose: "not measured",
  status: "PENDING",
  activity: { ...BASE.activity!, measured: false, reserved_device_hours: 0, active_device_hours: 0 },
});
const OLDER_BACKEND = row("33333333-4444-5555-6666-777777777777", {
  purpose: "older backend",
  activity: undefined,
});
const DECLARED = row("44444444-5555-6666-7777-888888888888", {
  purpose: "declared",
  long_running_declared_at: "2026-06-01T08:30:00Z",
  long_running_note: "soak",
});
const CANCELLED = row("55555555-6666-7777-8888-999999999999", {
  purpose: "cancelled",
  status: "CANCELLED",
  ended_at: "2026-06-01T02:30:00Z",
  activity: { ...BASE.activity!, reserved_device_hours: 6, active_device_hours: 0 },
});
// Cancelled before its start: nothing measured, so nothing to label.
const CANCELLED_UNMEASURED = row("66666666-7777-8888-9999-aaaaaaaaaaaa", {
  purpose: "cancelled before start",
  status: "CANCELLED",
  ended_at: "2026-05-31T12:00:00Z",
  activity: { ...BASE.activity!, measured: false, reserved_device_hours: 0, active_device_hours: 0 },
});
const ROWS = [MEASURED, NOT_MEASURED, OLDER_BACKEND, DECLARED, CANCELLED, CANCELLED_UNMEASURED];

beforeEach(() => {
  useAuthStore.setState({
    user: { id: "user-1", role: "user", username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
  usePreferencesStore.getState().clear();
  usePreferencesStore.setState({ loaded: true });
  server.use(
    http.get("/api/inventory/devices", () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 })),
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.get("/api/reservations/", () =>
      HttpResponse.json({ items: ROWS, total: ROWS.length, skip: 0, limit: 50 }),
    ),
  );
});

function renderPage() {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ReservationsPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function activityCell(reservation: Reservation): Promise<HTMLElement> {
  const open = await screen.findByRole("button", {
    name: new RegExp(`^${reservation.id.slice(0, 8)}, open reservation`),
  });
  const tr = open.closest("tr") as HTMLElement;
  const column = screen.getAllByRole("columnheader").findIndex((th) => th.textContent === "Activity");
  expect(column).toBeGreaterThan(0);
  return tr.querySelectorAll("td")[column] as HTMLElement;
}

describe("the Activity column (RES-ACTIVITY-12)", () => {
  it("is a plain heading, never a sort control (RES-LIST-3)", async () => {
    renderPage();
    await activityCell(MEASURED);
    const heading = screen.getAllByRole("columnheader").find((th) => th.textContent === "Activity")!;
    expect(within(heading).queryByRole("button")).toBeNull();
    expect(heading).not.toHaveAttribute("aria-sort");
  });

  it("shows A of R h with the full sentence in the title", async () => {
    renderPage();
    const cell = await activityCell(MEASURED);
    const figure = within(cell).getByText("3 of 6 h", { exact: true });
    expect(figure).toHaveAttribute("title", "3 of 6 device-hours had activity through HERD");
  });

  it.each([
    ["a row that is not measured", NOT_MEASURED],
    ["a row from a backend without the field", OLDER_BACKEND],
  ])("shows a dash for %s", async (_name, reservation) => {
    renderPage();
    const cell = await activityCell(reservation);
    const dash = within(cell).getByText("-", { exact: true });
    expect(dash).not.toHaveAttribute("title");
    expect(within(cell).queryByText(/ of /)).toBeNull();
  });

  it("shows the long-running test badge in the same cell as the figure, only when declared", async () => {
    renderPage();
    const declared = await activityCell(DECLARED);
    expect(within(declared).getByText("3 of 6 h")).toBeInTheDocument();
    expect(within(declared).getByText("Long-running test", { exact: true })).toBeInTheDocument();
    expect(within(await activityCell(MEASURED)).queryByText("Long-running test")).toBeNull();
  });

  it("labels a cancelled row's hours as counted to the earlier end and maybe never activated", async () => {
    renderPage();
    const cell = await activityCell(CANCELLED);
    expect(within(cell).getByText("Cancelled; may never have been activated", { exact: true })).toBeInTheDocument();
    expect(within(cell).getByText("0 of 6 h")).toHaveAttribute(
      "title",
      `0 of 6 device-hours had activity through HERD. ${CANCELLED_HELD_TEXT}`,
    );
    expect(CANCELLED_HELD_TEXT).toBe(
      "Cancelled: these hours count up to the booked end or the recorded cancel, whichever came first, and may have been held without ever being activated.",
    );
    expect(within(await activityCell(MEASURED)).queryByText("Cancelled; may never have been activated")).toBeNull();
  });

  it("puts no cancelled label on a cancelled row that is not measured", async () => {
    renderPage();
    const cell = await activityCell(CANCELLED_UNMEASURED);
    expect(within(cell).getByText("-", { exact: true })).not.toHaveAttribute("title");
    expect(within(cell).queryByText(CANCELLED_HELD_SHORT)).toBeNull();
    expect(cell.textContent).toBe("-");
  });

  it("never calls a reservation idle, inactive, unused, or wasted", async () => {
    renderPage();
    await activityCell(CANCELLED);
    const table = screen.getByRole("table");
    expect(table.textContent).not.toMatch(/idle|inactive|unused|wasted/i);
    for (const el of table.querySelectorAll("[title]")) {
      expect(el.getAttribute("title")).not.toMatch(/idle|inactive|unused|wasted/i);
    }
  });
});
