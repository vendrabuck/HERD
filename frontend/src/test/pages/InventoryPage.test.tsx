import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import userEvent from "@testing-library/user-event";
import { renderInCountingRouter, tabTo } from "../rowNavigationHarness";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

// Toasts are fire-and-forget side effects; stub so bulk-delete and copy paths
// do not blow up and so we can assert on them if needed.
vi.mock("react-hot-toast", () => ({
  default: { success: vi.fn(), error: vi.fn() },
}));

const { patchPreferencesMock } = vi.hoisted(() => ({ patchPreferencesMock: vi.fn() }));
vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: patchPreferencesMock,
  resetPreferences: vi.fn(),
}));

import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { toastText } from "../toastText";
import { InventoryPage } from "@/pages/InventoryPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore, _flushPendingPatchForTest } from "@/stores/preferencesStore";
import { getPreferences } from "@/api/userProfile";
import {
  ADD_DEVICE_PATH,
  NO_DEVICES_ON_PAGE_TEXT,
  NO_FILTER_MATCH_TEXT,
  NO_VISIBLE_DEVICES_TEXT,
} from "@/lib/deviceEmptyState";

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, client };
}

// Two <dialog> elements are always mounted (BulkImportExport's import modal
// and ConfirmDialog), the second closed by default. jsdom does not compute
// an accessible dialog name from aria-labelledby while a <dialog> is closed
// (no `open` attribute), so role+name lookups return "". Find by the
// heading's own text instead, then walk up to its owning <dialog>.
function findDialogByHeading(heading: string): HTMLElement {
  const h2 = screen.getByRole("heading", { name: heading, hidden: true });
  const dialog = h2.closest("dialog");
  if (!dialog) throw new Error(`No <dialog> ancestor for heading "${heading}"`);
  return dialog as HTMLElement;
}

function makeDevice(overrides: Partial<Record<string, unknown>> = {}) {
  return {
    id: "aaaaaaaa-1111-2222-3333-444444444444",
    name: "fw-edge-01",
    template_id: "tmpl-1",
    template_name: "FW-3600",
    template_icon: null,
    template_vendor: "vendor",
    template_model: "FW-3600",
    template_part_number: null,
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    field_data: {},
    exclusive: false,
    driver_id: null,
    driver_name: null,
    connection_type: null,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    created_by: null,
    created_by_name: null,
    modified_by: null,
    modified_by_name: null,
    poll_interval_seconds: null,
    resolved_poll_interval_seconds: null,
    ...overrides,
  };
}

// useAllDeviceNames walks /inventory/devices with skip/limit too; default it to
// empty so tests that do not care about names do not hang on a second request.
function defaultDeviceNamesHandler() {
  return http.get("/api/inventory/devices", () =>
    HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
  );
}

function setAuthRole(role: string | null) {
  useAuthStore.setState({
    user: role
      ? { id: "1", role, username: "admin", email: "a@b.c" }
      : null,
  } as never);
}

beforeEach(() => {
  setAuthRole("admin");
  server.use(
    defaultDeviceNamesHandler(),
    // An unserved template list is a failed one, which the Template filter reports (#2226).
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
  );
  patchPreferencesMock.mockReset();
  patchPreferencesMock.mockResolvedValue({
    user_id: "u",
    saved_filters: {},
    page_sizes: {},
    extras: {},
    updated_at: "",
  });
  usePreferencesStore.getState().clear();
  // These tests model a store whose preferences GET has resolved; a write
  // made before the load is held until it settles (issue #985).
  usePreferencesStore.setState({ loaded: true });
});

// The admin empty state with no filter (issue #1334); the default role here is admin.
const ADMIN_NO_DEVICES_TEXT = "No devices yet. Add one under Administration, Add Device.";
// The class an until-dismissed toast that carries operator text takes (BREAK_ANYWHERE_CLASS).
const BREAK_ANYWHERE = "[overflow-wrap:anywhere]";

describe("InventoryPage", () => {
  it("shows the loading skeleton while the device list is pending", () => {
    server.use(
      http.get("/api/inventory/devices", async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderWithProviders(<InventoryPage />);
    expect(screen.getByRole("status")).toBeInTheDocument();
  });

  it("renders an error state when the device list fetch fails", async () => {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    renderWithProviders(<InventoryPage />);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Could not load devices. boom"),
    );
    expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();

    // Issue #1320: Retry refetches, and a good empty answer is the empty state.
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry loading devices" }));
    expect((await screen.findByTestId("inventory-no-devices")).textContent).toBe(ADMIN_NO_DEVICES_TEXT);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("renders an empty-row message when the page has no devices", async () => {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<InventoryPage />);
    await waitFor(() =>
      expect(screen.getByTestId("inventory-no-devices").textContent).toBe(ADMIN_NO_DEVICES_TEXT),
    );
  });

  it("renders a device row with name, template, status, and the total count", async () => {
    server.use(
      // This handler matches both the paginated list query and the all-names
      // walker (both hit /inventory/devices). One device is enough for the row.
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [makeDevice()],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<InventoryPage />);
    await waitFor(() =>
      expect(screen.getByText("fw-edge-01")).toBeInTheDocument(),
    );
    // Scoped to the row: the Status filter also lists AVAILABLE as an option.
    const row = screen.getByText("fw-edge-01").closest("tr") as HTMLElement;
    expect(within(row).getByText("FW-3600")).toBeInTheDocument();
    expect(within(row).getByText("AVAILABLE")).toBeInTheDocument();
    // The count badge next to the "All Devices" heading.
    expect(screen.getByText("(1)")).toBeInTheDocument();
  });

  it("marks only the row of a device answered with field_data withheld (INV-DEV-20)", async () => {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [
            makeDevice({ name: "withheld-01", field_data_withheld: true }),
            makeDevice({
              id: "bbbbbbbb-1111-2222-3333-444444444444",
              name: "whole-01",
              field_data_withheld: false,
            }),
            makeDevice({ id: "cccccccc-1111-2222-3333-444444444444", name: "older-01" }),
          ],
          total: 3,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<InventoryPage />);
    await screen.findByText("withheld-01");
    const row = (name: string) => screen.getByText(name).closest("tr") as HTMLElement;
    expect(within(row("withheld-01")).getByText("Values withheld")).toBeInTheDocument();
    expect(within(row("whole-01")).queryByText("Values withheld")).toBeNull();
    expect(within(row("older-01")).queryByText("Values withheld")).toBeNull();
    expect(screen.getAllByText("Values withheld")).toHaveLength(1);
  });

  it("shows the bulk-action bar after an admin selects a device", async () => {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [makeDevice()],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<InventoryPage />);
    await waitFor(() =>
      expect(screen.getByText("fw-edge-01")).toBeInTheDocument(),
    );
    // No selection yet, so no bulk bar.
    expect(screen.queryByText("Delete Selected")).not.toBeInTheDocument();

    // The per-row select checkbox is the unchecked checkbox in the table body;
    // the header select-all is also a checkbox, so target the row one by index.
    const checkboxes = screen.getAllByRole("checkbox");
    // [0] = select-all header, [1] = the device row checkbox.
    fireEvent.click(checkboxes[1]);

    expect(screen.getByText("1 selected")).toBeInTheDocument();
    expect(screen.getByText("Delete Selected")).toBeInTheDocument();
  });

  it("hides admin-only controls for a non-admin user", async () => {
    setAuthRole("user");
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [makeDevice()],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<InventoryPage />);
    await waitFor(() =>
      expect(screen.getByText("fw-edge-01")).toBeInTheDocument(),
    );
    // Non-admin: no Actions column header and no per-row selection checkboxes.
    expect(screen.queryByText("Actions")).not.toBeInTheDocument();
    expect(screen.queryAllByRole("checkbox")).toHaveLength(0);
  });

  it("changing the page-size selector updates the store, resets to the first page, and debounces a preferences patch", async () => {
    const requests: { skip: string | null; limit: string | null }[] = [];
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const url = new URL(request.url);
        const skip = url.searchParams.get("skip");
        const limit = url.searchParams.get("limit");
        requests.push({ skip, limit });
        return HttpResponse.json({
          items: [makeDevice()],
          total: 150,
          skip: Number(skip ?? 0),
          limit: Number(limit ?? 50),
        });
      }),
    );
    renderWithProviders(<InventoryPage />);
    await waitFor(() =>
      expect(screen.getByText("fw-edge-01")).toBeInTheDocument(),
    );

    // Move off the first page so the reset-to-first-page behavior is
    // actually observable, rather than trivially true at skip=0.
    const nextButton = screen.getByText("Next");
    fireEvent.click(nextButton);
    await waitFor(() =>
      expect(requests.some((r) => r.skip === "50")).toBe(true),
    );

    const select = screen.getByLabelText("Rows per page") as HTMLSelectElement;
    expect(select.value).toBe("50");

    vi.useFakeTimers();
    fireEvent.change(select, { target: { value: "100" } });

    // The store updates synchronously; the debounced PATCH does not.
    expect(usePreferencesStore.getState().pageSizes.inventory).toBe(100);
    expect(patchPreferencesMock).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(250);
    expect(patchPreferencesMock).toHaveBeenCalledTimes(1);
    expect(patchPreferencesMock.mock.calls[0][0].page_sizes).toEqual({
      inventory: 100,
    });
    vi.useRealTimers();

    // Selecting a new page size also resets pagination to the first page.
    await waitFor(() =>
      expect(
        requests.some((r) => r.skip === "0" && r.limit === "100"),
      ).toBe(true),
    );
  });

  describe("expanded ports row", () => {
    function deviceListHandler() {
      return http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [makeDevice()],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      );
    }

    async function renderAndExpand() {
      const utils = renderWithProviders(<InventoryPage />);
      await waitFor(() =>
        expect(screen.getByText("fw-edge-01")).toBeInTheDocument(),
      );
      fireEvent.click(screen.getByLabelText("Expand ports"));
      return utils;
    }

    it("shows a loading message while ports and connections are pending", async () => {
      server.use(
        deviceListHandler(),
        http.get("/api/inventory/devices/:id/ports", async () => {
          await new Promise(() => {});
          return HttpResponse.json([]);
        }),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
      await renderAndExpand();
      expect(screen.getByText("Loading ports...")).toBeInTheDocument();
    });

    it("shows a no-ports message when the device has no ports configured", async () => {
      server.use(
        deviceListHandler(),
        http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
      await renderAndExpand();
      await waitFor(() =>
        expect(screen.getByText("No ports configured")).toBeInTheDocument(),
      );
    });

    it("a device with no ports shows No ports configured even when its connections read fails", async () => {
      server.use(
        deviceListHandler(),
        http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ detail: "cabling is restarting" }, { status: 503 }),
        ),
      );
      await renderAndExpand();
      expect(await screen.findByText("No ports configured")).toBeInTheDocument();
      expect(
        screen.queryByText("Could not load this device's connections.", { exact: false }),
      ).not.toBeInTheDocument();
    });

    it("a failed connections refresh keeps the peers under a refresh notice", async () => {
      const cable = {
        id: "conn-1",
        device_a_id: "aaaaaaaa-1111-2222-3333-444444444444",
        port_a: "eth0",
        device_b_id: "bbbbbbbb-1111-2222-3333-444444444444",
        port_b: "eth1",
        connection_type: "ethernet",
        notes: null,
        created_by: "admin",
        created_at: "2026-01-01T00:00:00Z",
      };
      server.use(
        deviceListHandler(),
        http.get("/api/inventory/devices/:id/ports", () =>
          HttpResponse.json([
            {
              id: "port-1",
              name: "eth0",
              device_id: "aaaaaaaa-1111-2222-3333-444444444444",
              template_id: "pt-1",
              template_name: null,
              template_icon: null,
              field_data: {},
              created_at: "2026-01-01T00:00:00Z",
              updated_at: "2026-01-01T00:00:00Z",
            },
          ]),
        ),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [cable], total: 1, skip: 0, limit: 500 }),
        ),
      );
      const { client } = await renderAndExpand();
      expect(await screen.findByText(/, eth1$/)).toBeInTheDocument();

      server.use(
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ detail: "cabling is restarting" }, { status: 503 }),
        ),
      );
      await client.invalidateQueries({ queryKey: ["connections"] });

      const notice = await screen.findByText(
        "Could not refresh this device's connections. cabling is restarting",
      );
      expect(notice.closest('[role="status"]')).not.toBeNull();
      expect(screen.getByText(/, eth1$/)).toBeInTheDocument();
      expect(
        screen.queryByText("Could not load this device's connections.", { exact: false }),
      ).not.toBeInTheDocument();
    });

    it("shows an unconnected port as Not connected", async () => {
      server.use(
        deviceListHandler(),
        http.get("/api/inventory/devices/:id/ports", () =>
          HttpResponse.json([
            {
              id: "port-1",
              name: "eth0",
              device_id: "aaaaaaaa-1111-2222-3333-444444444444",
              template_id: "pt-1",
              template_name: null,
              template_icon: null,
              field_data: {},
              created_at: "2026-01-01T00:00:00Z",
              updated_at: "2026-01-01T00:00:00Z",
            },
          ]),
        ),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
      await renderAndExpand();
      await waitFor(() =>
        expect(screen.getByText("eth0")).toBeInTheDocument(),
      );
      expect(screen.getByText("Not connected")).toBeInTheDocument();
    });

    it("resolves a connected port to the other device's name and port, linked to that device", async () => {
      const otherDeviceId = "bbbbbbbb-1111-2222-3333-444444444444";
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const skip = new URL(request.url).searchParams.get("skip") ?? "0";
          if (skip === "0") {
            return HttpResponse.json({
              items: [makeDevice()],
              total: 1,
              skip: 0,
              limit: 50,
            });
          }
          // The all-names walker's second page: include the other device so
          // deviceNameMap resolves it.
          return HttpResponse.json({ items: [], total: 1, skip: 1, limit: 500 });
        }),
        http.get("/api/inventory/devices/:id/ports", () =>
          HttpResponse.json([
            {
              id: "port-1",
              name: "eth0",
              device_id: "aaaaaaaa-1111-2222-3333-444444444444",
              template_id: "pt-1",
              template_name: null,
              template_icon: null,
              field_data: {},
              created_at: "2026-01-01T00:00:00Z",
              updated_at: "2026-01-01T00:00:00Z",
            },
          ]),
        ),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({
            items: [
              {
                id: "conn-1",
                device_a_id: "aaaaaaaa-1111-2222-3333-444444444444",
                port_a: "eth0",
                device_b_id: otherDeviceId,
                port_b: "eth1",
                connection_type: "ethernet",
                notes: null,
                created_by: "admin",
                created_at: "2026-01-01T00:00:00Z",
                modified_by: null,
                updated_at: null,
              },
            ],
            total: 1,
            skip: 0,
            limit: 500,
          }),
        ),
      );
      await renderAndExpand();
      await waitFor(() =>
        expect(screen.getByText(/eth1/)).toBeInTheDocument(),
      );
      // Falls back to the truncated id since the all-names walker in this
      // test never actually serves the other device's name.
      const link = screen.getByRole("link", { name: /eth1/ });
      expect(link).toHaveAttribute("href", `/inventory/${otherDeviceId}`);
    });

    it("collapses the ports row when the chevron is clicked again", async () => {
      server.use(
        deviceListHandler(),
        http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
      await renderAndExpand();
      await waitFor(() =>
        expect(screen.getByText("No ports configured")).toBeInTheDocument(),
      );
      fireEvent.click(screen.getByLabelText("Collapse ports"));
      expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();
    });
  });

  describe("list changes and row state (issue #938)", () => {
    const idA = "aaaaaaaa-1111-2222-3333-444444444444";
    const idB = "bbbbbbbb-1111-2222-3333-444444444444";
    const idC = "cccccccc-1111-2222-3333-444444444444";

    // The list the server returns for each search term; the empty term is the
    // unfiltered first page.
    function listBySearch(table: Record<string, string[]>) {
      const devices: Record<string, ReturnType<typeof makeDevice>> = {
        [idA]: makeDevice({ id: idA, name: "dev-a" }),
        [idB]: makeDevice({ id: idB, name: "dev-b" }),
        [idC]: makeDevice({ id: idC, name: "dev-c" }),
      };
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const search = new URL(request.url).searchParams.get("search") ?? "";
          const ids = table[search] ?? [];
          return HttpResponse.json({
            items: ids.map((id) => devices[id]),
            total: ids.length,
            skip: 0,
            limit: 50,
          });
        }),
        http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
    }

    function search(term: string) {
      fireEvent.change(screen.getByPlaceholderText("Search devices by name..."), {
        target: { value: term },
      });
    }

    it("keeps an expanded row open when a list change still contains it", async () => {
      listBySearch({ "": [idA, idB], keep: [idA, idC] });
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      const rowA = screen.getByText("dev-a").closest("tr") as HTMLElement;
      fireEvent.click(within(rowA).getByLabelText("Expand ports"));
      await waitFor(() => expect(screen.getByText("No ports configured")).toBeInTheDocument());

      search("keep");
      await waitFor(() => expect(screen.getByText("dev-c")).toBeInTheDocument());

      // dev-a survived the list change and is still expanded; dev-c is not.
      expect(screen.queryByText("dev-b")).not.toBeInTheDocument();
      expect(screen.getByText("No ports configured")).toBeInTheDocument();
      expect(screen.getAllByLabelText("Collapse ports")).toHaveLength(1);
      expect(screen.getAllByLabelText("Expand ports")).toHaveLength(1);
    });

    it("drops an expanded row whose id left the list and does not resurrect it", async () => {
      listBySearch({ "": [idA, idB], only_b: [idB] });
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      const rowA = screen.getByText("dev-a").closest("tr") as HTMLElement;
      fireEvent.click(within(rowA).getByLabelText("Expand ports"));
      await waitFor(() => expect(screen.getByText("No ports configured")).toBeInTheDocument());

      search("only_b");
      await waitFor(() => expect(screen.queryByText("dev-a")).not.toBeInTheDocument());
      expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();

      // dev-a returns with the unfiltered list: its old expansion is gone.
      search("");
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      expect(screen.queryByLabelText("Collapse ports")).not.toBeInTheDocument();
      expect(screen.getAllByLabelText("Expand ports")).toHaveLength(2);
    });

    it("still clears the bulk selection on a list change while keeping the expansion", async () => {
      listBySearch({ "": [idA, idB], keep: [idA, idC] });
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      const rowA = screen.getByText("dev-a").closest("tr") as HTMLElement;
      fireEvent.click(within(rowA).getByLabelText("Expand ports"));
      fireEvent.click(within(rowA).getByRole("checkbox"));
      expect(screen.getByText("1 selected")).toBeInTheDocument();

      search("keep");
      await waitFor(() => expect(screen.getByText("dev-c")).toBeInTheDocument());

      expect(screen.queryByText("1 selected")).not.toBeInTheDocument();
      expect(screen.getAllByLabelText("Collapse ports")).toHaveLength(1);
    });
  });

  describe("select-all checkbox", () => {
    function twoDevicesHandler() {
      return http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [
            makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000001", name: "dev-1" }),
            makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000002", name: "dev-2" }),
          ],
          total: 2,
          skip: 0,
          limit: 50,
        }),
      );
    }

    it("selects and deselects every row", async () => {
      server.use(twoDevicesHandler());
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      const selectAll = screen.getAllByRole("checkbox")[0];
      fireEvent.click(selectAll);
      expect(screen.getByText("2 selected")).toBeInTheDocument();

      fireEvent.click(selectAll);
      expect(screen.queryByText("selected")).not.toBeInTheDocument();
    });

    it("re-selecting all after a partial selection selects the rest rather than clearing", async () => {
      server.use(twoDevicesHandler());
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      const checkboxes = screen.getAllByRole("checkbox");
      fireEvent.click(checkboxes[1]); // select just dev-1's row checkbox
      expect(screen.getByText("1 selected")).toBeInTheDocument();

      // toggleAll: not every device is selected yet, so this selects all,
      // not clears (the bug this pins: an indeterminate select-all click
      // clearing instead of completing the selection).
      fireEvent.click(checkboxes[0]);
      expect(screen.getByText("2 selected")).toBeInTheDocument();
    });

    it("names each row checkbox by its device and the select-all box by its scope (issue #1405)", async () => {
      server.use(twoDevicesHandler());
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      expect(screen.getByRole("checkbox", { name: "Select all devices on this page" })).toBeInTheDocument();
      expect(screen.getByRole("checkbox", { name: "Select device dev-1" })).toBeInTheDocument();
      expect(screen.getByRole("checkbox", { name: "Select device dev-2" })).toBeInTheDocument();
      // Every checkbox on the page is one of those three: none is left unnamed.
      expect(screen.getAllByRole("checkbox")).toHaveLength(3);
    });

    it("selects from the keyboard and shows the mixed state on select-all (issue #1405)", async () => {
      const user = userEvent.setup();
      server.use(twoDevicesHandler());
      const { navigations } = renderInCountingRouter(<InventoryPage />, "/inventory");
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      const selectAll = screen.getByRole("checkbox", { name: "Select all devices on this page" });
      const row1 = screen.getByRole("checkbox", { name: "Select device dev-1" });
      const row2 = screen.getByRole("checkbox", { name: "Select device dev-2" });
      expect(selectAll).not.toBeChecked();
      expect(selectAll).not.toBePartiallyChecked();

      // Space on a row checkbox selects that row only, and opens nothing: the
      // row's own click handler must not navigate to the device.
      await tabTo(user, row1);
      await user.keyboard(" ");
      expect(row1).toBeChecked();
      expect(row2).not.toBeChecked();
      expect(screen.getByText("1 selected")).toBeInTheDocument();
      expect(selectAll).toBePartiallyChecked();

      // Space on select-all completes the selection and clears the mixed state.
      await tabTo(user, selectAll);
      await user.keyboard(" ");
      expect(screen.getByText("2 selected")).toBeInTheDocument();
      expect(selectAll).toBeChecked();
      expect(selectAll).not.toBePartiallyChecked();

      // And again clears it.
      await user.keyboard(" ");
      expect(screen.queryByText(/selected$/)).not.toBeInTheDocument();
      expect(selectAll).not.toBeChecked();
      expect(selectAll).not.toBePartiallyChecked();
      expect(row1).not.toBeChecked();
      expect(navigations).toEqual([]);
    });

    it("exposes the ports toggle's state with aria-expanded (issue #1405)", async () => {
      server.use(twoDevicesHandler());
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());
      const row = screen.getByText("dev-1").closest("tr") as HTMLElement;
      const toggle = within(row).getByRole("button", { name: "Expand ports" });
      expect(toggle).toHaveAttribute("aria-expanded", "false");
      fireEvent.click(toggle);
      expect(within(row).getByRole("button", { name: "Collapse ports" })).toHaveAttribute(
        "aria-expanded",
        "true",
      );
    });

    it("clears the selection via the Clear button", async () => {
      server.use(twoDevicesHandler());
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      fireEvent.click(screen.getAllByRole("checkbox")[1]);
      expect(screen.getByText("1 selected")).toBeInTheDocument();
      fireEvent.click(screen.getByText("Clear"));
      expect(screen.queryByText("selected")).not.toBeInTheDocument();
    });
  });

  describe("bulk delete", () => {
    function twoDevicesHandler() {
      return http.get("/api/inventory/devices", () =>
        HttpResponse.json({
          items: [
            makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000001", name: "dev-1" }),
            makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000002", name: "dev-2" }),
          ],
          total: 2,
          skip: 0,
          limit: 50,
        }),
      );
    }

    it("deletes every selected device and reports the count on full success", async () => {
      const toastModule = await import("react-hot-toast");
      const deletedIds: string[] = [];
      server.use(
        twoDevicesHandler(),
        http.delete("/api/inventory/devices/:id", ({ params }) => {
          deletedIds.push(params.id as string);
          return new HttpResponse(null, { status: 204 });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      fireEvent.click(screen.getAllByRole("checkbox")[0]);
      fireEvent.click(screen.getByText("Delete Selected"));
      // The bulk-import dialog is always mounted (closed); ConfirmDialog is
      // the last dialog in document order. jsdom does not compute an
      // accessible name for a closed <dialog>'s aria-labelledby, so select by
      // heading text instead of role name.
      const dialog = findDialogByHeading("Delete devices");
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete", hidden: true }));

      await waitFor(() => expect(deletedIds).toHaveLength(2));
      expect(toastModule.default.success).toHaveBeenCalledWith("Deleted 2 device(s)");
      // Selection clears after the bulk action.
      expect(screen.queryByText("selected")).not.toBeInTheDocument();
    });

    it("reports a partial failure count when one delete fails", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        twoDevicesHandler(),
        http.delete("/api/inventory/devices/aaaaaaaa-0000-0000-0000-000000000001", () =>
          HttpResponse.json({ detail: "in use" }, { status: 409 }),
        ),
        http.delete("/api/inventory/devices/aaaaaaaa-0000-0000-0000-000000000002", () =>
          new HttpResponse(null, { status: 204 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      fireEvent.click(screen.getAllByRole("checkbox")[0]);
      fireEvent.click(screen.getByText("Delete Selected"));
      const dialog = findDialogByHeading("Delete devices");
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete", hidden: true }));

      await waitFor(() =>
        expect(toastModule.default.error).toHaveBeenCalledWith("Deleted 1, failed 1"),
      );
    });

    it("says remove the cables first when a bulk delete is refused as cabled (issue #940)", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        twoDevicesHandler(),
        http.delete("/api/inventory/devices/aaaaaaaa-0000-0000-0000-000000000001", () =>
          HttpResponse.json(
            { detail: { error: "device_cabled", connection_count: 2, connection_ids: ["c1"] } },
            { status: 409 },
          ),
        ),
        http.delete("/api/inventory/devices/aaaaaaaa-0000-0000-0000-000000000002", () =>
          new HttpResponse(null, { status: 204 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      fireEvent.click(screen.getAllByRole("checkbox")[0]);
      fireEvent.click(screen.getByText("Delete Selected"));
      const dialog = findDialogByHeading("Delete devices");
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete", hidden: true }));

      await waitFor(() =>
        expect(toastModule.default.error).toHaveBeenCalledWith(
          "Deleted 1, failed 1. 1 still cabled: remove their cables first",
        ),
      );
    });

    // Issue #1782: a refused row and a row with no usable answer stay
    // selected, a deleted row leaves the selection with the list read that
    // follows; the Topologies and Reservations pages keep the same rule.
    // Each error toast's text; a toast that stays until dismissed is a render function.
    function errorToasts(error: unknown): string[] {
      return (error as { mock: { calls: unknown[][] } }).mock.calls.map(([message]) => toastText(message));
    }

    function threeDevicesListedUntilDeleted(deleted: Set<string>) {
      const all = [
        makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000001", name: "dev-1" }),
        makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000002", name: "dev-2" }),
        makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000003", name: "dev-3" }),
        makeDevice({ id: "aaaaaaaa-0000-0000-0000-000000000004", name: "dev-4" }),
      ];
      return http.get("/api/inventory/devices", () => {
        const items = all.filter((d) => !deleted.has(d.id));
        return HttpResponse.json({ items, total: items.length, skip: 0, limit: 50 });
      });
    }

    async function deleteAllSelected() {
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());
      fireEvent.click(screen.getAllByRole("checkbox")[0]);
      fireEvent.click(screen.getByText("Delete Selected"));
      const dialog = findDialogByHeading("Delete devices");
      fireEvent.click(within(dialog).getByRole("button", { name: "Delete", hidden: true }));
    }

    it("keeps a refused row and a listed row with no usable answer selected, and drops the deleted ones once the list is read", async () => {
      const toastModule = await import("react-hot-toast");
      const deleted = new Set<string>();
      server.use(
        threeDevicesListedUntilDeleted(deleted),
        http.delete("/api/inventory/devices/:id", ({ params }) => {
          const id = String(params.id);
          if (id.endsWith("1")) return HttpResponse.json({ detail: "in use" }, { status: 409 });
          if (id.endsWith("2")) return HttpResponse.error();
          deleted.add(id);
          // dev-4: deleted, but its answer is lost.
          if (id.endsWith("4")) return HttpResponse.error();
          return new HttpResponse(null, { status: 204 });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await deleteAllSelected();
      await waitFor(() =>
        expect(errorToasts(toastModule.default.error)).toEqual([
          "Deleted 1, failed 1. No usable answer came back for 2 device(s), so they may have been deleted. Check the list before trying again.",
        ]),
      );
      await waitFor(() => expect(screen.queryByText("dev-3")).not.toBeInTheDocument());
      expect(screen.queryByText("dev-4")).not.toBeInTheDocument();
      expect(screen.getByText("2 selected")).toBeInTheDocument();
      const row = (name: string) => screen.getByText(name).closest("tr") as HTMLElement;
      expect(within(row("dev-1")).getByRole("checkbox")).toBeChecked();
      expect(within(row("dev-2")).getByRole("checkbox")).toBeChecked();
    });

    it("says they may have been deleted, in the plural, when two rows get no usable answer", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        threeDevicesListedUntilDeleted(new Set()),
        http.delete("/api/inventory/devices/:id", ({ params }) =>
          String(params.id).endsWith("1") || String(params.id).endsWith("2")
            ? new HttpResponse("Bad Gateway", { status: 502 })
            : new HttpResponse(null, { status: 204 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await deleteAllSelected();
      await waitFor(() =>
        expect(errorToasts(toastModule.default.error)).toEqual([
          "Deleted 2 device(s). No usable answer came back for 2 device(s), so they may have been deleted. Check the list before trying again.",
        ]),
      );
    });

    it("cancelling the confirm dialog issues no delete calls", async () => {
      let deleteCalled = false;
      server.use(
        twoDevicesHandler(),
        http.delete("/api/inventory/devices/:id", () => {
          deleteCalled = true;
          return new HttpResponse(null, { status: 204 });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-1")).toBeInTheDocument());

      fireEvent.click(screen.getAllByRole("checkbox")[0]);
      fireEvent.click(screen.getByText("Delete Selected"));
      const dialog = findDialogByHeading("Delete devices");
      fireEvent.click(within(dialog).getByRole("button", { name: "Cancel", hidden: true }));

      // Issue #1142: a delete the click started reaches the handler only after
      // a few async hops, so let them run before asserting it never happened.
      await flushPending();
      expect(deleteCalled).toBe(false);
      // Selection is preserved on cancel; only the dialog closes. Both rows
      // were selected via the select-all checkbox at index 0. Read after the
      // flush, so a bulk delete that ran (and cleared the selection once its
      // fan-out settled) would show here too.
      expect(screen.getByText("2 selected")).toBeInTheDocument();
    });
  });

  describe("device copy", () => {
    beforeEach(async () => {
      const toastModule = await import("react-hot-toast");
      vi.mocked(toastModule.default.success).mockClear();
      vi.mocked(toastModule.default.error).mockClear();
    });

    it("duplicates a device with its ports and reports the count", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [makeDevice()],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
        http.get("/api/inventory/devices/aaaaaaaa-1111-2222-3333-444444444444/ports", () =>
          HttpResponse.json([
            {
              id: "port-1",
              name: "eth0",
              device_id: "aaaaaaaa-1111-2222-3333-444444444444",
              template_id: "pt-1",
              template_name: null,
              template_icon: null,
              field_data: {},
              created_at: "2026-01-01T00:00:00Z",
              updated_at: "2026-01-01T00:00:00Z",
            },
          ]),
        ),
        http.post("/api/inventory/devices", async ({ request }) => {
          const body = (await request.json()) as { name: string };
          return HttpResponse.json(
            { ...makeDevice({ id: "new-device-id", name: body.name }) },
            { status: 201 },
          );
        }),
        http.post("/api/inventory/devices/new-device-id/ports", () =>
          HttpResponse.json({ id: "new-port-id" }, { status: 201 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("fw-edge-01")).toBeInTheDocument());

      fireEvent.click(screen.getByTitle("Duplicate device"));

      await waitFor(() =>
        expect(toastModule.default.success).toHaveBeenCalledWith(
          "Device duplicated with 1 port(s)",
        ),
      );
    });

    it.each([
      ["an ASCII character", "d"],
      ["a character outside the BMP", "\u{1D11E}"],
    ])("cuts a long device name of %s so the copy's name fits its column", async (_kind, char) => {
      const longName = char.repeat(255);
      let sentName: string | undefined;
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [makeDevice({ name: longName })],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
        http.get("/api/inventory/devices/aaaaaaaa-1111-2222-3333-444444444444/ports", () =>
          HttpResponse.json([]),
        ),
        http.post("/api/inventory/devices", async ({ request }) => {
          sentName = ((await request.json()) as { name: string }).name;
          return HttpResponse.json(makeDevice({ id: "new-device-id", name: sentName }), {
            status: 201,
          });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText(longName)).toBeInTheDocument());

      fireEvent.click(screen.getByTitle("Duplicate device"));

      await waitFor(() => expect(sentName).toBeDefined());
      expect(sentName).toBe("Copy of " + char.repeat(247));
      expect(Array.from(sentName as string)).toHaveLength(255);
    });

    it("reports a plain success message when the device has no ports", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [makeDevice()],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
        http.get("/api/inventory/devices/aaaaaaaa-1111-2222-3333-444444444444/ports", () =>
          HttpResponse.json([]),
        ),
        http.post("/api/inventory/devices", () =>
          HttpResponse.json(makeDevice({ id: "new-device-id" }), { status: 201 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("fw-edge-01")).toBeInTheDocument());

      fireEvent.click(screen.getByTitle("Duplicate device"));

      await waitFor(() =>
        expect(toastModule.default.success).toHaveBeenCalledWith("Device duplicated"),
      );
    });

    it("reports the count of ports that failed to copy without failing the whole operation", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [makeDevice()],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
        http.get("/api/inventory/devices/aaaaaaaa-1111-2222-3333-444444444444/ports", () =>
          HttpResponse.json([
            {
              id: "port-1",
              name: "eth0",
              device_id: "aaaaaaaa-1111-2222-3333-444444444444",
              template_id: "pt-1",
              template_name: null,
              template_icon: null,
              field_data: {},
              created_at: "2026-01-01T00:00:00Z",
              updated_at: "2026-01-01T00:00:00Z",
            },
          ]),
        ),
        http.post("/api/inventory/devices", () =>
          HttpResponse.json(makeDevice({ id: "new-device-id" }), { status: 201 }),
        ),
        http.post("/api/inventory/devices/new-device-id/ports", () =>
          HttpResponse.json({ detail: "port copy failed" }, { status: 500 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("fw-edge-01")).toBeInTheDocument());

      fireEvent.click(screen.getByTitle("Duplicate device"));

      // A partial copy names each port refused with the server's reason, in an
      // error toast that stays until dismissed (issue #1827).
      await waitFor(() => expect(toastModule.default.error).toHaveBeenCalledTimes(1));
      const [message, options] = vi.mocked(toastModule.default.error).mock.calls[0];
      expect(toastText(message)).toBe(
        "Device duplicated, but 1 of 1 port(s) failed to copy: \u2068eth0\u2069 (\u2068port copy failed\u2069).",
      );
      expect(options).toEqual({ className: BREAK_ANYWHERE, duration: Infinity });
      expect(toastModule.default.success).not.toHaveBeenCalled();
    });

    it("shows an error toast when the device create itself fails", async () => {
      const toastModule = await import("react-hot-toast");
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [makeDevice()],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
        http.get("/api/inventory/devices/aaaaaaaa-1111-2222-3333-444444444444/ports", () =>
          HttpResponse.json([]),
        ),
        http.post("/api/inventory/devices", () =>
          HttpResponse.json({ detail: "quota exceeded" }, { status: 422 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("fw-edge-01")).toBeInTheDocument());

      fireEvent.click(screen.getByTitle("Duplicate device"));

      // The server's reason, through errorDetail (issue #1827).
      await waitFor(() =>
        expect(toastModule.default.error).toHaveBeenCalledWith("quota exceeded"),
      );
    });
  });

  describe("device copy of values with no template field (issue #1827)", () => {
    const SRC = "aaaaaaaa-1111-2222-3333-444444444444";
    // Operator text (a port name, a key) inside the toast is isolated, and an
    // until-dismissed toast breaks anywhere (CONVENTIONS, Toasts).
    const iso = (text: string) => `\u2068${text}\u2069`;
    const UNTIL_DISMISSED = { className: BREAK_ANYWHERE, duration: Infinity };
    // The device template after a rename: `password` became `admin_password`.
    const DEVICE_SECTIONS = [
      {
        name: "Access",
        fields: [
          { key: "host", label: "Host", type: "string" },
          { key: "admin_password", label: "Admin password", type: "password" },
        ],
      },
    ];
    // The port template after a re-case and a removal: `Speed` became `speed`,
    // `duplex` is gone.
    const PORT_SECTIONS = [{ name: "Link", fields: [{ key: "speed", label: "Speed", type: "string" }] }];

    function sourcePort(
      id: string,
      name: string,
      fieldData: Record<string, unknown>,
      withheld: boolean = false,
    ) {
      return {
        id,
        name,
        device_id: SRC,
        template_id: "pt-1",
        template_name: "Ethernet",
        template_icon: null,
        field_data: fieldData,
        field_data_withheld: withheld,
        created_at: "2026-01-01T00:00:00Z",
        updated_at: "2026-01-01T00:00:00Z",
      };
    }

    // `fails` answers 503; any other value is the sections the template read
    // answers in place of the real ones.
    type Template = "ok" | "fails" | { sections: unknown };

    // Serves one source device and its ports, records every create body and
    // every template read, and answers each create the way inventory does:
    // 422 `Unknown fields: <keys>` for any key the template does not define.
    function serveCopy(opts: {
      deviceFieldData: Record<string, unknown>;
      ports?: ReturnType<typeof sourcePort>[];
      deviceTemplate?: Template;
      portTemplate?: Template;
      // The source's field_data_withheld; left out of the answer when undefined.
      withheld?: boolean;
    }) {
      const sent = { device: [] as Record<string, unknown>[], ports: [] as Record<string, unknown>[] };
      const templateReads: string[] = [];
      // Every read and write of the copy, in the order the server saw them.
      const events: string[] = [];
      const unknown = (data: Record<string, unknown>, sections: typeof PORT_SECTIONS) => {
        const defined = new Set(sections.flatMap((sec) => sec.fields.map((f) => f.key)));
        return Object.keys(data).filter((k) => !defined.has(k)).sort();
      };
      server.use(
        http.get("/api/inventory/devices", () =>
          HttpResponse.json({
            items: [
              makeDevice({
                field_data: opts.deviceFieldData,
                ...(opts.withheld === undefined ? {} : { field_data_withheld: opts.withheld }),
              }),
            ],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
        http.get(`/api/inventory/devices/${SRC}/ports`, () => {
          events.push("GET ports");
          return HttpResponse.json(opts.ports ?? []);
        }),
        http.get("/api/inventory/templates/:id", ({ params }) => {
          const id = String(params.id);
          templateReads.push(id);
          events.push(`GET template ${id}`);
          const which = id === "tmpl-1" ? opts.deviceTemplate : opts.portTemplate;
          if (which === "fails") return HttpResponse.json({ detail: "boom" }, { status: 503 });
          return HttpResponse.json({
            id,
            name: id,
            template_type: id === "tmpl-1" ? "device" : "port",
            sections:
              which !== undefined && which !== "ok"
                ? which.sections
                : id === "tmpl-1"
                  ? DEVICE_SECTIONS
                  : PORT_SECTIONS,
          });
        }),
        http.post("/api/inventory/devices", async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          events.push("POST device");
          sent.device.push(body);
          const bad = unknown(body.field_data as Record<string, unknown>, DEVICE_SECTIONS);
          if (bad.length > 0) {
            return HttpResponse.json({ detail: `Unknown fields: ${bad.join(", ")}` }, { status: 422 });
          }
          return HttpResponse.json(makeDevice({ id: "new-device-id", name: body.name }), {
            status: 201,
          });
        }),
        http.post("/api/inventory/devices/new-device-id/ports", async ({ request }) => {
          const body = (await request.json()) as Record<string, unknown>;
          events.push(`POST port ${String(body.name)}`);
          sent.ports.push(body);
          const bad = unknown(body.field_data as Record<string, unknown>, PORT_SECTIONS);
          if (bad.length > 0) {
            return HttpResponse.json({ detail: `Unknown fields: ${bad.join(", ")}` }, { status: 422 });
          }
          return HttpResponse.json({ id: `new-${String(body.name)}` }, { status: 201 });
        }),
      );
      return { sent, templateReads, events };
    }

    async function duplicate() {
      const toastModule = await import("react-hot-toast");
      vi.mocked(toastModule.default.success).mockClear();
      vi.mocked(toastModule.default.error).mockClear();
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("fw-edge-01")).toBeInTheDocument());
      fireEvent.click(screen.getByTitle("Duplicate device"));
      const success = vi.mocked(toastModule.default.success);
      const error = vi.mocked(toastModule.default.error);
      await waitFor(() => expect(success.mock.calls.length + error.mock.calls.length).toBe(1));
      const [call, kind] =
        success.mock.calls.length === 1 ? [success.mock.calls[0], "success"] : [error.mock.calls[0], "error"];
      return { kind, text: toastText(call[0]), options: call[1] };
    }

    it("leaves the device's untyped keys out of the copy and names them", async () => {
      const { sent, templateReads } = serveCopy({
        deviceFieldData: { host: "h1", admin_password: "s1", password: "old", Host: "recased" },
      });
      const toast = await duplicate();
      expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1", admin_password: "s1" }]);
      expect(templateReads).toEqual(["tmpl-1"]);
      expect(toast).toEqual({
        kind: "success",
        text: `Device duplicated. Values with no template field were left out: the device: ${iso("Host")}, ${iso("password")}.`,
        options: UNTIL_DISMISSED,
      });
    });

    // INV-LIST-20, INV-DEV-20: a source answered with field_data_withheld true is
    // copied from the answered field_data, which lacks the withheld keys, and the
    // toast says so and stays until dismissed.
    it.each([
      ["true", true, "success", "Device duplicated. Values nested too deeply to show were not copied.", UNTIL_DISMISSED],
      ["false", false, "success", "Device duplicated", undefined],
      ["missing", undefined, "success", "Device duplicated", undefined],
    ])(
      "with the source's field data withheld %s, copies the answered values and words the toast to match",
      async (_label, withheld, kind, text, options) => {
        const { sent } = serveCopy({ deviceFieldData: { host: "h1" }, withheld });
        const toast = await duplicate();
        expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1" }]);
        expect(toast).toEqual({ kind, text, options });
      },
    );

    // Any one source port answered withheld, wherever it stands among the ports.
    it.each([
      ["first", 0],
      ["middle", 1],
      ["last", 2],
    ])(
      "says the withheld values were not copied when the %s source port was answered withheld (INV-PORT-12)",
      async (_label, withheldAt) => {
        const speeds = ["10G", "1G", "100M"];
        const { sent } = serveCopy({
          deviceFieldData: { host: "h1" },
          ports: speeds.map((speed, i) => sourcePort(`p${i}`, `eth${i}`, { speed }, i === withheldAt)),
        });
        const toast = await duplicate();
        expect(sent.ports).toEqual(
          speeds.map((speed, i) => ({ name: `eth${i}`, template_id: "pt-1", field_data: { speed } })),
        );
        expect(toast).toEqual({
          kind: "success",
          text: "Device duplicated with 3 port(s). Values nested too deeply to show were not copied.",
          options: UNTIL_DISMISSED,
        });
      },
    );

    it("names the keys left out and then says the withheld values were not copied", async () => {
      serveCopy({ deviceFieldData: { host: "h1", password: "old" }, withheld: true });
      const toast = await duplicate();
      expect(toast).toEqual({
        kind: "success",
        text:
          `Device duplicated. Values with no template field were left out: the device: ${iso("password")}. ` +
          "Values nested too deeply to show were not copied.",
        options: UNTIL_DISMISSED,
      });
    });

    it("leaves each port's untyped keys out of its copy and names them, reading the port template once", async () => {
      const { sent, templateReads, events } = serveCopy({
        deviceFieldData: { host: "h1" },
        ports: [
          sourcePort("p1", "eth0", { speed: "10G", Speed: "1G", duplex: "full" }),
          sourcePort("p2", "eth1", { speed: "1G" }),
        ],
      });
      const toast = await duplicate();
      expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1" }]);
      expect(sent.ports).toEqual([
        { name: "eth0", template_id: "pt-1", field_data: { speed: "10G" } },
        { name: "eth1", template_id: "pt-1", field_data: { speed: "1G" } },
      ]);
      expect([...templateReads].sort()).toEqual(["pt-1", "tmpl-1"]);
      // Everything is read before anything is written: the ports, then every
      // template, then the device create, then the port creates.
      const postDevice = events.indexOf("POST device");
      const templateGets = events.flatMap((event, i) => (event.startsWith("GET template ") ? [i] : []));
      expect(postDevice).toBeGreaterThan(-1);
      expect(templateGets).toHaveLength(2);
      for (const at of templateGets) expect(at).toBeLessThan(postDevice);
      expect(events.indexOf("GET ports")).toBeLessThan(Math.min(...templateGets));
      expect(events.slice(postDevice)).toEqual(["POST device", "POST port eth0", "POST port eth1"]);
      expect(toast).toEqual({
        kind: "success",
        text:
          "Device duplicated with 2 port(s). Values with no template field were left out: " +
          `port ${iso("eth0")}: ${iso("Speed")}, ${iso("duplex")}.`,
        options: UNTIL_DISMISSED,
      });
    });

    it("leaves untyped keys out of the device and its ports together and names both", async () => {
      const { sent } = serveCopy({
        deviceFieldData: { host: "h1", password: "old" },
        ports: [sourcePort("p1", "eth0", { speed: "10G", duplex: "full" })],
      });
      const toast = await duplicate();
      expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1" }]);
      expect(sent.ports.map((b) => b.field_data)).toEqual([{ speed: "10G" }]);
      expect(toast.text).toBe(
        "Device duplicated with 1 port(s). Values with no template field were left out: " +
          `the device: ${iso("password")}; port ${iso("eth0")}: ${iso("duplex")}.`,
      );
    });

    it("bounds the list of keys left out, per device or port and in all", async () => {
      const ports = ["eth0", "eth1", "eth2", "eth3"].map((name, i) =>
        sourcePort(`p${i}`, name, { speed: "1G", a: 1, b: 2, c: 3, d: 4 }),
      );
      serveCopy({ deviceFieldData: { host: "h1", k1: 1, k2: 2, k3: 3, k4: 4, k5: 5 }, ports });
      const toast = await duplicate();
      expect(toast.text).toBe(
        "Device duplicated with 4 port(s). Values with no template field were left out: " +
          `the device: ${iso("k1")}, ${iso("k2")}, ${iso("k3")}, and 2 more; ` +
          `port ${iso("eth0")}: ${iso("a")}, ${iso("b")}, ${iso("c")}, and 1 more; ` +
          `port ${iso("eth1")}: ${iso("a")}, ${iso("b")}, ${iso("c")}, and 1 more; and 2 more.`,
      );
    });

    it("sends a port's values as stored when its template cannot be read, and names the refusal", async () => {
      const { sent } = serveCopy({
        deviceFieldData: { host: "h1" },
        ports: [
          sourcePort("p1", "eth0", { speed: "10G", duplex: "full" }),
          sourcePort("p2", "eth1", { speed: "1G" }),
        ],
        portTemplate: "fails",
      });
      const toast = await duplicate();
      expect(sent.ports.map((b) => b.field_data)).toEqual([
        { speed: "10G", duplex: "full" },
        { speed: "1G" },
      ]);
      expect(toast).toEqual({
        kind: "error",
        text: `Device duplicated, but 1 of 2 port(s) failed to copy: ${iso("eth0")} (${iso("Unknown fields: duplex")}).`,
        options: UNTIL_DISMISSED,
      });
    });

    it("names a port refused for another reason with its reason, never as keys left out", async () => {
      const { sent } = serveCopy({
        deviceFieldData: { host: "h1" },
        ports: [sourcePort("p1", "eth0", { speed: "10G", duplex: "full" })],
      });
      server.use(
        http.post("/api/inventory/devices/new-device-id/ports", async ({ request }) => {
          sent.ports.push((await request.json()) as Record<string, unknown>);
          return HttpResponse.json({ detail: "Required field missing: mtu" }, { status: 422 });
        }),
      );
      const toast = await duplicate();
      expect(sent.ports.map((b) => b.field_data)).toEqual([{ speed: "10G" }]);
      expect(toast).toEqual({
        kind: "error",
        text: `Device duplicated, but 1 of 1 port(s) failed to copy: ${iso("eth0")} (${iso("Required field missing: mtu")}).`,
        options: UNTIL_DISMISSED,
      });
    });

    it("sends the device's values as stored when its template cannot be read, and shows the refusal", async () => {
      const { sent } = serveCopy({
        deviceFieldData: { host: "h1", password: "old" },
        deviceTemplate: "fails",
      });
      const toast = await duplicate();
      expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1", password: "old" }]);
      expect(sent.ports).toEqual([]);
      expect(toast).toEqual({ kind: "error", text: "Unknown fields: password", options: undefined });
    });

    it("shows a 422 list's entries for a device create refused for another reason", async () => {
      serveCopy({ deviceFieldData: { host: "h1" } });
      server.use(
        http.post("/api/inventory/devices", () =>
          HttpResponse.json(
            { detail: [{ type: "missing", loc: ["body", "name"], msg: "Field required", input: null }] },
            { status: 422 },
          ),
        ),
      );
      const toast = await duplicate();
      expect(toast).toEqual({ kind: "error", text: "name: Field required", options: undefined });
    });

    it("sends the values as stored when a template read answers sections that are not a list", async () => {
      const { sent } = serveCopy({
        deviceFieldData: { host: "h1", password: "old" },
        deviceTemplate: { sections: null },
      });
      const toast = await duplicate();
      expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1", password: "old" }]);
      expect(toast).toEqual({ kind: "error", text: "Unknown fields: password", options: undefined });
    });

    it("sends a port's values as stored when its template's sections hold a non-object", async () => {
      const { sent } = serveCopy({
        deviceFieldData: { host: "h1" },
        ports: [sourcePort("p1", "eth0", { speed: "10G", duplex: "full" })],
        portTemplate: { sections: [null, ...PORT_SECTIONS] },
      });
      const toast = await duplicate();
      expect(sent.device.map((b) => b.field_data)).toEqual([{ host: "h1" }]);
      expect(sent.ports.map((b) => b.field_data)).toEqual([{ speed: "10G", duplex: "full" }]);
      expect(toast).toEqual({
        kind: "error",
        text: `Device duplicated, but 1 of 1 port(s) failed to copy: ${iso("eth0")} (${iso("Unknown fields: duplex")}).`,
        options: UNTIL_DISMISSED,
      });
    });

    it("isolates a port name holding a direction control in the toast", async () => {
      const name = "eth\u202E0";
      serveCopy({
        deviceFieldData: { host: "h1" },
        ports: [sourcePort("p1", name, { speed: "10G", "\u202Eduplex": "full" })],
      });
      const toast = await duplicate();
      expect(toast).toEqual({
        kind: "success",
        text:
          "Device duplicated with 1 port(s). Values with no template field were left out: " +
          `port ${iso(name)}: ${iso("\u202Eduplex")}.`,
        options: UNTIL_DISMISSED,
      });
    });

    it("copies nothing when the device's own field data is not an object, and says why", async () => {
      const { sent } = serveCopy({ deviceFieldData: null as unknown as Record<string, unknown> });
      const toast = await duplicate();
      expect(sent.device).toEqual([]);
      expect(toast).toEqual({
        kind: "error",
        text: "Could not read the device's values, so nothing was copied. The server's answer could not be read.",
        options: undefined,
      });
    });

    it.each([
      ["an object", { items: [] }],
      ["null", null],
      ["a list holding a port with no name", [{ id: "p1", template_id: "pt-1", field_data: {} }]],
      ["a list holding a port whose field data is null", [{ id: "p1", name: "eth0", template_id: "pt-1", field_data: null }]],
    ])("copies nothing when the ports answer is %s, and says why", async (_kind, answer) => {
      const { sent, templateReads } = serveCopy({ deviceFieldData: { host: "h1" } });
      server.use(http.get(`/api/inventory/devices/${SRC}/ports`, () => HttpResponse.json(answer)));
      const toast = await duplicate();
      expect(sent.device).toEqual([]);
      expect(templateReads).toEqual([]);
      expect(toast).toEqual({
        kind: "error",
        text: "Could not read the device's ports, so nothing was copied. The server's answer could not be read.",
        options: undefined,
      });
    });

    it("copies nothing when the ports cannot be read, and says why", async () => {
      const { sent, templateReads } = serveCopy({ deviceFieldData: { host: "h1" } });
      server.use(
        http.get(`/api/inventory/devices/${SRC}/ports`, () =>
          HttpResponse.json({ detail: "ports unavailable" }, { status: 503 }),
        ),
      );
      const toast = await duplicate();
      expect(sent.device).toEqual([]);
      expect(templateReads).toEqual([]);
      expect(toast).toEqual({
        kind: "error",
        text: "Could not read the device's ports, so nothing was copied. ports unavailable",
        options: undefined,
      });
    });
  });

  describe("column filters (issue #842)", () => {
    const tmplA = "11111111-aaaa-bbbb-cccc-000000000001";
    const tmplB = "11111111-aaaa-bbbb-cccc-000000000002";
    const idA = "aaaaaaaa-1111-2222-3333-444444444444";
    const idB = "bbbbbbbb-1111-2222-3333-444444444444";

    function makeTemplate(id: string, name: string, vendor = "", model = "") {
      return { id, name, template_type: "device", vendor, model };
    }

    // Records the query string of every list request (the all-names walker also
    // hits this route, with limit=500, so tests filter on limit=50).
    function setup(opts: { total?: number; items?: unknown[] } = {}) {
      const requests: URLSearchParams[] = [];
      server.use(
        http.get("/api/inventory/templates", () =>
          HttpResponse.json({
            items: [makeTemplate(tmplA, "Switch-A", "Acme", "S1"), makeTemplate(tmplB, "Router-B")],
            total: 2,
            skip: 0,
            limit: 500,
          }),
        ),
        http.get("/api/inventory/devices", ({ request }) => {
          const params = new URL(request.url).searchParams;
          if (params.get("limit") === "50") requests.push(params);
          return HttpResponse.json({
            items: opts.items ?? [makeDevice({ id: idA, name: "dev-a" })],
            total: opts.total ?? 1,
            skip: Number(params.get("skip") ?? 0),
            limit: 50,
          });
        }),
        http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
      return requests;
    }

    const last = (r: URLSearchParams[]) => r[r.length - 1];

    async function ready() {
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      // The Template filter fills once the template list answers.
      await waitFor(() =>
        expect(
          screen.getByRole("option", { name: (_name, element) => (element as HTMLOptionElement).value === tmplA }),
        ).toBeInTheDocument(),
      );
    }

    const pick = (label: string, value: string) =>
      fireEvent.change(screen.getByLabelText(label), { target: { value } });

    it("holds the search and the three filters in the Filters region, ahead of the table (issue #957)", async () => {
      setup();
      await ready();
      const region = screen.getByRole("region", { name: "Filters" });
      const panel = within(region);
      expect(panel.getByRole("textbox", { name: "Search devices" })).toBeInTheDocument();
      expect(panel.getByRole("combobox", { name: "Status" })).toBeInTheDocument();
      expect(panel.getByRole("combobox", { name: "Template" })).toBeInTheDocument();
      expect(panel.getByRole("combobox", { name: "Topology" })).toBeInTheDocument();
      const table = screen.getByRole("table");
      expect(region.compareDocumentPosition(table) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    });

    it("sends no filter parameter at All, and labels templates with vendor and model", async () => {
      const requests = setup();
      await ready();
      const p = requests[0];
      expect(p.has("status")).toBe(false);
      expect(p.has("template_id")).toBe(false);
      expect(p.has("topology_type")).toBe(false);
      expect(p.has("search")).toBe(false);
      // Each name, vendor, and model is isolated (issue #1854); an empty vendor
      // and model add no parenthesis.
      const template = within(screen.getByRole("combobox", { name: "Template" }));
      expect(template.getByRole("option", { name: "\u2068Switch-A\u2069 (\u2068Acme\u2069 \u2068S1\u2069)" })).toHaveValue(tmplA);
      expect(template.getByRole("option", { name: "\u2068Router-B\u2069" })).toHaveValue(tmplB);
      expect(screen.queryByText("Clear filters")).not.toBeInTheDocument();
    });

    it("each filter sends its own parameter, and All removes it again", async () => {
      const requests = setup();
      await ready();

      pick("Status", "RESERVED");
      await waitFor(() => expect(last(requests).get("status")).toBe("RESERVED"));
      pick("Template", tmplA);
      await waitFor(() => expect(last(requests).get("template_id")).toBe(tmplA));
      pick("Topology", "CLOUD");
      await waitFor(() => expect(last(requests).get("topology_type")).toBe("CLOUD"));
      expect(last(requests).get("status")).toBe("RESERVED");

      pick("Status", "");
      await waitFor(() => expect(last(requests).has("status")).toBe(false));
      expect(last(requests).get("template_id")).toBe(tmplA);
      expect(last(requests).get("topology_type")).toBe("CLOUD");
    });

    it("composes the filters with the search in one request", async () => {
      const requests = setup();
      await ready();
      pick("Status", "AVAILABLE");
      pick("Template", tmplB);
      fireEvent.change(screen.getByPlaceholderText("Search devices by name..."), {
        target: { value: "edge" },
      });
      await waitFor(() => expect(last(requests).get("search")).toBe("edge"));
      expect(last(requests).get("status")).toBe("AVAILABLE");
      expect(last(requests).get("template_id")).toBe(tmplB);
    });

    it("resets to the first page on a filter change and shows the filtered total", async () => {
      const requests = setup({ total: 150 });
      await ready();
      fireEvent.click(screen.getByText("Next"));
      await waitFor(() => expect(last(requests).get("skip")).toBe("50"));

      pick("Status", "OFFLINE");
      await waitFor(() => expect(last(requests).get("status")).toBe("OFFLINE"));
      expect(last(requests).get("skip")).toBe("0");
      expect(screen.getByText("(150)")).toBeInTheDocument();
    });

    it("persists every field, merges the search write with the filters, and round-trips", async () => {
      setup();
      await ready();
      pick("Status", "MAINTENANCE");
      pick("Template", tmplA);
      pick("Topology", "PHYSICAL");
      fireEvent.change(screen.getByPlaceholderText("Search devices by name..."), {
        target: { value: "abc" },
      });
      await waitFor(() =>
        expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({
          search: "abc",
          status: "MAINTENANCE",
          template_id: tmplA,
          topology_type: "PHYSICAL",
        }),
      );
    });

    it("a filter change made while a search is pending still ends with all fields saved", async () => {
      setup();
      await ready();
      fireEvent.change(screen.getByPlaceholderText("Search devices by name..."), {
        target: { value: "abc" },
      });
      pick("Status", "OFFLINE");
      await waitFor(() =>
        expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({
          search: "abc",
          status: "OFFLINE",
        }),
      );
    });

    it("restores saved filters into the controls and the first request", async () => {
      usePreferencesStore.setState({
        savedFilters: {
          inventory: { search: "dev", status: "RESERVED", template_id: tmplB, topology_type: "CLOUD" },
        },
      });
      const requests = setup();
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      expect(requests).toHaveLength(1);
      expect(Object.fromEntries(requests[0])).toMatchObject({
        search: "dev",
        status: "RESERVED",
        template_id: tmplB,
        topology_type: "CLOUD",
      });
      expect((screen.getByLabelText("Status") as HTMLSelectElement).value).toBe("RESERVED");
      expect((screen.getByLabelText("Template") as HTMLSelectElement).value).toBe(tmplB);
      expect((screen.getByLabelText("Topology") as HTMLSelectElement).value).toBe("CLOUD");
    });

    it("an old saved { search } object keeps working", async () => {
      usePreferencesStore.setState({ savedFilters: { inventory: { search: "old" } } });
      const requests = setup();
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      expect(requests[0].get("search")).toBe("old");
      expect(requests[0].has("status")).toBe(false);
    });

    it("falls back to All for a stale saved status, topology, or template and never sends them", async () => {
      usePreferencesStore.setState({
        savedFilters: {
          inventory: {
            status: "DECOMMISSIONED",
            template_id: "99999999-0000-0000-0000-000000000000",
            topology_type: "HYBRID",
          },
        },
      });
      const requests = setup();
      await ready();
      for (const p of requests) {
        expect(p.has("status")).toBe(false);
        expect(p.has("template_id")).toBe(false);
        expect(p.has("topology_type")).toBe(false);
      }
      expect((screen.getByLabelText("Status") as HTMLSelectElement).value).toBe("");
      expect((screen.getByLabelText("Template") as HTMLSelectElement).value).toBe("");
      expect((screen.getByLabelText("Topology") as HTMLSelectElement).value).toBe("");
    });

    it("a stale saved template is dropped from the next write while other fields persist", async () => {
      usePreferencesStore.setState({
        savedFilters: { inventory: { template_id: "99999999-0000-0000-0000-000000000000" } },
      });
      setup();
      await ready();
      pick("Status", "AVAILABLE");
      await waitFor(() =>
        expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({
          search: "",
          status: "AVAILABLE",
        }),
      );
    });

    it("Clear filters resets every control, the request, and the saved state", async () => {
      const requests = setup();
      await ready();
      pick("Status", "RESERVED");
      pick("Template", tmplA);
      fireEvent.change(screen.getByPlaceholderText("Search devices by name..."), {
        target: { value: "abc" },
      });
      await waitFor(() => expect(last(requests).get("search")).toBe("abc"));

      fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
      await waitFor(() => expect(last(requests).has("search")).toBe(false));
      expect(last(requests).has("status")).toBe(false);
      expect(last(requests).has("template_id")).toBe(false);
      expect((screen.getByPlaceholderText("Search devices by name...") as HTMLInputElement).value).toBe("");
      expect((screen.getByLabelText("Status") as HTMLSelectElement).value).toBe("");
      expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({ search: "" });
      expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
    });

    it("shows a filtered-empty state with a working Clear control, not the no-devices state", async () => {
      server.use(
        http.get("/api/inventory/templates", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
        http.get("/api/inventory/devices", ({ request }) => {
          const filtered = new URL(request.url).searchParams.has("status");
          return HttpResponse.json({
            items: filtered ? [] : [makeDevice({ id: idA, name: "dev-a" })],
            total: filtered ? 0 : 1,
            skip: 0,
            limit: 50,
          });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      pick("Status", "OFFLINE");
      await waitFor(() =>
        expect(screen.getByText(/No devices match the current filters/)).toBeInTheDocument(),
      );
      expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();

      const inRow = within(screen.getByText(/No devices match/).closest("td") as HTMLElement);
      fireEvent.click(inRow.getByRole("button", { name: "Clear filters" }));
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
    });

    // Issue #985: a filter change made while the preferences GET is still in
    // flight. The page builds its write from the unloaded defaults (an empty
    // search); the store must hold it and save it merged over the loaded value.
    it("a filter change made before the preferences load keeps the saved search (issue #985)", async () => {
      let resolveGet!: (value: unknown) => void;
      (getPreferences as unknown as ReturnType<typeof vi.fn>).mockReturnValueOnce(
        new Promise((res) => {
          resolveGet = res;
        }),
      );
      usePreferencesStore.getState().clear();
      const loading = usePreferencesStore.getState().load();
      const requests = setup();
      await ready();
      pick("Status", "OFFLINE");
      _flushPendingPatchForTest();
      expect(patchPreferencesMock).not.toHaveBeenCalled();

      await act(async () => {
        resolveGet({
          user_id: "u",
          saved_filters: { inventory: { search: "foo" } },
          page_sizes: {},
          extras: {},
          updated_at: "",
        });
        await loading;
      });
      await waitFor(() => expect(last(requests).get("search")).toBe("foo"));
      expect(last(requests).get("status")).toBe("OFFLINE");
      expect(
        (screen.getByPlaceholderText("Search devices by name...") as HTMLInputElement).value,
      ).toBe("foo");
      _flushPendingPatchForTest();
      expect(patchPreferencesMock).toHaveBeenCalledTimes(1);
      expect(patchPreferencesMock.mock.calls[0][0].saved_filters).toEqual({
        inventory: { search: "foo", status: "OFFLINE" },
      });
    });

    // Issue #982: the preferences arrive after the first list request, as on a
    // full page reload. A saved search that loads then must apply at once (no
    // 300 ms debounce), and no control touched inside what used to be the
    // debounce window may persist a search the user did not type.
    describe("a saved search that loads after mount (issue #982)", () => {
      const searchBox = () =>
        screen.getByPlaceholderText("Search devices by name...") as HTMLInputElement;
      const saved = () => usePreferencesStore.getState().savedFilters.inventory;
      const loadLate = (inventory: Record<string, unknown>) =>
        act(() => {
          usePreferencesStore.setState({ savedFilters: { inventory } });
        });

      it("a saved search that loads after mount applies at once and survives a filter change", async () => {
        const requests = setup();
        await ready();
        expect(last(requests).has("search")).toBe(false);
        loadLate({ search: "late" });
        // Changed at once, before any 300 ms debounce could run.
        pick("Status", "RESERVED");
        await waitFor(() => expect(last(requests).get("status")).toBe("RESERVED"));
        expect(last(requests).get("search")).toBe("late");
        expect(saved()).toEqual({ search: "late", status: "RESERVED" });
        expect(searchBox().value).toBe("late");
      });

      it.each([
        ["Template", tmplA, { template_id: tmplA }, "template_id"],
        ["Topology", "CLOUD", { topology_type: "CLOUD" }, "topology_type"],
      ])(
        "survives a %s change made at once",
        async (label, value, savedField, param) => {
          const requests = setup();
          await ready();
          loadLate({ search: "late" });
          pick(label, value);
          await waitFor(() => expect(last(requests).get(param)).toBe(value));
          expect(last(requests).get("search")).toBe("late");
          expect(saved()).toEqual({ search: "late", ...savedField });
          expect(searchBox().value).toBe("late");
        },
      );

      it("is sent with the very next list request, before any debounce could fire", async () => {
        const requests = setup();
        await ready();
        const before = requests.length;
        loadLate({ search: "late" });
        // Well under the 300 ms debounce: only an immediate apply can pass this.
        await waitFor(() => expect(requests.length).toBeGreaterThan(before), { timeout: 150 });
        expect(requests[before].get("search")).toBe("late");
      });

      it("writes nothing by itself: no debounce timer is armed on load", async () => {
        setup();
        await ready();
        loadLate({ search: "late", status: "RESERVED" });
        await act(async () => {
          await new Promise((r) => setTimeout(r, 450));
        });
        expect(saved()).toEqual({ search: "late", status: "RESERVED" });
        expect(patchPreferencesMock).not.toHaveBeenCalled();
      });

      it("Clear filters at once clears it, and nothing restores it afterwards", async () => {
        const requests = setup();
        await ready();
        loadLate({ search: "late", status: "RESERVED" });
        fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
        await waitFor(() => expect(last(requests).has("status")).toBe(false));
        expect(last(requests).has("search")).toBe(false);
        expect(saved()).toEqual({ search: "" });
        await act(async () => {
          await new Promise((r) => setTimeout(r, 450));
        });
        expect(saved()).toEqual({ search: "" });
        expect(last(requests).has("search")).toBe(false);
        expect(searchBox().value).toBe("");
      });

      it("typing after the load still debounces, then applies and persists the typed value", async () => {
        const requests = setup();
        await ready();
        loadLate({ search: "late", status: "RESERVED" });
        await waitFor(() => expect(last(requests).get("search")).toBe("late"));
        const count = requests.length;
        fireEvent.change(searchBox(), { target: { value: "typed" } });
        // Nothing is sent or saved for the keystroke itself.
        expect(requests.length).toBe(count);
        expect(saved()).toEqual({ search: "late", status: "RESERVED" });
        await waitFor(() => expect(last(requests).get("search")).toBe("typed"));
        expect(last(requests).get("status")).toBe("RESERVED");
        expect(saved()).toEqual({ search: "typed", status: "RESERVED" });
      });

      it("a saved search equal to empty sends no search and persists empty with a filter change", async () => {
        const requests = setup();
        await ready();
        loadLate({ search: "", topology_type: "PHYSICAL" });
        pick("Status", "OFFLINE");
        await waitFor(() => expect(last(requests).get("status")).toBe("OFFLINE"));
        expect(last(requests).has("search")).toBe(false);
        expect(last(requests).get("topology_type")).toBe("PHYSICAL");
        expect(saved()).toEqual({ search: "", status: "OFFLINE", topology_type: "PHYSICAL" });
        expect(searchBox().value).toBe("");
      });
    });

    it("prunes expansion and clears selection when a filter changes the list", async () => {
      server.use(
        http.get("/api/inventory/templates", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
        http.get("/api/inventory/devices", ({ request }) => {
          const onlyB = new URL(request.url).searchParams.get("status") === "OFFLINE";
          const items = onlyB
            ? [makeDevice({ id: idB, name: "dev-b" })]
            : [makeDevice({ id: idA, name: "dev-a" }), makeDevice({ id: idB, name: "dev-b" })];
          return HttpResponse.json({ items, total: items.length, skip: 0, limit: 50 });
        }),
        http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
        ),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByText("dev-a")).toBeInTheDocument());
      const rowA = screen.getByText("dev-a").closest("tr") as HTMLElement;
      const rowB = screen.getByText("dev-b").closest("tr") as HTMLElement;
      fireEvent.click(within(rowA).getByLabelText("Expand ports"));
      fireEvent.click(within(rowB).getByLabelText("Expand ports"));
      fireEvent.click(within(rowB).getByRole("checkbox"));
      expect(screen.getByText("1 selected")).toBeInTheDocument();

      pick("Status", "OFFLINE");
      await waitFor(() => expect(screen.queryByText("dev-a")).not.toBeInTheDocument());
      expect(screen.queryByText("1 selected")).not.toBeInTheDocument();
      // dev-b stayed listed, so its panel is still open; dev-a's is gone.
      expect(screen.getAllByLabelText("Collapse ports")).toHaveLength(1);
    });
  });

  describe("search", () => {
    it("debounces user input into the query and persists it as a saved filter", async () => {
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const url = new URL(request.url);
          const search = url.searchParams.get("search");
          return HttpResponse.json({
            items: search ? [makeDevice({ name: "found-device" })] : [],
            total: search ? 1 : 0,
            skip: 0,
            limit: 50,
          });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await waitFor(() => expect(screen.getByTestId("inventory-no-devices")).toBeInTheDocument());

      const input = screen.getByPlaceholderText("Search devices by name...");
      fireEvent.change(input, { target: { value: "found" } });

      await waitFor(() => expect(screen.getByText("found-device")).toBeInTheDocument());
      expect(usePreferencesStore.getState().savedFilters.inventory).toEqual({
        search: "found",
      });
    });

    it("does not revert a Next-page click made right after mount (nightly run 33300868733)", async () => {
      // The search-debounce effect used to arm its 300ms setSkip(0) timer on
      // EVERY mount, search unchanged or not. A Next click landing inside
      // that window (setSkip(50)) was then silently clobbered when the
      // leftover mount-timer fired setSkip(0) a moment later:
      // tests/e2e/test_pagination.py::test_inventory_pagination_next_advances_page
      // timed out on a seeded nightly stack this way. Fake timers hold the
      // 300ms window open long enough to click Next before it elapses.
      const requests: { skip: string | null }[] = [];
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const url = new URL(request.url);
          const skip = url.searchParams.get("skip");
          requests.push({ skip });
          return HttpResponse.json({
            items: [makeDevice()],
            total: 150,
            skip: Number(skip ?? 0),
            limit: 50,
          });
        }),
      );

      vi.useFakeTimers();
      renderWithProviders(<InventoryPage />);
      await vi.waitFor(() => expect(screen.getByText("fw-edge-01")).toBeInTheDocument());

      // Click Next well inside the mount-effect's 300ms debounce window.
      await vi.advanceTimersByTimeAsync(50);
      fireEvent.click(screen.getByText("Next"));
      await vi.waitFor(() => expect(requests.some((r) => r.skip === "50")).toBe(true));

      // Now let the leftover mount-timer's deadline pass. It must not have
      // scheduled a setSkip(0) that fires here and reverts the page.
      await vi.advanceTimersByTimeAsync(300);
      expect(requests[requests.length - 1]?.skip).toBe("50");
      expect(screen.getByText("Page 2 of 3")).toBeInTheDocument();
      vi.useRealTimers();
    });
  });
});

describe("InventoryPage keyboard row navigation (issue #1317)", () => {
  const DEVICE_PATH = "/inventory/aaaaaaaa-1111-2222-3333-444444444444";

  function oneDevice() {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: [makeDevice()], total: 1, skip: 0, limit: 50 }),
      ),
    );
  }

  it("Tab reaches the device name link and Enter opens the device page, navigating once", async () => {
    oneDevice();
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<InventoryPage />, "/inventory");
    const link = await screen.findByRole("link", { name: "fw-edge-01" });
    expect(link).toHaveAttribute("href", DEVICE_PATH);

    await tabTo(user, link);
    await user.keyboard("{Enter}");

    await screen.findByTestId("destination");
    // Exactly one navigation: the row's own click handler ignored the click
    // the Enter key dispatched on the link.
    expect(navigations).toEqual([DEVICE_PATH]);
  });

  it("a mouse click on the name link navigates once, not twice", async () => {
    oneDevice();
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<InventoryPage />, "/inventory");
    await user.click(await screen.findByRole("link", { name: "fw-edge-01" }));
    await screen.findByTestId("destination");
    expect(navigations).toEqual([DEVICE_PATH]);
  });

  it("a click elsewhere on the row still opens the device (mouse convenience)", async () => {
    oneDevice();
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<InventoryPage />, "/inventory");
    const row = (await screen.findByRole("link", { name: "fw-edge-01" })).closest("tr") as HTMLElement;
    await user.click(within(row).getByText("FW-3600"));
    await screen.findByTestId("destination");
    expect(navigations).toEqual([DEVICE_PATH]);
  });

  it("clicks on the row checkbox, expand button, and duplicate button do not navigate", async () => {
    oneDevice();
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<InventoryPage />, "/inventory");
    const row = (await screen.findByRole("link", { name: "fw-edge-01" })).closest("tr") as HTMLElement;

    await user.click(within(row).getByRole("checkbox"));
    expect(within(row).getByRole("checkbox")).toBeChecked();
    await user.click(within(row).getByRole("button", { name: "Expand ports" }));
    await user.click(within(row).getByTitle("Duplicate device"));

    expect(navigations).toEqual([]);
  });
});

describe("InventoryPage empty states (issue #1334)", () => {
  function emptyAnswer() {
    return http.get("/api/inventory/devices", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
    );
  }

  it.each([
    ["user", NO_VISIBLE_DEVICES_TEXT],
    ["auditor", NO_VISIBLE_DEVICES_TEXT],
    ["admin", ADMIN_NO_DEVICES_TEXT],
    ["superadmin", ADMIN_NO_DEVICES_TEXT],
  ])("with no filter and an empty answer, a %s reads the copy for that role", async (role, text) => {
    setAuthRole(role);
    server.use(emptyAnswer());
    renderWithProviders(<InventoryPage />);

    const cell = await screen.findByTestId("inventory-no-devices");
    expect(cell.textContent).toBe(text);
    expect(cell.textContent).not.toMatch(/seed/i);
    const link = within(cell).queryByRole("link", { name: "Add Device" });
    if (text === ADMIN_NO_DEVICES_TEXT) {
      expect(link).toHaveAttribute("href", ADD_DEVICE_PATH);
      expect(cell.textContent).not.toContain("device group");
    } else {
      expect(link).not.toBeInTheDocument();
    }
    expect(screen.queryByText(NO_FILTER_MATCH_TEXT)).not.toBeInTheDocument();
  });

  it("with no account loaded, reads the non-admin copy", async () => {
    setAuthRole(null);
    server.use(emptyAnswer());
    renderWithProviders(<InventoryPage />);

    expect((await screen.findByTestId("inventory-no-devices")).textContent).toBe(
      NO_VISIBLE_DEVICES_TEXT,
    );
  });

  it.each(["user", "superadmin"])(
    "a %s whose search matched nothing reads the no-match line, never the role copy",
    async (role) => {
      setAuthRole(role);
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const search = new URL(request.url).searchParams.get("search");
          return HttpResponse.json({
            items: search ? [] : [makeDevice({ name: "dev-a" })],
            total: search ? 0 : 1,
            skip: 0,
            limit: 50,
          });
        }),
      );
      renderWithProviders(<InventoryPage />);
      await screen.findByText("dev-a");

      fireEvent.change(screen.getByPlaceholderText("Search devices by name..."), {
        target: { value: "zzz" },
      });

      await waitFor(() =>
        expect(screen.getByText(NO_FILTER_MATCH_TEXT)).toBeInTheDocument(),
      );
      expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();
      expect(screen.queryByText(NO_VISIBLE_DEVICES_TEXT, { exact: false })).not.toBeInTheDocument();
    },
  );

  it("shows no empty state while the device list is pending", () => {
    setAuthRole("user");
    server.use(
      http.get("/api/inventory/devices", async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderWithProviders(<InventoryPage />);

    expect(screen.getByRole("status")).toBeInTheDocument();
    expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();
    expect(screen.queryByText(NO_VISIBLE_DEVICES_TEXT)).not.toBeInTheDocument();
  });

  it("shows the load error, not the access explanation, to a user whose list fails", async () => {
    setAuthRole("user");
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    renderWithProviders(<InventoryPage />);

    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Could not load devices. boom"),
    );
    expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();
  });

  it("while cleared filters load, the previous filters' empty answer does not read as no devices", async () => {
    // The saved filter makes the first answer a filtered, empty one. Clearing
    // the filters asks again unfiltered; until that answer arrives the page
    // shows the previous one (keepPreviousData), which is no evidence that the
    // viewer has no devices.
    usePreferencesStore.setState({ savedFilters: { inventory: { status: "OFFLINE" } } });
    let releaseUnfiltered: () => void = () => {};
    const unfilteredGate = new Promise<void>((resolve) => {
      releaseUnfiltered = resolve;
    });
    server.use(
      http.get("/api/inventory/devices", async ({ request }) => {
        if (new URL(request.url).searchParams.has("status")) {
          return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 });
        }
        await unfilteredGate;
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 });
      }),
    );
    renderWithProviders(<InventoryPage />);
    await screen.findByText(NO_FILTER_MATCH_TEXT);

    const inRow = within(screen.getByText(NO_FILTER_MATCH_TEXT).closest("td") as HTMLElement);
    fireEvent.click(inRow.getByRole("button", { name: "Clear filters" }));

    await waitFor(() => expect(screen.getByText("Loading devices...")).toBeInTheDocument());
    expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();
    expect(screen.queryByText(NO_FILTER_MATCH_TEXT)).not.toBeInTheDocument();

    releaseUnfiltered();
    expect((await screen.findByTestId("inventory-no-devices")).textContent).toBe(
      ADMIN_NO_DEVICES_TEXT,
    );
  });

  it("a page past the last row says so and offers the first page, never no devices", async () => {
    setAuthRole("user");
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const skip = Number(new URL(request.url).searchParams.get("skip") ?? 0);
        return HttpResponse.json({
          items: skip === 0 ? [makeDevice({ name: "dev-a" })] : [],
          total: 60,
          skip,
          limit: 50,
        });
      }),
    );
    renderWithProviders(<InventoryPage />);
    await screen.findByText("dev-a");

    fireEvent.click(screen.getByText("Next"));

    await waitFor(() =>
      expect(screen.getByText(NO_DEVICES_ON_PAGE_TEXT, { exact: false })).toBeInTheDocument(),
    );
    expect(screen.queryByTestId("inventory-no-devices")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Go to the first page" }));
    expect(await screen.findByText("dev-a")).toBeInTheDocument();
  });
});
