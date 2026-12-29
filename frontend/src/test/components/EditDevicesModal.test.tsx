import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider, focusManager } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from "vitest";

const { toastError, toastSuccess } = vi.hoisted(() => ({
  toastError: vi.fn(),
  toastSuccess: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: { error: toastError, success: toastSuccess },
}));

beforeAll(() => {
  // jsdom has no real dialog. Toggle the open attribute so descendants stay in
  // the accessibility tree; a dialog without open is hidden and getByRole fails.
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { tabTo } from "../rowNavigationHarness";
import { EditDevicesModal } from "@/components/reservations/EditDevicesModal";
import { useAuthStore } from "@/stores/authStore";
import type { Reservation } from "@/types/reservation.types";

const RESERVATION: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: "user-1",
  owner_name: "alice",
  device_ids: ["d-1", "d-2"],
  topology_id: "topo-1",
  topology_type: "PHYSICAL",
  purpose: "fw test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-30T00:00:00Z",
};

// useAllDeviceNames walks /inventory/devices with no filters (limit 500); the
// modal also calls usePaginatedDevices with status/topology filters (limit 50).
// Both hit the same path, so handlers branch on the limit query param.
function makeDevice(id: string, name: string, templateName: string) {
  return {
    id,
    name,
    template_id: "tpl-1",
    template_name: templateName,
    template_icon: null,
    template_vendor: null,
    template_model: null,
    template_part_number: null,
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    field_data: {},
    exclusive: false,
    driver_id: null,
    driver_name: null,
    connection_type: null,
    created_at: "2026-05-30T00:00:00Z",
    updated_at: "2026-05-30T00:00:00Z",
    created_by: null,
    created_by_name: null,
    modified_by: null,
    modified_by_name: null,
    poll_interval_seconds: null,
    resolved_poll_interval_seconds: null,
  };
}

const NAME_MAP = [makeDevice("d-1", "router-alpha", "tpl"), makeDevice("d-2", "router-beta", "tpl")];

const AVAILABLE = [
  makeDevice("d-3", "switch-gamma", "Cisco 9300"),
  makeDevice("d-1", "router-alpha", "tpl"),
];

function devicesHandler(available = AVAILABLE) {
  return http.get("/api/inventory/devices", ({ request }) => {
    const url = new URL(request.url);
    const limit = url.searchParams.get("limit");
    // limit=500 is the all-names walk; limit=50 is the available-devices query.
    if (limit === "500") {
      return HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 });
    }
    return HttpResponse.json({ items: available, total: available.length, skip: 0, limit: 50 });
  });
}

function renderModal(
  overrides: Partial<{
    onClose: () => void;
    onUpdated: () => void;
    reservation: Reservation;
    client: QueryClient;
  }> = {},
) {
  const client =
    overrides.client ??
    createQueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
  const onClose = overrides.onClose ?? vi.fn();
  const onUpdated = overrides.onUpdated ?? vi.fn();
  const utils = render(
    <ProvidersWrapper client={client}>
      <EditDevicesModal
        reservation={overrides.reservation ?? RESERVATION}
        open={true}
        onClose={onClose}
        onUpdated={onUpdated}
      />
    </ProvidersWrapper>,
  );
  return { ...utils, onClose, onUpdated, client };
}

function ProvidersWrapper({ client, children }: { client: QueryClient; children: ReactNode }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

beforeEach(() => {
  toastError.mockClear();
  toastSuccess.mockClear();
  server.use(devicesHandler());
});

describe("EditDevicesModal", () => {
  it("renders the selected devices with their resolved names and count", async () => {
    renderModal();
    expect(screen.getByText("Edit Reservation Devices")).toBeInTheDocument();
    expect(screen.getByText("Selected Devices (2)")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());
    expect(screen.getByText("router-beta")).toBeInTheDocument();
  });

  it("lists available devices excluding ones already selected", async () => {
    renderModal();
    // d-3 is available and not selected, so it shows; d-1 is available but
    // already selected, so it is filtered out of the add list.
    await waitFor(() => expect(screen.getByText("switch-gamma")).toBeInTheDocument());
    expect(screen.getByText("Cisco 9300")).toBeInTheDocument();
    expect(screen.queryByText("Add")).toBeInTheDocument();
    // d-1's row in the selected list exists, but it is not offered as an add row.
    expect(screen.getAllByText("router-alpha")).toHaveLength(1);
  });

  it("shows an empty state when no available devices are returned", async () => {
    server.use(devicesHandler([]));
    renderModal();
    await waitFor(() =>
      expect(screen.getByText("No available devices found")).toBeInTheDocument(),
    );
  });

  describe("more candidates than one page (issue #1590)", () => {
    // The server holds 120 candidates for the search; the modal asks for one
    // page of 50 and says the rest exist, and how to reach them.
    const MANY = Array.from({ length: 50 }, (_, i) => makeDevice(`m-${i}`, `lab-node-${i}`, "tpl"));

    function cappedHandler(total: number, asked: URLSearchParams[]) {
      return http.get("/api/inventory/devices", ({ request }) => {
        const params = new URL(request.url).searchParams;
        if (params.get("limit") === "500") {
          return HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 });
        }
        asked.push(params);
        return HttpResponse.json({ items: MANY, total, skip: 0, limit: 50 });
      });
    }

    it("lists the page and says how many more match, asking for one page of 50", async () => {
      const asked: URLSearchParams[] = [];
      server.use(cappedHandler(120, asked));
      renderModal();
      expect(await screen.findByText("lab-node-49")).toBeInTheDocument();
      expect(screen.getAllByRole("button", { name: /^Add lab-node-/ })).toHaveLength(50);
      expect(
        screen.getByText(
          "Matching devices not listed: 70. Type more of the name to narrow the list.",
        ),
      ).toBeInTheDocument();
      expect(asked.length).toBeGreaterThan(0);
      for (const params of asked) {
        expect(params.get("skip")).toBe("0");
        expect(params.get("limit")).toBe("50");
      }
    });

    it("counts past the page the server returned, not the rows left after hiding selected ones", async () => {
      // Three of the page's 50 are already selected, so the Add list draws 47;
      // the notice still counts the 70 the server holds past its page of 50.
      const selected = ["m-0", "m-1", "m-2"];
      server.use(cappedHandler(120, []));
      renderModal({ reservation: { ...RESERVATION, device_ids: selected } });
      expect(await screen.findByText("lab-node-49")).toBeInTheDocument();
      expect(screen.getAllByRole("button", { name: /^Add lab-node-/ })).toHaveLength(47);
      expect(
        screen.getByText(
          "Matching devices not listed: 70. Type more of the name to narrow the list.",
        ),
      ).toBeInTheDocument();
    });

    it("a failed refresh keeps the rows under a refresh notice, with no alert", async () => {
      server.use(cappedHandler(50, []));
      const { client } = renderModal();
      expect(await screen.findByText("lab-node-49")).toBeInTheDocument();

      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          if (new URL(request.url).searchParams.get("limit") === "500") {
            return HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 });
          }
          return HttpResponse.json({ detail: "inventory is restarting" }, { status: 503 });
        }),
      );
      await client.invalidateQueries({ queryKey: ["devices"] });

      // The dialog's other status region is the selection count.
      const notice = await screen.findByText(/^Could not refresh available devices\./);
      expect(notice.closest('[role="status"]')).toHaveTextContent(
        "Could not refresh available devices. inventory is restarting",
      );
      expect(screen.getAllByRole("button", { name: /^Add lab-node-/ })).toHaveLength(50);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("while a new search is on its way, the previous rows stay and the notice is hidden", async () => {
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          const params = new URL(request.url).searchParams;
          if (params.get("limit") === "500") {
            return HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 });
          }
          // The unfiltered list answers 50 of 120; a search never answers.
          if (params.get("search")) return new Promise<never>(() => {});
          return HttpResponse.json({ items: MANY, total: 120, skip: 0, limit: 50 });
        }),
      );
      renderModal();
      expect(await screen.findByText(/^Matching devices not listed: 70\./)).toBeInTheDocument();

      fireEvent.change(screen.getByRole("textbox", { name: "Search available devices" }), {
        target: { value: "lab-node-4" },
      });
      await waitFor(() =>
        expect(screen.queryByText(/Matching devices not listed:/)).not.toBeInTheDocument(),
      );
      expect(screen.getAllByRole("button", { name: /^Add lab-node-/ })).toHaveLength(50);
    });

    it("says nothing more when the page holds every match", async () => {
      server.use(cappedHandler(50, []));
      renderModal();
      expect(await screen.findByText("lab-node-49")).toBeInTheDocument();
      expect(screen.queryByText(/Matching devices not listed:/)).not.toBeInTheDocument();
    });

    it("a failed read shows the load error and no notice", async () => {
      server.use(
        http.get("/api/inventory/devices", ({ request }) => {
          if (new URL(request.url).searchParams.get("limit") === "500") {
            return HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 });
          }
          return HttpResponse.json({ detail: "inventory is restarting" }, { status: 500 });
        }),
      );
      renderModal();
      expect(await screen.findByRole("alert")).toHaveTextContent(
        "Could not load available devices. inventory is restarting",
      );
      expect(screen.queryByText("No available devices found")).not.toBeInTheDocument();
      expect(screen.queryByText(/Matching devices not listed:/)).not.toBeInTheDocument();
    });
  });

  it("disables Save until the selection changes", async () => {
    renderModal();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());
    const save = screen.getByRole("button", { name: "Save Changes" });
    expect(save).toBeDisabled();

    // Removing a selected device is a change, so Save enables.
    const removeButtons = screen.getAllByRole("button", { name: "Remove" });
    fireEvent.click(removeButtons[0]);
    expect(screen.getByText("Selected Devices (1)")).toBeInTheDocument();
    expect(save).toBeEnabled();
  });

  it("adds an available device to the selection on click", async () => {
    renderModal();
    const addRow = await screen.findByText("switch-gamma");
    fireEvent.click(addRow);
    expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();
    // Once selected, it is removed from the add list.
    await waitFor(() => expect(screen.queryByText("Cisco 9300")).not.toBeInTheDocument());
  });

  it("blocks saving an empty selection with an error toast", async () => {
    renderModal();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());
    const removeButtons = screen.getAllByRole("button", { name: "Remove" });
    fireEvent.click(removeButtons[0]);
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    expect(screen.getByText("Selected Devices (0)")).toBeInTheDocument();
    expect(screen.getByText("No devices selected")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    expect(toastError).toHaveBeenCalledWith("At least one device must be selected");
  });

  it("patches the reservation and notifies on a successful save", async () => {
    let patchedBody: { device_ids?: string[] } | null = null;
    server.use(
      http.patch("/api/reservations/:id", async ({ request }) => {
        patchedBody = (await request.json()) as { device_ids?: string[] };
        return HttpResponse.json({ ...RESERVATION, device_ids: patchedBody.device_ids });
      }),
    );
    const { onClose, onUpdated } = renderModal();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());

    fireEvent.click(await screen.findByText("switch-gamma"));
    expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Reservation devices updated"),
    );
    const sent = patchedBody as { device_ids?: string[] } | null;
    expect(sent?.device_ids).toEqual(expect.arrayContaining(["d-1", "d-2", "d-3"]));
    expect(onUpdated).toHaveBeenCalledTimes(1);
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("names a device the server did not find, not by its id (issue #2152)", async () => {
    server.use(
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          { detail: "Device d-1 not found in inventory", missing_device_ids: ["d-1", "d-gone"] },
          { status: 400 },
        ),
      ),
    );
    renderModal();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());
    fireEvent.click(await screen.findByText("switch-gamma"));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError.mock.calls[0][0]).toBe(
      "Update refused: 2 devices were not found. Each was deleted, or you cannot see it.\n\u2068router-alpha\u2069\nUnknown device",
    );
  });

  it("surfaces a server error as a toast without closing", async () => {
    server.use(
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json({ detail: "conflict" }, { status: 409 }),
      ),
    );
    const { onClose, onUpdated } = renderModal();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());

    fireEvent.click(await screen.findByText("switch-gamma"));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("conflict"));
    expect(onUpdated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("says that nothing was changed when a service HERD needs did not answer", async () => {
    server.use(
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          { detail: "Failed to contact cabling service: ConnectError" },
          { status: 503 },
        ),
      ),
    );
    const { onClose, onUpdated } = renderModal();
    await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());

    fireEvent.click(await screen.findByText("switch-gamma"));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "The reservation was not changed. Try again in a minute. Reason: Failed to contact cabling service: ConnectError",
      ),
    );
    // The choice stays on the screen, to be saved again.
    expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();
    expect(onUpdated).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });
});

describe("EditDevicesModal keyboard and names (issue #1405)", () => {
  // Activation toggles membership, so a row whose click fired twice would add
  // the device and take it out again: a count of 3 proves exactly one toggle.
  it.each([
    ["Enter", "{Enter}"],
    ["Space", " "],
  ])("Tab reaches the Add control and %s adds the device once", async (_label, key) => {
    const user = userEvent.setup();
    renderModal();
    const add = await screen.findByRole("button", { name: "Add switch-gamma" });
    await tabTo(user, add);
    await user.keyboard(key);
    expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add switch-gamma" })).not.toBeInTheDocument();
  });

  it("a click on the Add control adds the device once", async () => {
    const user = userEvent.setup();
    renderModal();
    await user.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();
  });

  it("describes each Add control with the template its row shows", async () => {
    renderModal();
    const add = await screen.findByRole("button", { name: "Add switch-gamma" });
    expect(add).toHaveAccessibleDescription("Cisco 9300");
  });

  it("announces the new count in a polite status region after an add", async () => {
    const user = userEvent.setup();
    renderModal();
    await user.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    const status = screen.getByRole("status");
    expect(status).toHaveAttribute("aria-live", "polite");
    expect(status).toHaveTextContent("Selected Devices (3)");
  });

  describe("focus after an add or remove (WCAG 2.4.3)", () => {
    // Three addable rows (d-1 is listed but already selected, so filtered out).
    const THREE = [
      makeDevice("d-3", "switch-gamma", "Cisco 9300"),
      makeDevice("d-1", "router-alpha", "tpl"),
      makeDevice("d-4", "switch-delta", "Cisco 9300"),
      makeDevice("d-5", "switch-eps", "Cisco 9300"),
    ];

    async function addByKeyboard(name: string) {
      const user = userEvent.setup();
      const add = await screen.findByRole("button", { name: `Add ${name}` });
      await tabTo(user, add);
      await user.keyboard("{Enter}");
      return user;
    }

    it.each([
      ["the first row", "switch-gamma", "Add switch-delta"],
      ["a middle row", "switch-delta", "Add switch-eps"],
      ["the last row, to the previous one", "switch-eps", "Add switch-delta"],
    ])("adding %s moves focus to the row that takes its place", async (_label, added, expected) => {
      server.use(devicesHandler(THREE));
      renderModal();
      await addByKeyboard(added);
      expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();
      expect(document.activeElement).toBe(screen.getByRole("button", { name: expected }));
    });

    it("adding the only row moves focus to the search box", async () => {
      renderModal();
      await addByKeyboard("switch-gamma");
      expect(document.activeElement).toBe(
        screen.getByRole("textbox", { name: "Search available devices" }),
      );
    });

    it("repeated Enter alone adds consecutive devices", async () => {
      server.use(devicesHandler(THREE));
      renderModal();
      const user = await addByKeyboard("switch-gamma");
      await user.keyboard("{Enter}");
      await user.keyboard("{Enter}");
      expect(screen.getByText("Selected Devices (5)")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /^Add / })).not.toBeInTheDocument();
      expect(document.activeElement).toBe(
        screen.getByRole("textbox", { name: "Search available devices" }),
      );
    });

    it("removing moves focus to the next Remove, then the previous, then the search box", async () => {
      const user = userEvent.setup();
      server.use(devicesHandler([]));
      renderModal({ reservation: { ...RESERVATION, device_ids: ["d-1", "d-2", "d-6"] } });
      await waitFor(() => expect(screen.getByText("router-alpha")).toBeInTheDocument());

      // Remove the first of three: the next one takes its place.
      let removes = screen.getAllByRole("button", { name: "Remove" });
      await tabTo(user, removes[0]);
      await user.keyboard("{Enter}");
      removes = screen.getAllByRole("button", { name: "Remove" });
      expect(removes).toHaveLength(2);
      expect(document.activeElement).toBe(removes[0]);

      // Remove the last of two: focus steps back to the previous one.
      await tabTo(user, removes[1]);
      await user.keyboard("{Enter}");
      removes = screen.getAllByRole("button", { name: "Remove" });
      expect(removes).toHaveLength(1);
      expect(document.activeElement).toBe(removes[0]);

      // Remove the only one: nothing is left in the list, so the search box.
      await user.keyboard("{Enter}");
      expect(screen.getByText("Selected Devices (0)")).toBeInTheDocument();
      expect(document.activeElement).toBe(
        screen.getByRole("textbox", { name: "Search available devices" }),
      );
    });
  });

  it("names the available-devices search box", async () => {
    renderModal();
    await screen.findByText("switch-gamma");
    expect(screen.getByRole("textbox", { name: "Search available devices" })).toBeInTheDocument();
  });
});

describe("EditDevicesModal candidate list (issue #999)", () => {
  function captureCandidateQuery() {
    const seen: URLSearchParams[] = [];
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const url = new URL(request.url);
        if (url.searchParams.get("limit") === "500") {
          return HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 });
        }
        seen.push(url.searchParams);
        return HttpResponse.json({ items: AVAILABLE, total: AVAILABLE.length, skip: 0, limit: 50 });
      }),
    );
    return seen;
  }

  it("does not filter candidates by current status on a PENDING reservation", async () => {
    const seen = captureCandidateQuery();
    renderModal({ reservation: { ...RESERVATION, status: "PENDING" } });
    await screen.findByText("switch-gamma");
    expect(seen.length).toBeGreaterThan(0);
    for (const params of seen) {
      expect(params.has("status")).toBe(false);
      expect(params.get("topology_type")).toBe("PHYSICAL");
    }
  });

  it("still asks only for AVAILABLE candidates on an ACTIVE reservation", async () => {
    const seen = captureCandidateQuery();
    renderModal();
    await screen.findByText("switch-gamma");
    expect(seen.length).toBeGreaterThan(0);
    for (const params of seen) {
      expect(params.get("status")).toBe("AVAILABLE");
    }
  });
});

// Issue #1939: a device another booking holds in the reservation's window is
// shown busy with when it is free again and cannot be added; the check is
// advice, so a failed one never blocks Save. Times are rendered in the
// viewer's zone, and every expectation is computed with the same
// toLocaleString, so the suite passes under any TZ.
describe("EditDevicesModal availability over the reservation's window (issue #1939)", () => {
  // The clock is fixed before FUTURE starts, so the fixture stays in the
  // future whatever day the suite runs. Only Date is faked: the request mocks
  // and waitFor keep real timers.
  const NOW = "2029-06-01T00:00:00.000Z";
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(NOW));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  // A PENDING reservation wholly in the future: the window a device add is
  // judged in is exactly [start, end) (RES-PATCH-9).
  const FUTURE: Reservation = {
    ...RESERVATION,
    status: "PENDING",
    start_time: "2030-01-01T00:00:00Z",
    end_time: "2030-01-08T00:00:00Z",
  };
  const FREE_AT = "2030-01-03T06:00:00Z";
  const FREE_FROM = `free from ${new Date(FREE_AT).toLocaleString()}`;
  // Matches the innermost element whose whole text is `text`, so the phrase is
  // found however the markup wraps its time.
  const wholeText = (text: string) => (_: string, el: Element | null) =>
    el !== null &&
    el.textContent === text &&
    Array.from(el.children).every((child) => child.textContent !== text);

  const CANDIDATES = [
    makeDevice("d-3", "switch-gamma", "Cisco 9300"),
    makeDevice("d-4", "switch-delta", "Cisco 9300"),
    makeDevice("d-5", "switch-eps", "Cisco 9300"),
  ];
  const NAMES = [...NAME_MAP, ...CANDIDATES];

  function devices() {
    return http.get("/api/inventory/devices", ({ request }) => {
      if (new URL(request.url).searchParams.get("limit") === "500") {
        return HttpResponse.json({ items: NAMES, total: NAMES.length, skip: 0, limit: 500 });
      }
      return HttpResponse.json({ items: CANDIDATES, total: CANDIDATES.length, skip: 0, limit: 50 });
    });
  }

  function entry(id: string, busy: boolean, lowerBound = false) {
    return {
      device_id: id,
      exclusive: true,
      free: !busy,
      free_at: busy ? FREE_AT : null,
      free_at_is_lower_bound: busy && lowerBound,
      busy: busy ? [{ start_time: "2029-12-31T00:00:00Z", end_time: FREE_AT }] : [],
    };
  }

  type AvailabilityBody = {
    device_ids: string[];
    start_time: string;
    end_time: string;
    exclude_reservation_id?: string;
  };

  function availability(busy: Record<string, boolean>, bodies: AvailabilityBody[] = []) {
    return http.post("/api/reservations/availability", async ({ request }) => {
      const body = (await request.json()) as AvailabilityBody;
      bodies.push(body);
      return HttpResponse.json({
        start_time: body.start_time,
        end_time: body.end_time,
        devices: body.device_ids.map((id) => entry(id, id in busy, busy[id])),
      });
    });
  }

  it("asks over [start, end) for the candidates the reservation does not hold, excluding itself", async () => {
    const bodies: AvailabilityBody[] = [];
    server.use(devices(), availability({}, bodies));
    renderModal({ reservation: FUTURE });
    await waitFor(() => expect(bodies.length).toBeGreaterThan(0));
    expect(bodies[0]).toEqual({
      device_ids: ["d-3", "d-4", "d-5"],
      // As stored (issue #1970).
      start_time: "2030-01-01T00:00:00Z",
      end_time: "2030-01-08T00:00:00Z",
      exclude_reservation_id: FUTURE.id,
    });
  });

  it("on an ACTIVE reservation asks from now, not from its start", async () => {
    const bodies: AvailabilityBody[] = [];
    server.use(devices(), availability({}, bodies));
    renderModal({
      reservation: { ...FUTURE, status: "ACTIVE", start_time: "2020-01-01T00:00:00Z" },
    });
    await waitFor(() => expect(bodies.length).toBeGreaterThan(0));
    expect(bodies[0].start_time).toBe(NOW);
    expect(bodies[0].end_time).toBe("2030-01-08T00:00:00Z");
  });

  it("asks nothing once the reservation's end has passed", async () => {
    const bodies: AvailabilityBody[] = [];
    server.use(devices(), availability({}, bodies));
    renderModal(); // RESERVATION ended in 2026-06
    await screen.findByRole("button", { name: "Add switch-gamma" });
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(bodies).toHaveLength(0);
  });

  it("a busy candidate shows Busy and when it is free, and has no Add control", async () => {
    server.use(devices(), availability({ "d-4": false }));
    renderModal({ reservation: FUTURE });
    await screen.findByText(wholeText(FREE_FROM));
    expect(screen.getByText("switch-delta")).toBeInTheDocument();
    expect(screen.getByText("Busy")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Add switch-delta" })).not.toBeInTheDocument();
    // The free candidates stay addable.
    expect(screen.getByRole("button", { name: "Add switch-gamma" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add switch-eps" })).toBeInTheDocument();
    // Clicking the busy row adds nothing.
    fireEvent.click(screen.getByText("switch-delta"));
    expect(screen.getByText("Selected Devices (2)")).toBeInTheDocument();
  });

  it("says the time is the earliest when the server says the device may stay held past it", async () => {
    server.use(devices(), availability({ "d-4": true }));
    renderModal({ reservation: FUTURE });
    expect(await screen.findByText(wholeText(`${FREE_FROM} at the earliest`))).toBeInTheDocument();
  });

  it("an Add after a busy row hands focus to the next addable row, counting only Add controls", async () => {
    // switch-gamma, first in the list, is busy: switch-delta is the first Add
    // control, so after it is added focus moves to switch-eps, not one row
    // further (which a count that included the busy row would pick).
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        if (new URL(request.url).searchParams.get("limit") === "500") {
          return HttpResponse.json({ items: NAMES, total: NAMES.length, skip: 0, limit: 500 });
        }
        const four = [...CANDIDATES, makeDevice("d-6", "switch-zeta", "Cisco 9300")];
        return HttpResponse.json({ items: four, total: four.length, skip: 0, limit: 50 });
      }),
      availability({ "d-3": false }),
    );
    const user = userEvent.setup();
    renderModal({ reservation: FUTURE });
    await screen.findByText(wholeText(FREE_FROM));
    const add = screen.getByRole("button", { name: "Add switch-delta" });
    await tabTo(user, add);
    await user.keyboard("{Enter}");
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Add switch-eps" }));
  });

  it("a device added before the answer came is marked busy in the selected list, and Save stays enabled", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      devices(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as AvailabilityBody;
        await held;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => entry(id, id === "d-3")),
        });
      }),
    );
    renderModal({ reservation: FUTURE });
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    release();
    expect(await screen.findByText(wholeText(FREE_FROM))).toBeInTheDocument();
    expect(screen.getByText("Selected Devices (3)")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Save Changes" })).toBeEnabled();
  });

  it("names a busy candidate's row for the device, that it is busy, and when it is free", async () => {
    server.use(devices(), availability({ "d-4": true }));
    renderModal({ reservation: FUTURE });
    const row = await screen.findByRole("button", {
      name: `switch-delta: busy in this window, ${FREE_FROM} at the earliest`,
    });
    // A disabled row out of the Tab order, described by its template as the
    // Add rows are.
    expect(row).toHaveAttribute("aria-disabled", "true");
    expect(row).toHaveAttribute("tabindex", "-1");
    expect(row).toHaveAccessibleDescription("Cisco 9300");
    expect(screen.getByRole("button", { name: "Add switch-gamma" })).toHaveAccessibleDescription("Cisco 9300");
  });

  it("puts no holder of an admin's answer anywhere in the markup", async () => {
    // The route answers an admin with the holding reservations on each run
    // (RES-AVAIL-5); the dialog shows a busy candidate and a busy added device
    // and none of the ids, in text or in any attribute.
    server.use(
      devices(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as AvailabilityBody;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => {
            const e = entry(id, id === "d-3" || id === "d-4");
            return {
              ...e,
              busy: e.busy.map((run) => ({ ...run, reservation_ids: [`holder-of-${id}`] })),
            };
          }),
        });
      }),
    );
    renderModal({ reservation: FUTURE });
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    await waitFor(() => expect(screen.getAllByText(wholeText(FREE_FROM))).toHaveLength(2));
    expect(screen.getByRole("button", { name: `switch-delta: busy in this window, ${FREE_FROM}` })).toBeInTheDocument();
    expect(document.body.innerHTML).not.toContain("holder-of-");
  });

  it("keeps asking about a device added under an earlier search after it leaves the page", async () => {
    // switch-gamma is added, then a search brings a page without it; the next
    // question still names it, and its selected row shows the answer.
    const bodies: AvailabilityBody[] = [];
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const url = new URL(request.url);
        if (url.searchParams.get("limit") === "500") {
          return HttpResponse.json({ items: NAMES, total: NAMES.length, skip: 0, limit: 500 });
        }
        const page = url.searchParams.get("search")
          ? [CANDIDATES[1], CANDIDATES[2], makeDevice("d-6", "switch-zeta", "Cisco 9300")]
          : CANDIDATES;
        return HttpResponse.json({ items: page, total: page.length, skip: 0, limit: 50 });
      }),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as AvailabilityBody;
        bodies.push(body);
        // Free at first; switch-gamma is booked by the time the search runs.
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => entry(id, bodies.length > 1 && id === "d-3")),
        });
      }),
    );
    renderModal({ reservation: FUTURE });
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    fireEvent.change(screen.getByLabelText("Search available devices"), { target: { value: "switch" } });
    await screen.findByRole("button", { name: "Add switch-zeta" });
    await waitFor(() => expect(bodies.at(-1)?.device_ids).toContain("d-6"));
    expect(bodies.at(-1)?.device_ids).toEqual(["d-3", "d-4", "d-5", "d-6"]);
    const selected = (await screen.findByText(wholeText(FREE_FROM))).closest("div");
    expect(selected).toHaveTextContent("switch-gamma");
    expect(within(selected!).getByText("Busy")).toBeInTheDocument();
  });

  it("while a new search's devices are checked, a candidate still busy keeps no Add control", async () => {
    const bodies: AvailabilityBody[] = [];
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const url = new URL(request.url);
        if (url.searchParams.get("limit") === "500") {
          return HttpResponse.json({ items: NAMES, total: NAMES.length, skip: 0, limit: 500 });
        }
        const page = url.searchParams.get("search")
          ? [CANDIDATES[1], makeDevice("d-6", "switch-zeta", "Cisco 9300")]
          : CANDIDATES;
        return HttpResponse.json({ items: page, total: page.length, skip: 0, limit: 50 });
      }),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as AvailabilityBody;
        bodies.push(body);
        if (bodies.length > 1) await held;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => entry(id, id === "d-4")),
        });
      }),
    );
    renderModal({ reservation: FUTURE });
    await screen.findByText(wholeText(FREE_FROM));
    fireEvent.change(screen.getByLabelText("Search available devices"), { target: { value: "switch" } });
    await screen.findByRole("button", { name: "Add switch-zeta" });
    await waitFor(() => expect(bodies).toHaveLength(2));
    expect(screen.queryByRole("button", { name: "Add switch-delta" })).not.toBeInTheDocument();
    expect(screen.getByText(wholeText(FREE_FROM))).toBeInTheDocument();
    release();
    await waitFor(() => expect(screen.getByRole("button", { name: "Add switch-zeta" })).toBeInTheDocument());
    expect(screen.queryByRole("button", { name: "Add switch-delta" })).not.toBeInTheDocument();
  });

  // Every failure the route can give (RES-AVAIL-1, -4, -6), no answer at all,
  // and an answer of the wrong shape: a notice saying the check could not be
  // made and why, never a blank, a crash, or a device shown free or busy.
  const FAILURES: [string, () => Response | Promise<Response>, string][] = [
    [
      "a 422 for a window longer than the cap",
      () =>
        HttpResponse.json(
          {
            detail: [
              {
                type: "value_error",
                loc: ["body"],
                msg: "Value error, reservation duration exceeds the maximum of 604800s",
                input: {},
              },
            ],
          },
          { status: 422 },
        ),
      "body: Value error, reservation duration exceeds the maximum of 604800s",
    ],
    [
      "a 403 for a device outside the caller's visibility",
      () =>
        HttpResponse.json(
          { detail: "You do not have access to one or more requested devices" },
          { status: 403 },
        ),
      "You do not have access to one or more requested devices",
    ],
    [
      "a 404 for an exclude id the caller may not name",
      () => HttpResponse.json({ detail: "Reservation not found" }, { status: 404 }),
      "Reservation not found",
    ],
    [
      "a 503 when visibility cannot be verified",
      () =>
        HttpResponse.json(
          {
            detail:
              "Could not verify device visibility; availability was not checked. Retry the request.",
          },
          { status: 503 },
        ),
      "Could not verify device visibility; availability was not checked. Retry the request.",
    ],
    ["no answer at all", () => HttpResponse.error(), "The server did not answer."],
    [
      "a 200 of the wrong shape",
      () => HttpResponse.json({ devices: [{ device_id: "d-3", free: "maybe" }] }),
      "The server's answer could not be read.",
    ],
  ];

  it.each(FAILURES)("%s says the check could not be made, and nothing blocks adding or saving", async (_, reply, reason) => {
    server.use(devices(), http.post("/api/reservations/availability", reply));
    renderModal({ reservation: FUTURE });
    const notice = await screen.findByText(/Could not check availability for this window\./);
    expect(notice.textContent).toBe(
      `Could not check availability for this window. ${reason} You can still save; the server checks the devices when you do.`,
    );
    expect(screen.queryByText("Busy")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add switch-delta" }));
    expect(screen.getByRole("button", { name: "Save Changes" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Retry checking availability" })).toBeInTheDocument();
  });

  it("Retry asks again and shows the answer once it comes", async () => {
    let calls = 0;
    server.use(
      devices(),
      http.post("/api/reservations/availability", async ({ request }) => {
        calls += 1;
        const body = (await request.json()) as AvailabilityBody;
        if (calls === 1) return HttpResponse.json({ detail: "Reservation not found" }, { status: 404 });
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => entry(id, id === "d-4")),
        });
      }),
    );
    renderModal({ reservation: FUTURE });
    fireEvent.click(await screen.findByRole("button", { name: "Retry checking availability" }));
    expect(await screen.findByText(wholeText(FREE_FROM))).toBeInTheDocument();
    expect(screen.queryByText(/Could not check availability/)).not.toBeInTheDocument();
  });

  // Issue #2140: the selected list, which carries the busy marks, names a
  // device the names read does not hold in words, never by part of its id:
  // one the reservation holds, and a busy one just added.
  it("the selected list names a device the names read lacks Unknown device, busy or not, never by its id (issue #2140)", async () => {
    const HELD = "5d1c7d62-0000-4000-8000-0000000000a1";
    const ADDED = "e7f8a9b0-0000-4000-8000-0000000000a2";
    const unlisted = makeDevice(ADDED, "switch-unlisted", "Cisco 9300");
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        if (new URL(request.url).searchParams.get("limit") === "500") {
          return HttpResponse.json({ items: NAMES, total: NAMES.length, skip: 0, limit: 500 });
        }
        const items = [...CANDIDATES, unlisted];
        return HttpResponse.json({ items, total: items.length, skip: 0, limit: 50 });
      }),
      availability({ [ADDED]: false }),
    );
    renderModal({ reservation: { ...FUTURE, device_ids: ["d-1", HELD] } });
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-unlisted" }));
    const selected = screen.getByText(/Selected Devices/).closest("h4")!.nextElementSibling as HTMLElement;
    const rows = () =>
      within(selected)
        .getAllByRole("button", { name: "Remove" })
        .map((button) => button.parentElement!.textContent);
    await waitFor(() =>
      expect(rows()).toEqual([
        "router-alphaRemove",
        "Unknown deviceRemove",
        `Unknown deviceBusy${FREE_FROM}Remove`,
      ]),
    );
    expect(selected.textContent).not.toContain(HELD.slice(0, 8));
    expect(selected.textContent).not.toContain(ADDED.slice(0, 8));
  });

  // Issue #2141: a device the listing lacks (for a regular user, their own
  // instance device or a granted switch) is named through one batch read.
  it("the selected list and the refusal toast name a device the listing lacks through the batch read (issue #2141)", async () => {
    const INSTANCE = "5d1c7d62-0000-4000-8000-0000000000c1";
    const batchBodies: string[][] = [];
    server.use(
      devices(),
      availability({}),
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        const { device_ids } = (await request.json()) as { device_ids: string[] };
        batchBodies.push([...device_ids].sort());
        const named: Record<string, string> = { [INSTANCE]: "client-vm-1" };
        return HttpResponse.json({
          items: device_ids
            .filter((id) => id in named)
            .map((id) => ({ id, name: named[id], template_name: "t" })),
        });
      }),
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          {
            detail: "Time conflict",
            conflicts: [
              {
                device_id: INSTANCE,
                free_at: FREE_AT,
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2029-12-31T00:00:00Z", end_time: FREE_AT }],
              },
            ],
          },
          { status: 409 },
        ),
      ),
    );
    renderModal({ reservation: { ...FUTURE, device_ids: ["d-1", INSTANCE] } });
    const selected = screen.getByText(/Selected Devices/).closest("h4")!.nextElementSibling as HTMLElement;
    await waitFor(() =>
      expect(
        within(selected)
          .getAllByRole("button", { name: "Remove" })
          .map((button) => button.parentElement!.textContent),
      ).toEqual(["router-alphaRemove", "client-vm-1Remove"]),
    );
    expect(batchBodies).toEqual([[INSTANCE]]);
    // A change to save: add a candidate; the conflict answer names the instance.
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(String(toastError.mock.calls.at(-1)?.[0])).toContain(
        `client-vm-1\u2069: busy in this window, ${FREE_FROM}`,
      ),
    );
    expect(selected.textContent).not.toContain(INSTANCE.slice(0, 8));
  });

  it("a save refused for the window names each busy device and when it is free, a device it cannot name in words (issue #2140)", async () => {
    const sentence = "Time conflict: devices ['d-3', 'dddddddd-unlisted'] already reserved in the requested window";
    const busyEntry = (device_id: string) => ({
      device_id,
      free_at: FREE_AT,
      free_at_is_lower_bound: false,
      busy: [{ start_time: "2029-12-31T00:00:00Z", end_time: FREE_AT }],
    });
    server.use(
      devices(),
      availability({}),
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          { detail: sentence, conflicts: [busyEntry("d-3"), busyEntry("dddddddd-unlisted")] },
          { status: 409 },
        ),
      ),
    );
    const { onClose } = renderModal({ reservation: FUTURE });
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    await screen.findByText("router-alpha");
    await waitFor(() => expect(screen.getAllByText("switch-gamma").length).toBeGreaterThan(0));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Update refused: 2 devices are booked in this window\n" +
          `⁨switch-gamma⁩: busy in this window, ${FREE_FROM}\n` +
          `Unknown device: busy in this window, ${FREE_FROM}`,
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
    expect(String(toastError.mock.calls.at(-1)?.[0])).not.toMatch(/dddddddd|Time conflict/);
    expect(onClose).not.toHaveBeenCalled();
  });

  it("a removal the topology refuses names the device and the reason (issue #2240)", async () => {
    server.use(
      devices(),
      availability({}),
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          { detail: { error: "topology_device_not_member", device_ids: ["d-1"] } },
          { status: 400 },
        ),
      ),
    );
    const { onClose } = renderModal({ reservation: FUTURE });
    await screen.findByText("router-alpha");
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    fireEvent.click(screen.getAllByRole("button", { name: "Remove" })[0]);
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Update refused: the topology draws 1 device this reservation would not hold\n" +
          "\u2068router-alpha\u2069\n" +
          "Keep it on the reservation, or take it off the topology first.",
        { className: "[overflow-wrap:anywhere]" },
      ),
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it.each([
    [
      "the reservation's own wiring",
      { wiring_of: "reservation" },
      "Update refused: 1 line of the reservation's wiring cannot be wired\n" +
        "\u2068router-alpha\u2069 to Unknown device: no cable path\n" +
        "To take the line off, press Edit topology on the reservation, delete it, and commit. " +
        "Then change the devices here.",
    ],
    [
      "the topology",
      {},
      "Update refused: 1 line of the topology cannot be wired\n" +
        "\u2068router-alpha\u2069 to Unknown device: no cable path",
    ],
  ])("an add refused for a line of %s says where the line is (issue #2240)", async (_of, beside, shown) => {
    server.use(
      devices(),
      availability({}),
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          {
            detail: "a sentence with ids",
            unreachable_edges: [
              { source_device_id: "d-1", target_device_id: "dddddddd-unlisted", reason: "no_path" },
            ],
            ...beside,
          },
          { status: 400 },
        ),
      ),
    );
    const { onClose } = renderModal({ reservation: FUTURE });
    await screen.findByText("router-alpha");
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(shown, { className: "[overflow-wrap:anywhere]" }),
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("an older server's plain 409 still shows its sentence", async () => {
    const sentence = "Time conflict: devices ['d-3'] already reserved in the requested window";
    server.use(
      devices(),
      availability({}),
      http.patch("/api/reservations/:id", () => HttpResponse.json({ detail: sentence }, { status: 409 })),
    );
    renderModal({ reservation: FUTURE });
    fireEvent.click(await screen.findByRole("button", { name: "Add switch-gamma" }));
    fireEvent.click(screen.getByRole("button", { name: "Save Changes" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledWith(sentence));
  });

  // Issue #1970: the server judges an add from its own clock at save time. A
  // device whose other booking ends while the dialog is open becomes addable
  // once the clock passes that end, with no reopen. setTimeout, clearTimeout,
  // and Date are faked together, so the dialog's clock and its timers move
  // only when the test moves them.
  it("a device whose other booking ends while the dialog is open becomes addable once the clock passes that end", async () => {
    // The describe's beforeEach faked Date alone, so setTimeout is still real.
    const realSetTimeout = globalThis.setTimeout;
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    vi.setSystemTime(new Date(NOW));
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    // RQ notifies its observers on a zero-delay timer, due one fake
    // millisecond later when set while timers run.
    const settle = async () => {
      await flush();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
    };
    const opened = Date.parse(NOW);
    const bookingEnd = opened + 60_000;
    const bodies: AvailabilityBody[] = [];
    server.use(
      devices(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as AvailabilityBody;
        bodies.push(body);
        const busyNow = Date.parse(body.start_time) < bookingEnd;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) =>
            id === "d-4" && busyNow
              ? {
                  device_id: id,
                  exclusive: true,
                  free: false,
                  free_at: new Date(bookingEnd).toISOString(),
                  free_at_is_lower_bound: false,
                  busy: [{ start_time: "2029-05-31T00:00:00Z", end_time: new Date(bookingEnd).toISOString() }],
                }
              : entry(id, false),
          ),
        });
      }),
    );
    // ACTIVE since yesterday: the window starts at now.
    renderModal({ reservation: { ...FUTURE, status: "ACTIVE", start_time: "2029-05-31T00:00:00Z" } });
    for (let i = 0; i < 5 && screen.queryByRole("button", { name: /switch-delta: busy in this window/ }) === null; i++) {
      await settle();
    }
    expect(screen.getByRole("button", { name: /switch-delta: busy in this window/ })).toHaveAttribute("aria-disabled", "true");
    expect(screen.queryByRole("button", { name: "Add switch-delta" })).not.toBeInTheDocument();
    const asked = bodies.length;
    expect(bodies.at(-1)!.start_time).toBe(NOW);

    // Up to the booking's end, nothing is asked again and the device stays busy.
    await act(() => vi.advanceTimersByTimeAsync(bookingEnd - Date.now()));
    await flush();
    expect(bodies).toHaveLength(asked);
    expect(screen.queryByRole("button", { name: "Add switch-delta" })).not.toBeInTheDocument();

    // One millisecond past it, the window starts at the new now and the device is free.
    await act(() => vi.advanceTimersByTimeAsync(1));
    for (let i = 0; i < 5 && screen.queryByRole("button", { name: "Add switch-delta" }) === null; i++) {
      await settle();
    }
    expect(bodies.length).toBeGreaterThan(asked);
    expect(Date.parse(bodies.at(-1)!.start_time)).toBeGreaterThan(bookingEnd);
    expect(screen.getByRole("button", { name: "Add switch-delta" })).toBeInTheDocument();
    expect(screen.queryByText(/switch-delta: busy/)).not.toBeInTheDocument();
  });

  // The same stand-in as above, for the two timer edge cases below: d-4 is
  // busy until `bookingEnd` for any window that starts before it.
  function bookedUntil(bookingEnd: number, bodies: AvailabilityBody[]) {
    return http.post("/api/reservations/availability", async ({ request }) => {
      const body = (await request.json()) as AvailabilityBody;
      bodies.push(body);
      const busyNow = Date.parse(body.start_time) < bookingEnd;
      return HttpResponse.json({
        start_time: body.start_time,
        end_time: body.end_time,
        devices: body.device_ids.map((id) =>
          id === "d-4" && busyNow
            ? {
                device_id: id,
                exclusive: true,
                free: false,
                free_at: new Date(bookingEnd).toISOString(),
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2029-05-31T00:00:00Z", end_time: new Date(bookingEnd).toISOString() }],
              }
            : entry(id, false),
        ),
      });
    });
  }

  async function underFakeClock(run: (settle: () => Promise<void>) => Promise<void>) {
    const realSetTimeout = globalThis.setTimeout;
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout", "Date"] });
    vi.setSystemTime(new Date(NOW));
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    await run(async () => {
      await flush();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
    });
  }

  it("a timer that fires before the clock reaches the free time waits for the rest of it", async () => {
    const bookingEnd = Date.parse(NOW) + 60_000;
    const bodies: AvailabilityBody[] = [];
    server.use(devices(), bookedUntil(bookingEnd, bodies));
    await underFakeClock(async (settle) => {
      renderModal({ reservation: { ...FUTURE, status: "ACTIVE", start_time: "2029-05-31T00:00:00Z" } });
      for (let i = 0; i < 5 && screen.queryByRole("button", { name: /switch-delta: busy/ }) === null; i++) {
        await settle();
      }
      expect(screen.getByRole("button", { name: /switch-delta: busy/ })).toBeInTheDocument();
      // The wall clock now runs 10 ms behind the timers, so the timer set for
      // the free time fires while Date still reads before it.
      vi.setSystemTime(Date.now() - 10);
      await act(() => vi.advanceTimersByTimeAsync(bookingEnd + 1 - (Date.now() + 10)));
      for (let i = 0; i < 3; i++) await settle();
      expect(screen.queryByRole("button", { name: "Add switch-delta" })).not.toBeInTheDocument();
      // The rest of the wait, and the device is free.
      await act(() => vi.advanceTimersByTimeAsync(10));
      for (let i = 0; i < 5 && screen.queryByRole("button", { name: "Add switch-delta" }) === null; i++) {
        await settle();
      }
      expect(screen.getByRole("button", { name: "Add switch-delta" })).toBeInTheDocument();
      expect(Date.parse(bodies.at(-1)!.start_time)).toBeGreaterThan(bookingEnd);
    });
  });

  // The wait runs from the clock when the answer arrives, not from the `now`
  // the window was asked with: switch-delta is first asked about when a search
  // brings it, 30 s after the dialog opened, under the window that still starts
  // at the open time, and it is free 60 s after the open.
  it("the wait for a free time runs from the clock when the answer arrives, not from the window's start", async () => {
    const opened = Date.parse(NOW);
    const bookingEnd = opened + 60_000;
    const bodies: AvailabilityBody[] = [];
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const url = new URL(request.url);
        if (url.searchParams.get("limit") === "500") {
          return HttpResponse.json({ items: NAMES, total: NAMES.length, skip: 0, limit: 500 });
        }
        // switch-delta is on the page only under a search.
        const page = url.searchParams.get("search") ? [CANDIDATES[1]] : [CANDIDATES[0], CANDIDATES[2]];
        return HttpResponse.json({ items: page, total: page.length, skip: 0, limit: 50 });
      }),
      bookedUntil(bookingEnd, bodies),
    );
    await underFakeClock(async (settle) => {
      renderModal({ reservation: { ...FUTURE, status: "ACTIVE", start_time: "2029-05-31T00:00:00Z" } });
      for (let i = 0; i < 5 && screen.queryByRole("button", { name: "Add switch-gamma" }) === null; i++) {
        await settle();
      }
      expect(screen.getByRole("button", { name: "Add switch-gamma" })).toBeInTheDocument();
      expect(bodies.every((b) => !b.device_ids.includes("d-4"))).toBe(true);

      // 30 s after the open, the search brings switch-delta.
      await act(() => vi.advanceTimersByTimeAsync(opened + 30_000 - Date.now()));
      fireEvent.change(screen.getByLabelText("Search available devices"), { target: { value: "delta" } });
      for (let i = 0; i < 5 && screen.queryByRole("button", { name: /switch-delta: busy/ }) === null; i++) {
        await settle();
      }
      expect(screen.getByRole("button", { name: /switch-delta: busy/ })).toBeInTheDocument();
      // Asked under the window that starts at the open time.
      expect(bodies.at(-1)!.device_ids).toContain("d-4");
      expect(bodies.at(-1)!.start_time).toBe(NOW);
      const asked = bodies.length;
      expect(Date.now()).toBeLessThan(bookingEnd);

      // Up to the free time, nothing is asked again.
      await act(() => vi.advanceTimersByTimeAsync(bookingEnd - Date.now()));
      expect(bodies).toHaveLength(asked);
      // One millisecond past it, 60 s after the open and not 90 s, the window
      // starts at the new now and switch-delta gains its Add control.
      await act(() => vi.advanceTimersByTimeAsync(1));
      for (let i = 0; i < 5 && screen.queryByRole("button", { name: "Add switch-delta" }) === null; i++) {
        await settle();
      }
      expect(Date.now()).toBeLessThan(opened + 90_000);
      expect(bodies.length).toBeGreaterThan(asked);
      expect(Date.parse(bodies.at(-1)!.start_time)).toBeGreaterThan(bookingEnd);
      expect(screen.getByRole("button", { name: "Add switch-delta" })).toBeInTheDocument();
    });
  });

  it("a free time further ahead than setTimeout can wait asks nothing again early", async () => {
    // Free in about 30 days, past the longest delay setTimeout keeps (about
    // 24.8 days), which it would otherwise run at once.
    const bookingEnd = Date.parse(NOW) + 30 * 24 * 3600 * 1000;
    const bodies: AvailabilityBody[] = [];
    server.use(devices(), bookedUntil(bookingEnd, bodies));
    await underFakeClock(async (settle) => {
      renderModal({ reservation: { ...FUTURE, status: "ACTIVE", start_time: "2029-05-31T00:00:00Z" } });
      for (let i = 0; i < 5 && screen.queryByRole("button", { name: /switch-delta: busy/ }) === null; i++) {
        await settle();
      }
      const asked = bodies.length;
      for (let i = 0; i < 5; i++) await settle();
      await act(() => vi.advanceTimersByTimeAsync(60_000));
      for (let i = 0; i < 3; i++) await settle();
      expect(bodies).toHaveLength(asked);
      expect(screen.getByRole("button", { name: /switch-delta: busy/ })).toBeInTheDocument();
    });
  });

  // Issue #1970: the stored start keeps its microseconds, which a Date drops;
  // a booking that ends exactly at the reservation's start does not meet the
  // window [start, end), and the stand-in judges to the microsecond as the
  // server does.
  it("a booking that ends exactly at a stored start with microseconds reads free", async () => {
    const start = "2030-01-01T00:00:00.000500+00:00";
    const micros = (text: string) => {
      const m = /^(.*T\d\d:\d\d:\d\d)(?:\.(\d+))?(?:Z|\+00:00)$/.exec(text);
      if (!m) throw new Error(`not a UTC time: ${text}`);
      return Date.parse(`${m[1]}Z`) * 1000 + Number((m[2] ?? "").padEnd(6, "0").slice(0, 6));
    };
    const bodies: AvailabilityBody[] = [];
    server.use(
      devices(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as AvailabilityBody;
        bodies.push(body);
        const meets = micros(body.start_time) < micros(start);
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => entry(id, id === "d-4" && meets)),
        });
      }),
    );
    renderModal({ reservation: { ...FUTURE, start_time: start } });
    expect(await screen.findByRole("button", { name: "Add switch-delta" })).toBeInTheDocument();
    expect(bodies.at(-1)!.start_time).toBe(start);
    expect(screen.queryByText("Busy")).not.toBeInTheDocument();
  });
});

// Issue #2169: an admin adds to another user's reservation only devices its
// owner can see (RES-PATCH-7). A candidate outside the server's answer is a
// marked row; without an answer nothing is marked, and one line says when the
// read failed.
describe("EditDevicesModal marks what the reservation's owner cannot see (issue #2169)", () => {
  const ACCESS = `/api/reservations/${RESERVATION.id}/owner-device-access`;
  const UNCHECKED = "Could not check which devices alice can see. The save checks it.";
  const CANDIDATES = [
    makeDevice("d-3", "switch-gamma", "Cisco 9300"),
    makeDevice("d-4", "switch-delta", "Cisco 9300"),
    makeDevice("d-5", "switch-eps", "Cisco 9300"),
  ];
  const FUTURE: Reservation = {
    ...RESERVATION,
    status: "PENDING",
    start_time: "2099-01-01T00:00:00Z",
    end_time: "2099-01-08T00:00:00Z",
  };

  function signIn(id: string, role: string) {
    useAuthStore.setState({ user: { id, role, username: id, email: `${id}@example.com` } as never });
  }

  /** The candidates, a server total past the page, every device free, and the access answer. */
  function setup(access: () => Response | Promise<Response>, items = CANDIDATES) {
    const asked = vi.fn();
    server.use(
      http.get("/api/inventory/devices", ({ request }) =>
        new URL(request.url).searchParams.get("limit") === "500"
          ? HttpResponse.json({ items: NAME_MAP, total: NAME_MAP.length, skip: 0, limit: 500 })
          : HttpResponse.json({ items, total: 60, skip: 0, limit: 50 }),
      ),
      http.get(ACCESS, () => {
        asked();
        return access();
      }),
    );
    return asked;
  }
  const judged = (...ids: string[]) => () => HttpResponse.json({ judged: true, device_ids: ids });
  const addNames = () =>
    screen.getAllByRole("button", { name: /^Add / }).map((b) => b.getAttribute("aria-label"));
  const notice = () => screen.queryByTestId("owner-access-notice");
  const row = (device: string, reason = "alice cannot see this device") =>
    screen.findByRole("button", { name: `${device}: ${reason}` });

  beforeEach(() => signIn("admin-1", "admin"));
  afterEach(() => useAuthStore.setState({ user: null }));

  it.each(["admin", "superadmin"])("for an %s, marks exactly the candidates outside the answer", async (role) => {
    signIn("admin-1", role);
    setup(judged("d-3", "d-5"));
    renderModal();
    const marked = await row("switch-delta");
    expect(marked.tagName).not.toBe("BUTTON");
    expect(marked).toHaveAttribute("aria-disabled", "true");
    expect(marked).toHaveAttribute("tabindex", "-1");
    expect(marked).toHaveAccessibleDescription("Cisco 9300");
    expect(marked).toHaveTextContent("alice cannot see this device");
    expect(addNames()).toEqual(["Add switch-gamma", "Add switch-eps"]);
    expect(notice()).toBeNull();
    // Clicking the row adds nothing.
    fireEvent.click(within(marked).getByText("switch-delta"));
    expect(screen.getByText("Selected Devices (2)")).toBeInTheDocument();
  });

  it("leaves the count of further matches as the server gave it", async () => {
    setup(judged());
    renderModal();
    await row("switch-gamma");
    expect(screen.queryByRole("button", { name: /^Add / })).toBeNull();
    expect(screen.getByText(/^Matching devices not listed: 57\./)).toBeInTheDocument();
    expect(screen.queryByText("No available devices found")).toBeNull();
  });

  it("never marks a device already on the reservation, taken off the list and offered again", async () => {
    setup(judged("d-3"), [makeDevice("d-1", "router-alpha", "tpl"), ...CANDIDATES]);
    renderModal();
    await row("switch-delta");
    expect(screen.queryByText(/router-alpha: /)).toBeNull();
    fireEvent.click(
      within((await screen.findByText("router-alpha")).closest("div.flex") as HTMLElement).getByRole(
        "button",
        { name: "Remove" },
      ),
    );
    expect(addNames()).toEqual(["Add router-alpha", "Add switch-gamma"]);
  });

  it("marks nothing and says nothing when nothing is judged (an admin owner)", async () => {
    const asked = setup(() => HttpResponse.json({ judged: false }));
    renderModal();
    await screen.findByText("switch-delta");
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
    // Nothing shows before the answer either: wait until it was taken in.
    await flushPending();
    expect(notice()).toBeNull();
    expect(addNames()).toHaveLength(3);
  });

  it.each([
    ["the owner", "user-1", "user"],
    ["an admin on their own reservation", "user-1", "admin"],
  ])("asks nothing for %s", async (_, id, role) => {
    signIn(id, role);
    const asked = setup(judged());
    renderModal();
    await screen.findByText("switch-delta");
    expect(addNames()).toHaveLength(3);
    expect(notice()).toBeNull();
    expect(asked).not.toHaveBeenCalled();
  });

  it("while the answer loads, marks nothing and says nothing; then marks", async () => {
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const asked = setup(async () => {
      await held;
      return judged("d-3")();
    });
    renderModal();
    await screen.findByText("switch-delta");
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(1));
    expect(notice()).toBeNull();
    expect(addNames()).toHaveLength(3);
    // Added before the answer came: said in the selected list, and Save stays
    // enabled, since the server judges the save.
    fireEvent.click(screen.getByRole("button", { name: "Add switch-delta" }));
    release();
    await row("switch-eps");
    expect(notice()).toBeNull();
    expect(addNames()).toEqual(["Add switch-gamma"]);
    expect(screen.getAllByText(/cannot see this device$/)).toHaveLength(2);
    expect(screen.getByRole("button", { name: "Save Changes" })).toBeEnabled();
  });

  it.each([
    ["a 503", () => HttpResponse.json({ detail: "Could not verify" }, { status: 503 })],
    ["a 404", () => HttpResponse.json({ detail: "Reservation not found" }, { status: 404 })],
    ["no answer", () => HttpResponse.error()],
    ["a body with no ids", () => HttpResponse.json({ judged: true })],
    ["ids that are not text", () => HttpResponse.json({ judged: true, device_ids: ["d-3", 4] })],
    ["a judged that is not a boolean", () => HttpResponse.json({ judged: "no", device_ids: [] })],
    ["an empty body", () => HttpResponse.json(null)],
  ])("after %s, marks nothing and shows the line", async (_, access) => {
    setup(access);
    renderModal();
    await screen.findByText("switch-delta");
    await waitFor(() => expect(notice()).toHaveAttribute("role", "status"));
    expect(notice()?.textContent).toBe(UNCHECKED);
    expect(addNames()).toHaveLength(3);
  });

  it("drops its marks when a later read of the answer fails", async () => {
    let fails = false;
    setup(() => (fails ? HttpResponse.json({}, { status: 503 }) : judged("d-3")()));
    const { client } = renderModal();
    await row("switch-delta");
    fails = true;
    await act(() => client.invalidateQueries({ queryKey: ["reservations"] }));
    await waitFor(() => expect(notice()?.textContent).toBe(UNCHECKED));
    expect(addNames()).toHaveLength(3);
  });

  // The app's client keeps an answer fresh for 30 s (`src/queryClient.ts`), so
  // these two hold only through the read's own staleTime and gcTime.
  const appLikeClient = () =>
    createQueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });

  it("does not keep the answer once the dialog closes: reopened, it asks again and marks nothing until told", async () => {
    let reopened = false;
    const asked = setup(() => (reopened ? new Promise<Response>(() => {}) : judged("d-3")()));
    const client = appLikeClient();
    const first = renderModal({ client });
    await row("switch-delta");
    // The detail dialog unmounts Edit Resources when it closes.
    first.unmount();
    await flushPending(0);
    reopened = true;
    renderModal({ client });
    await screen.findByText("switch-delta");
    await waitFor(() => expect(asked).toHaveBeenCalledTimes(2));
    expect(addNames()).toHaveLength(3);
  });

  it("asks again when the window regains focus, and marks by the new answer", async () => {
    let granted = false;
    setup(() => (granted ? judged("d-3", "d-4")() : judged("d-3")()));
    renderModal({ client: appLikeClient() });
    await row("switch-delta");
    expect(addNames()).toEqual(["Add switch-gamma"]);
    granted = true;
    try {
      act(() => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
      await waitFor(() => expect(addNames()).toEqual(["Add switch-gamma", "Add switch-delta"]));
    } finally {
      focusManager.setFocused(undefined);
    }
  });

  it("uses the fixed words when the owner's name is blank, and never part of an id", async () => {
    setup(judged("d-3"));
    renderModal({ reservation: { ...RESERVATION, owner_name: "  " } });
    const marked = await row("switch-delta", "The owner cannot see this device");
    expect(marked).toHaveTextContent("The owner cannot see this device");
    expect(marked.outerHTML).not.toContain("user-1");
  });

  it("writes the fixed words in the line too", async () => {
    setup(() => HttpResponse.json({}, { status: 503 }));
    renderModal({ reservation: { ...RESERVATION, owner_name: "" } });
    await waitFor(() =>
      expect(notice()?.textContent).toBe(
        "Could not check which devices the owner can see. The save checks it.",
      ),
    );
  });

  it("gives the owner's reason, not the busy one, for a device that is both", async () => {
    setup(judged("d-3"));
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as {
          device_ids: string[];
          start_time: string;
          end_time: string;
        };
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: false,
            free_at: null,
            free_at_is_lower_bound: false,
            busy: [{ start_time: body.start_time, end_time: body.end_time }],
          })),
        });
      }),
    );
    renderModal({ reservation: FUTURE });
    // switch-gamma, which the owner sees, is busy; the other two are not theirs.
    expect(await row("switch-gamma", "busy in this window")).toHaveTextContent("Busy");
    expect(await row("switch-delta")).not.toHaveTextContent("Busy");
  });
});
