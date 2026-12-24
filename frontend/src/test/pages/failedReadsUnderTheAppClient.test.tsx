/**
 * Issues #2227 and #2229, functional: the health badge and the report's By
 * Template card on their real pages, under the app's own query client, which
 * asks once more after a failed read. Until that second request is answered the
 * read is still out, so nothing says it failed; after it fails too, the page
 * says so with Retry. Only the network is faked.
 */
import { http, HttpResponse, type JsonBodyType } from "msw";
import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { DevicePage } from "@/pages/DevicePage";
import { InventoryPage } from "@/pages/InventoryPage";
import { ReportingPage } from "@/pages/ReportingPage";
import { queryClient } from "@/queryClient";
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";

const STAMP = "2026-01-01T00:00:00Z";
const DEVICE = {
  id: "dev-1",
  name: "core-fw-01",
  template_id: "tmpl-1",
  template_name: "PA-Series",
  template_icon: null,
  template_vendor: null,
  template_model: null,
  template_part_number: null,
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
  field_data: {},
  field_data_withheld: false,
  exclusive: false,
  driver_id: null,
  driver_name: null,
  connection_type: null,
  created_at: STAMP,
  updated_at: STAMP,
  created_by: null,
  created_by_name: "alice",
  modified_by: null,
  modified_by_name: "bob",
  poll_interval_seconds: null,
  resolved_poll_interval_seconds: 45,
};
const HEALTH = {
  device_id: "dev-1",
  last_polled_at: null,
  last_status: "HEALTHY",
  last_run_id: null,
  consecutive_failures: 0,
  next_poll_at: null,
};
const REPORT = {
  window_start: STAMP,
  window_end: STAMP,
  total_hours: 3,
  total_reservations: 1,
  execution_run_count: 0,
  health_poll_run_count: 0,
  by_user: [],
  by_device: [{ device_id: "dev-1", device_name: "core-fw-01", reservation_count: 1, hours: 3 }],
  by_topology_type: [],
  by_day: [],
  by_group: [],
  fleet: null,
};
const REASON = "the service is restarting";
// The client waits one second before it asks again.
const AFTER_THE_SECOND_REQUEST = { timeout: 5000 };

const page = (items: unknown[]) => ({ items, total: items.length, skip: 0, limit: 50 });
const ok = (path: string, body: JsonBodyType) => http.get(path, () => HttpResponse.json(body));

/** The requests of the read under test, and how many of them are still refused. */
let asked: number;
let refusals: number;

function underTest(body: JsonBodyType) {
  return () => {
    asked += 1;
    if (asked <= refusals) return HttpResponse.json({ detail: REASON }, { status: 503 });
    return HttpResponse.json(body);
  };
}

beforeEach(() => {
  asked = 0;
  refusals = Infinity;
  useAuthStore.setState({
    user: { id: "1", role: "admin", username: "admin", email: "a@b.c" } as never,
    accessToken: "t",
    isAuthenticated: true,
  } as never);
  server.use(
    ok("/api/inventory/devices", page([DEVICE])),
    ok("/api/inventory/devices/dev-1", DEVICE),
    ok("/api/inventory/devices/dev-1/ports", []),
    ok("/api/inventory/device-groups/device/dev-1", []),
    ok("/api/inventory/templates", page([])),
    ok("/api/inventory/templates/tmpl-1", { id: "tmpl-1", name: "PA-Series", sections: [] }),
    ok("/api/cabling/connections", page([])),
    ok("/api/reservations/reports/utilization", REPORT),
    http.get("/api/execution/device-health/dev-1", underTest(HEALTH)),
    http.post("/api/inventory/devices/batch", underTest({ items: [DEVICE] })),
  );
});

afterEach(() => {
  queryClient.clear();
});

function renderAt(url: string) {
  render(
    <QueryClientProvider client={queryClient}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/inventory" element={<InventoryPage />} />
          <Route path="/inventory/:id" element={<DevicePage />} />
          <Route path="/reporting" element={<ReportingPage />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const surfaces = [
  {
    name: "the health badge on the Device page",
    open: async () => {
      renderAt("/inventory/dev-1");
      return (await screen.findByRole("heading", { name: "Health" })).parentElement as HTMLElement;
    },
    what: "this device's health",
    waiting: (part: HTMLElement) => within(part).queryByText("...") !== null,
    never: /\.\.\.|Unknown/,
    loaded: "Healthy",
  },
  {
    name: "the health badge in the Inventory list's expanded row",
    open: async () => {
      renderAt("/inventory");
      fireEvent.click(await screen.findByRole("button", { name: "Expand ports" }));
      return (await screen.findByRole("heading", { name: "Health" })).parentElement as HTMLElement;
    },
    what: "this device's health",
    waiting: (part: HTMLElement) => within(part).queryByText("...") !== null,
    never: /\.\.\.|Unknown/,
    loaded: "Healthy",
  },
  {
    name: "the By Template card",
    open: async () => {
      renderAt("/reporting");
      const heading = await screen.findByRole("heading", { name: "By Template" });
      return heading.closest("div")?.parentElement as HTMLElement;
    },
    what: "the report's devices",
    waiting: (part: HTMLElement) => part.querySelector(".animate-pulse") !== null,
    never: /Unknown|Deleted devices|No template|No data/,
    loaded: "PA-Series",
  },
];

describe.each(surfaces)("$name", ({ open, what, waiting, never, loaded }) => {
  it("waits through one failed request, and shows the answer of the next", async () => {
    refusals = 1;
    const part = await open();
    await waitFor(() => expect(asked).toBe(1));
    expect(waiting(part)).toBe(true);
    expect(within(part).queryByRole("alert")).not.toBeInTheDocument();
    expect(await within(part).findByText(loaded, {}, AFTER_THE_SECOND_REQUEST)).toBeInTheDocument();
    expect(asked).toBe(2);
    expect(waiting(part)).toBe(false);
    expect(within(part).queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says the read failed once the second request failed too, and recovers on Retry", async () => {
    const part = await open();
    const alert = await within(part).findByRole("alert", {}, AFTER_THE_SECOND_REQUEST);
    expect(alert).toHaveTextContent(`Could not load ${what}. ${REASON}`);
    expect(asked).toBe(2);
    expect(waiting(part)).toBe(false);
    expect(part.textContent?.replace("Retrying...", "")).not.toMatch(never);

    refusals = 0;
    fireEvent.click(within(part).getByRole("button", { name: `Retry loading ${what}` }));
    expect(await within(part).findByText(loaded)).toBeInTheDocument();
    expect(asked).toBe(3);
    expect(within(part).queryByRole("alert")).not.toBeInTheDocument();
  });
});
