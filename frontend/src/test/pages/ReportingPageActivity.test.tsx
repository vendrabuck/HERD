import { http, HttpResponse } from "msw";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

// The Reporting page's activity section (issue #1946, OPS-REPORT-16), driven
// through the real page, its real hooks, and the real API client; only the
// network answers are scripted.

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

function authSnapshot() {
  return {
    user: { id: "1", role: "admin", username: "admin", email: "a@b.c" },
    accessToken: "test-token",
    refreshToken: "test-refresh",
    setTokens: vi.fn(),
    clearAuth: vi.fn(),
  };
}

vi.mock("@/stores/authStore", () => {
  const useAuthStore = (sel: (s: unknown) => unknown) => sel(authSnapshot());
  useAuthStore.getState = () => authSnapshot();
  return { useAuthStore };
});

import { createQueryClient } from "@/lib/createQueryClient";
import { ReportingPage } from "@/pages/ReportingPage";
import type { ActivityReportRow, UtilizationReport } from "@/types/reporting.types";
import { server } from "../mocks/server";

const SINCE = "2026-01-01T00:00:00Z";
const SCOPE = "activity through HERD; sessions opened directly on a device are not seen";

function activityRow(
  id: string | null,
  name: string,
  figures: [number, number, number, number],
): ActivityReportRow {
  const [a, r, d, c] = figures;
  return {
    id,
    name,
    active_device_hours: a,
    reserved_device_hours: r,
    declared_long_running_device_hours: d,
    cancelled_device_hours: c,
  };
}

const BASE_REPORT: UtilizationReport = {
  window_start: "2026-05-01T00:00:00Z",
  window_end: "2026-05-31T00:00:00Z",
  total_hours: 10,
  total_reservations: 2,
  execution_run_count: 0,
  health_poll_run_count: 0,
  by_user: [],
  by_device: [],
  by_topology_type: [],
  by_day: [],
  by_group: [],
  fleet: null,
};

// The server's order (by name) is kept as sent: "zed" has the largest figure and
// still comes last.
const REPORT: UtilizationReport = {
  ...BASE_REPORT,
  activity: {
    since: SINCE,
    scope: SCOPE,
    by_user: [activityRow("u-1", "Bob", [0, 2, 0, 2]), activityRow("u-2", "zed", [9, 12, 3, 0])],
    by_group: [activityRow(null, "Ungrouped", [0, 2, 0, 2]), activityRow("g-1", "lab-west", [9, 12, 3, 0])],
    by_device: [activityRow("dev-1", "", [9, 10, 3, 0]), activityRow("dev-2", "edge-2", [0, 4, 0, 2])],
  },
};

let report: UtilizationReport;
let csvSections: string[];

beforeEach(() => {
  report = REPORT;
  csvSections = [];
  server.use(
    http.get("/api/reservations/reports/utilization", () => HttpResponse.json(report)),
    http.get("/api/reservations/reports/utilization.csv", ({ request }) => {
      const section = new URL(request.url).searchParams.get("section") ?? "";
      csvSections.push(section);
      return new HttpResponse("scope\n", {
        headers: {
          "content-type": "text/csv",
          "content-disposition": `attachment; filename="utilization-${section}.csv"`,
        },
      });
    }),
    http.post("/api/inventory/devices/batch", () =>
      HttpResponse.json({ items: [{ id: "dev-1", name: "fw-edge-01", template_name: "FW" }] }),
    ),
  );
});

function renderPage() {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ReportingPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

async function section() {
  return within(await screen.findByRole("region", { name: "Activity through HERD" }));
}

function cells(table: HTMLElement): string[][] {
  return within(table)
    .getAllByRole("row")
    .slice(1)
    .map((tr) => Array.from(tr.querySelectorAll("td")).map((td) => td.textContent ?? ""));
}

describe("the Reporting page's activity section (OPS-REPORT-16)", () => {
  it("shows the user, group, and device tables in the server's order, with every figure", async () => {
    renderPage();
    const s = await section();
    expect(cells(s.getByRole("table", { name: "Activity by user" }))).toEqual([
      ["Bob", "0", "2", "0", "2"],
      ["zed", "9", "12", "3", "0"],
    ]);
    expect(cells(s.getByRole("table", { name: "Activity by group" }))).toEqual([
      ["Ungrouped", "0", "2", "0", "2"],
      ["lab-west", "9", "12", "3", "0"],
    ]);
    // A device the server could not name takes inventory's name.
    await waitFor(() =>
      expect(cells(s.getByRole("table", { name: "Activity by device" }))).toEqual([
        ["fw-edge-01", "9", "10", "3", "0"],
        ["edge-2", "0", "4", "0", "2"],
      ]),
    );
  });

  it("says since when, what HERD cannot see, and what the Of which cancelled column holds, byte for byte", async () => {
    renderPage();
    const s = await section();
    expect(
      s.getByText(
        `Measured since ${new Date(SINCE).toLocaleDateString()}. HERD sees only actions taken through HERD; sessions opened directly on a device are not seen.`,
        { exact: true },
      ),
    ).toBeInTheDocument();
    expect(
      s.getByText(
        "Of which cancelled is the part of Reserved that belongs to cancelled reservations, counted up to the booked end or the recorded cancel, whichever came first; those hours may have been held without ever being activated.",
        { exact: true },
      ),
    ).toBeInTheDocument();
  });

  it("names the figure columns with plain headings, none of them a sort control", async () => {
    renderPage();
    const s = await section();
    for (const name of ["Activity by user", "Activity by group", "Activity by device"]) {
      const table = s.getByRole("table", { name });
      const headings = within(table).getAllByRole("columnheader");
      expect(headings.map((th) => th.textContent)).toEqual([
        name === "Activity by user" ? "User" : name === "Activity by group" ? "Group" : "Device",
        "Active device-hours",
        "Reserved device-hours",
        "Declared long-running",
        "Of which cancelled",
      ]);
      for (const th of headings) {
        expect(within(th).queryByRole("button")).toBeNull();
        expect(th).not.toHaveAttribute("aria-sort");
      }
    }
  });

  it("downloads the activity CSV section", async () => {
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:mock-url");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation(() => {});
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    renderPage();
    const s = await section();
    const button = s.getByRole("button", { name: "Download CSV" });
    await waitFor(() => expect(button).toBeEnabled());
    fireEvent.click(button);
    await waitFor(() => expect(csvSections).toEqual(["activity"]));
  });

  it("shows an empty line for a list with no rows", async () => {
    report = { ...REPORT, activity: { since: SINCE, scope: SCOPE, by_user: [], by_group: [], by_device: [] } };
    renderPage();
    const s = await section();
    expect(s.getAllByText("No data in this window")).toHaveLength(3);
  });

  it.each([
    ["absent", undefined],
    ["null", null],
  ])("hides the section cleanly when the field is %s (an older backend)", async (_name, activity) => {
    report = { ...BASE_REPORT, activity: activity as UtilizationReport["activity"] };
    renderPage();
    await screen.findByText("Utilization Report");
    await waitFor(() => expect(screen.getByText("Execution runs")).toBeInTheDocument());
    expect(screen.queryByRole("region", { name: "Activity through HERD" })).toBeNull();
    expect(screen.queryByText(/Measured since/)).toBeNull();
  });

  it("never calls a reservation idle, inactive, unused, or wasted", async () => {
    renderPage();
    const region = await screen.findByRole("region", { name: "Activity through HERD" });
    expect(region.textContent).not.toMatch(/idle|inactive|unused|wasted/i);
  });
});

// Issue #2150 (OPS-REPORT-25): every device row reads by inventory's name, else by
// the one the server put on the row (the name its reservations kept), else by words.
describe("the report's device rows, never by an id", () => {
  const GONE = "99999999-0000-4000-8000-000000000001";
  const NAMELESS = "88888888-0000-4000-8000-000000000002";
  const names = { "dev-1": "fw-before-rename", [GONE]: "vm-1", [NAMELESS]: "" };

  beforeEach(() => {
    const rows = Object.entries(names).map(([device_id, device_name]) => ({
      device_id,
      device_name,
      reservation_count: 1,
      reservations: 1,
      hours: 1,
      device_hours: 1,
      purpose_category: "training",
    }));
    report = {
      ...BASE_REPORT,
      by_device: rows,
      by_purpose: [],
      by_user_purpose: [],
      by_device_purpose: rows,
      activity: {
        ...REPORT.activity!,
        by_device: Object.entries(names).map(([id, name]) => activityRow(id, name, [1, 1, 0, 0])),
      },
    };
  });

  /**
   * The first cell of every row naming one of the three devices, table by table;
   * the By Template table's rows are templates, not devices.
   */
  function deviceCells(): string[][] {
    return screen
      .getAllByRole("table")
      .filter((table) => within(table).queryByRole("columnheader", { name: "Template" }) === null)
      .map((table) =>
        [...table.querySelectorAll("tbody tr td:first-child")].map(
          (cell) => cell.querySelector("span")?.textContent ?? "",
        ),
      )
      .filter((cells) => cells.some((text) => text !== ""));
  }

  it("names them in the by-device, purpose, and activity tables", async () => {
    renderPage();
    const want = ["fw-edge-01", "vm-1", "Unknown device"];
    await waitFor(() => expect(deviceCells()).toEqual([want, want, want]));
    for (const id of [GONE, NAMELESS]) {
      expect(document.body.textContent).not.toContain(id.slice(0, 8));
    }
    expect(screen.getAllByTitle(`Device id ${NAMELESS}`)).toHaveLength(3);
  });

  it("keeps the server's names when the page's own read of inventory fails", async () => {
    server.use(
      http.post("/api/inventory/devices/batch", () => HttpResponse.json({}, { status: 503 })),
    );
    renderPage();
    const want = ["fw-before-rename", "vm-1", "Unknown device"];
    await waitFor(() => expect(deviceCells()).toEqual([want, want, want]));
  });
});
