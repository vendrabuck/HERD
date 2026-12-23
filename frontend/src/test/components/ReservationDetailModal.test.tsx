import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { describe, it, expect, vi, afterEach, beforeAll, beforeEach } from "vitest";

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

// The current user owns the reservation under test (user_id matches) and is an
// admin, so Release, Cancel and Edit Resources are reachable; a test that needs
// another caller kind changes the role through setCallerRole.
// useAuthStore is used two ways: as a selector hook in components and via
// .getState() in the axios client interceptor. The mock must satisfy both, or
// the interceptor throws and mutation requests never reach MSW. Everything is
// kept inside the factory because vi.mock is hoisted above top-level consts.
vi.mock("@/stores/authStore", () => {
  const authState = {
    user: { id: "user-1", role: "admin", username: "admin", email: "a@b.c" },
    accessToken: null,
    refreshToken: null,
    setTokens: () => {},
    clearAuth: () => {},
  };
  const useAuthStore = (selector: (state: typeof authState) => unknown) =>
    selector(authState);
  useAuthStore.getState = () => authState;
  return { useAuthStore };
});

// The assistant tab visibility is driven by the AI status hook; default to
// disabled and override per-test where the assistant branch is exercised.
const aiStatusMock = vi.fn();
vi.mock("@/api/ai", () => ({
  useAIStatus: () => aiStatusMock(),
}));

// The non-details tabs and secondary modals render heavy nested UI exercised in
// their own test files. Stub them so this test stays focused on the modal's own
// tab routing, owner gating, and cancel/release wiring.
vi.mock("@/components/reservations/ReservationInventoryTab", () => ({
  ReservationInventoryTab: ({
    deviceIds,
    canReadCablePeerNames,
  }: {
    deviceIds: string[];
    canReadCablePeerNames: boolean;
  }) => (
    <div data-testid="inventory-tab" data-can-read-cable-peer-names={String(canReadCablePeerNames)}>
      inventory {deviceIds.length}
    </div>
  ),
}));
vi.mock("@/components/reservations/ReservationRoutesTab", () => ({
  ReservationRoutesTab: () => <div data-testid="routes-tab">routes</div>,
}));
vi.mock("@/components/reservations/ReservationStatusTab", () => ({
  ReservationStatusTab: () => <div data-testid="status-tab">schedule</div>,
}));
vi.mock("@/components/reservations/AIAssistantTab", () => ({
  AIAssistantTab: () => <div data-testid="assistant-tab">assistant</div>,
}));
vi.mock("@/components/reservations/AIApplyConfirmModal", () => ({
  AIApplyConfirmModal: () => <div data-testid="apply-modal" />,
}));
vi.mock("@/components/reservations/EditDevicesModal", () => ({
  EditDevicesModal: ({ open }: { open: boolean }) =>
    open ? <div data-testid="edit-devices-modal">edit devices</div> : null,
}));

import { server } from "../mocks/server";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import { useAuthStore } from "@/stores/authStore";

// What a refusal the server retries says next, spelled out here so the test pins
// the words (issue #2135).
const RETRYING =
  "HERD keeps trying in the background. When the ports this wiring needs are free, " +
  "HERD starts setting it up by itself and this notice goes away. You have nothing to do.";
import { STATUS_POLL_INTERVAL_MS } from "@/lib/statusPolling";
import { EDIT_TOPOLOGY_REFUSED_TEXT } from "@/lib/wiringRefusal";
import type { Reservation } from "@/types/reservation.types";

function setCallerRole(role: string) {
  (useAuthStore.getState() as unknown as { user: { role: string } }).user.role = role;
}

const RESERVATION: Reservation = {
  id: "res-1",
  user_id: "user-1",
  owner_name: "alice",
  device_ids: ["d-1", "d-2"],
  topology_id: "topo-1",
  topology_type: "PHYSICAL",
  purpose: "fw test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-01T00:00:00Z",
};

const DEVICE_NAMES = new Map<string, string>([
  ["d-1", "firewall-a"],
  ["d-2", "firewall-b"],
]);

function renderModal(overrides: Partial<Reservation> = {}) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onClose = vi.fn();
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ReservationDetailModal
          reservation={{ ...RESERVATION, ...overrides }}
          deviceNames={DEVICE_NAMES}
          onClose={onClose}
        />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, onClose };
}

beforeEach(() => {
  setCallerRole("admin");
  aiStatusMock.mockReturnValue({ data: { enabled: false } });
  // Issue #1331: the modal reads the reservation by id. Unless a test answers
  // it, the read fails and the modal shows the snapshot prop the test passed.
  server.use(
    http.get("/api/reservations/:id", () => HttpResponse.json({ detail: "x" }, { status: 404 })),
  );
});

describe("ReservationDetailModal", () => {
  it("renders nothing when there is no reservation", () => {
    const { container } = render(
      <QueryClientProvider
        client={createQueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <MemoryRouter>
          <ReservationDetailModal
            reservation={null}
            deviceNames={DEVICE_NAMES}
            onClose={vi.fn()}
          />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(container).toBeEmptyDOMElement();
  });

  it("renders details with owner, status, and resolved device names", () => {
    renderModal();
    expect(screen.getByText("alice")).toBeInTheDocument();
    expect(screen.getByText("ACTIVE")).toBeInTheDocument();
    expect(screen.getByText("fw test")).toBeInTheDocument();
    expect(screen.getByText("Devices (2)")).toBeInTheDocument();
    expect(screen.getByText("firewall-a")).toBeInTheDocument();
    expect(screen.getByText("firewall-b")).toBeInTheDocument();
  });

  it("hides the AI assistant tab when the AI status is disabled", () => {
    renderModal();
    expect(screen.queryByText("AI Assistant")).not.toBeInTheDocument();
    expect(screen.queryByTestId("assistant-tab")).not.toBeInTheDocument();
  });

  it("shows the AI assistant tab and renders it when AI is enabled", () => {
    aiStatusMock.mockReturnValue({ data: { enabled: true } });
    renderModal();
    // Mounted from the start but hidden until its tab is chosen (#1338).
    expect(screen.getByTestId("assistant-panel")).toHaveAttribute("hidden");
    const assistantTabButton = screen.getByRole("button", { name: "AI Assistant", hidden: true });
    fireEvent.click(assistantTabButton);
    expect(screen.getByTestId("assistant-panel")).not.toHaveAttribute("hidden");
    expect(screen.getByTestId("assistant-tab")).toBeInTheDocument();
  });

  // Issue #2064: the assistant answers only the reservation's owner (AI-CONV-1),
  // so the tab is offered to the owner alone, whatever the caller's role.
  it.each(["user", "admin", "superadmin"])(
    "offers no AI assistant tab to a %s who does not own the reservation (issue #2064)",
    (role) => {
      setCallerRole(role);
      aiStatusMock.mockReturnValue({ data: { enabled: true } });
      renderModal({ user_id: "someone-else" });
      expect(
        screen.queryByRole("button", { name: "AI Assistant", hidden: true }),
      ).not.toBeInTheDocument();
      expect(screen.queryByTestId("assistant-panel")).not.toBeInTheDocument();
      expect(screen.queryByTestId("assistant-tab")).not.toBeInTheDocument();
    },
  );

  it.each(["user", "admin"])(
    "offers the AI assistant tab to its owner who is a %s (issue #2064)",
    (role) => {
      setCallerRole(role);
      aiStatusMock.mockReturnValue({ data: { enabled: true } });
      renderModal();
      fireEvent.click(screen.getByRole("button", { name: "AI Assistant", hidden: true }));
      expect(screen.getByTestId("assistant-panel")).not.toHaveAttribute("hidden");
    },
  );

  it("shows Details, not an empty pane, when the assistant tab was open on the caller's own reservation and another user's opens (issue #2064)", () => {
    aiStatusMock.mockReturnValue({ data: { enabled: true } });
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const dialog = (r: Reservation) => (
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <ReservationDetailModal reservation={r} deviceNames={DEVICE_NAMES} onClose={vi.fn()} />
        </MemoryRouter>
      </QueryClientProvider>
    );
    const { rerender } = render(dialog(RESERVATION));
    fireEvent.click(screen.getByRole("button", { name: "AI Assistant", hidden: true }));
    expect(screen.queryByText("Owner")).not.toBeInTheDocument();

    rerender(dialog({ ...RESERVATION, id: "res-2", user_id: "someone-else", owner_name: "bob" }));
    expect(screen.queryByTestId("assistant-panel")).not.toBeInTheDocument();
    expect(screen.getByText("Owner")).toBeInTheDocument();
    expect(screen.getByText("bob")).toBeInTheDocument();
  });

  it("switches to the inventory tab and forwards the device ids", () => {
    renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Inventory", hidden: true }));
    expect(screen.getByTestId("inventory-tab")).toHaveTextContent("inventory 2");
    expect(screen.queryByText("Owner")).not.toBeInTheDocument();
  });

  // Issue #2141, RES-VIEW-9: the Inventory tab may ask the reservation-scoped
  // far-end names only for the owner or an admin, and only while the
  // reservation holds its devices; a regular user who does not own it never.
  it.each([
    ["PENDING", false, false],
    ["PENDING_PROVISION", true, true],
    ["ACTIVE", true, true],
    ["COMPLETED", false, false],
    ["CANCELLED", false, false],
    ["FAILED", false, false],
  ] as const)(
    "lets the Inventory tab ask the far-end names on a %s reservation: owner %s, admin %s, anyone else never",
    (status, owner, admin) => {
      const flag = () => {
        fireEvent.click(screen.getByRole("button", { name: "Inventory", hidden: true }));
        return screen.getByTestId("inventory-tab").getAttribute("data-can-read-cable-peer-names");
      };
      setCallerRole("user");
      const asOwner = renderModal({ status });
      expect(flag()).toBe(String(owner));
      asOwner.unmount();
      const asStranger = renderModal({ status, user_id: "someone-else" });
      expect(flag()).toBe("false");
      asStranger.unmount();
      setCallerRole("admin");
      renderModal({ status, user_id: "someone-else" });
      expect(flag()).toBe(String(admin));
    },
  );

  it("opens the edit devices modal from the Edit Resources button", () => {
    renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Edit Resources", hidden: true }));
    expect(screen.getByTestId("edit-devices-modal")).toBeInTheDocument();
  });

  // Cancel and Release follow the backend's rule: the owner or an admin (issue
  // #340 for cancel, issue #2164 for release). Issue #843.
  it("offers an admin Cancel and Release on another user's reservation", () => {
    renderModal({ user_id: "someone-else" });
    expect(screen.getByRole("button", { name: "Release", hidden: true })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel", hidden: true })).toBeInTheDocument();
  });

  it("hides Release and Cancel for a non-admin non-owner", () => {
    setCallerRole("user");
    renderModal({ user_id: "someone-else" });
    expect(screen.queryByRole("button", { name: "Release", hidden: true })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel", hidden: true })).not.toBeInTheDocument();
  });

  it("offers a non-admin owner both Release and Cancel", () => {
    setCallerRole("user");
    renderModal();
    expect(screen.getByRole("button", { name: "Release", hidden: true })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel", hidden: true })).toBeInTheDocument();
  });

  it("shows Cancel but hides Release for a PENDING reservation (issue #841)", () => {
    renderModal({ status: "PENDING" });
    expect(screen.queryByRole("button", { name: "Release", hidden: true })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel", hidden: true })).toBeInTheDocument();
  });

  it("shows Cancel but hides Release for a PENDING_PROVISION reservation", () => {
    renderModal({ status: "PENDING_PROVISION" });
    expect(screen.queryByRole("button", { name: "Release", hidden: true })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Cancel", hidden: true })).toBeInTheDocument();
  });

  it("hides Release and Cancel for a terminal (CANCELLED) reservation", () => {
    renderModal({ status: "CANCELLED" });
    expect(screen.queryByRole("button", { name: "Release", hidden: true })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Cancel", hidden: true })).not.toBeInTheDocument();
  });

  it("cancels the reservation after confirming and closes on success", async () => {
    let deleted = false;
    server.use(
      http.delete("/api/reservations/res-1", () => {
        deleted = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );

    const { onClose } = renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Cancel", hidden: true }));

    // The destructive confirm dialog must intercept before the API is hit.
    const confirmButton = screen.getByRole("button", { name: "Cancel reservation", hidden: true });
    expect(deleted).toBe(false);
    fireEvent.click(confirmButton);

    await waitFor(() => expect(deleted).toBe(true));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it("renders no dynamic instances section when the field is absent", () => {
    renderModal();
    expect(screen.queryByText(/Dynamic instances/)).not.toBeInTheDocument();
  });

  it("renders no dynamic instances section when the array is empty", () => {
    renderModal({ dynamic_requests: [] });
    expect(screen.queryByText(/Dynamic instances/)).not.toBeInTheDocument();
  });

  it.each([
    ["admin", "Unknown template"],
    ["user", "Hidden template"],
  ])("renders dynamic requests grouped by template with resolved names (issue #473), role %s", async (role, words) => {
    setCallerRole(role);
    // The modal resolves template ids through GET /inventory/templates
    // (template_type=dynamic). tpl-vm resolves to a name; tpl-db is absent from
    // the response, so its row says so in words (issue #2152).
    server.use(
      http.get("/api/inventory/templates", () =>
        HttpResponse.json({
          items: [{ id: "tpl-vm-11111111", name: "ubuntu-vm" }],
          total: 1,
          skip: 0,
          limit: 500,
        }),
      ),
    );
    renderModal({
      dynamic_requests: [
        { id: "dr-1", template_id: "tpl-vm-11111111" },
        { id: "dr-2", template_id: "tpl-vm-11111111" },
        { id: "dr-3", template_id: "tpl-db-22222222" },
      ],
    });

    // Three booked instances across two templates.
    expect(screen.getByText("Dynamic instances (3)")).toBeInTheDocument();
    expect(await screen.findByText("ubuntu-vm")).toBeInTheDocument();
    expect(screen.getByText("x2")).toBeInTheDocument();
    expect(screen.getByText(words)).toHaveAttribute("title", "Template id tpl-db-22222222");
    expect(screen.queryByText(/tpl-db/)).not.toBeInTheDocument();
    expect(screen.getByText("x1")).toBeInTheDocument();
  });

  it("says Loading name for a dynamic template while the list is out, and Unknown template when it fails (issue #2152)", async () => {
    let answer: (response: Response) => void = () => {};
    server.use(
      http.get("/api/inventory/templates", () => new Promise<Response>((r) => (answer = r))),
    );
    renderModal({ dynamic_requests: [{ id: "dr-1", template_id: "tpl-db-22222222" }] });
    expect(await screen.findByText("Loading name")).toBeInTheDocument();
    expect(screen.queryByText(/tpl-db/)).not.toBeInTheDocument();
    answer(HttpResponse.json({ detail: "down" }, { status: 503 }));
    expect(await screen.findByText("Unknown template")).toBeInTheDocument();
    expect(screen.queryByText(/tpl-db/)).not.toBeInTheDocument();
  });

  it("releases the reservation and closes on success", async () => {
    let released = false;
    server.use(
      http.put("/api/reservations/res-1/release", () => {
        released = true;
        return HttpResponse.json({ ...RESERVATION, status: "COMPLETED" });
      }),
    );

    const { onClose } = renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Release", hidden: true }));

    await waitFor(() => expect(released).toBe(true));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });
});

// The fork-view navigation target (ADR 0006 Decision 6 / #7): the modal points at
// the reservation's fork view, not the parent topology_id directly. The editor
// loads the fork from GET /reservations/{id}/fork, so the URL still carries the
// topology id in the path plus the reservationId that selects the fork.
function LocationEcho() {
  const loc = useLocation();
  return <div data-testid="loc">{loc.pathname + loc.search}</div>;
}

function renderModalWithLocation(overrides: Partial<Reservation> = {}) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const onClose = vi.fn();
  const utils = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/reservations"]}>
        <Routes>
          <Route
            path="/reservations"
            element={
              <ReservationDetailModal
                reservation={{ ...RESERVATION, ...overrides }}
                deviceNames={DEVICE_NAMES}
                onClose={onClose}
              />
            }
          />
        </Routes>
        <LocationEcho />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { ...utils, onClose };
}

describe("ReservationDetailModal fork navigation", () => {
  it("Edit topology navigates to the fork view and closes the modal (ACTIVE)", () => {
    const { onClose } = renderModalWithLocation({ status: "ACTIVE" });
    fireEvent.click(screen.getByRole("button", { name: "Edit topology", hidden: true }));
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("loc")).toHaveTextContent(
      "/topology/topo-1?reservationId=res-1",
    );
  });

  it("shows a read-only View as-built button for an ended reservation, not Edit", () => {
    renderModalWithLocation({ status: "COMPLETED" });
    expect(
      screen.queryByRole("button", { name: "Edit topology", hidden: true }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Edit Resources", hidden: true }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "View as-built", hidden: true }),
    ).toBeInTheDocument();
  });

  it("View as-built navigates to the same fork view", () => {
    renderModalWithLocation({ status: "COMPLETED" });
    fireEvent.click(screen.getByRole("button", { name: "View as-built", hidden: true }));
    expect(screen.getByTestId("loc")).toHaveTextContent(
      "/topology/topo-1?reservationId=res-1",
    );
  });

  it("does not offer fork editing for a still-PENDING reservation (no fork yet)", () => {
    renderModalWithLocation({ status: "PENDING" });
    expect(
      screen.queryByRole("button", { name: "Edit topology", hidden: true }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "View as-built", hidden: true }),
    ).not.toBeInTheDocument();
    // Device-set editing still applies while PENDING.
    expect(
      screen.getByRole("button", { name: "Edit Resources", hidden: true }),
    ).toBeInTheDocument();
  });
});

// In these the caller (user-1) owns RESERVATION, so the modal reads it by id;
// the by-id route answers only the owner (RES-VIEW-1, RES-VIEW-2).
describe("ReservationDetailModal live status (issue #1331)", () => {
  it("a regular user who does not own the reservation sends no read", async () => {
    setCallerRole("user");
    let asked = 0;
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        return HttpResponse.json({ ...RESERVATION, user_id: "someone-else", status: "ACTIVE" });
      }),
    );
    renderModal({ user_id: "someone-else", status: "PENDING_PROVISION" });
    // Long enough for a mounted query to have sent its request.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
    expect(asked).toBe(0);
    expect(screen.getByText("PENDING_PROVISION")).toBeInTheDocument();
  });

  // Issue #2164: an admin's edit starts from the stored row. The by-id read
  // answers only the owner, so for a row the dialog knows to be another user's
  // an admin sends the admin lookup alone (the list with all=true and the exact
  // id filter, RES-VIEW-4), and never the by-id read that would answer 404.
  function countReads(stored: Reservation, byIdStatus = 404) {
    const asked = { byId: 0, lookup: [] as string[] };
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked.byId += 1;
        return byIdStatus === 200
          ? HttpResponse.json(stored)
          : HttpResponse.json({ detail: "Reservation not found" }, { status: byIdStatus });
      }),
      http.get("/api/reservations/", ({ request }) => {
        asked.lookup.push(new URL(request.url).search);
        return HttpResponse.json({ items: [stored], total: 1, skip: 0, limit: 1 });
      }),
    );
    return asked;
  }

  async function settle() {
    // Long enough for every mounted query to have sent its request.
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 50));
    });
  }

  it.each(["admin", "superadmin"])(
    "an %s who does not own the reservation reads it through the admin lookup alone and shows it",
    async (role) => {
      setCallerRole(role);
      const stored = { ...RESERVATION, user_id: "someone-else", status: "ACTIVE" as const };
      const asked = countReads(stored);
      renderModal({ user_id: "someone-else", status: "PENDING_PROVISION" });
      expect(await screen.findByText("ACTIVE")).toBeInTheDocument();
      await settle();
      expect(asked.byId).toBe(0);
      expect(asked.lookup).toHaveLength(1);
      const params = new URLSearchParams(asked.lookup[0]);
      expect(params.get("all")).toBe("true");
      expect(params.getAll("id")).toEqual(["res-1"]);
      expect(params.get("search")).toBeNull();
      // The status the read answered gates the actions: Release opens up.
      expect(screen.getByRole("button", { name: "Release", hidden: true })).toBeInTheDocument();
    },
  );

  it.each(["admin", "superadmin"])(
    "an %s's lookup that answers another reservation is not shown: the snapshot stays",
    async (role) => {
      setCallerRole(role);
      // A server that ignored the id filter would answer its first row.
      const asked = countReads({ ...RESERVATION, id: "res-other", status: "ACTIVE" });
      renderModal({ user_id: "someone-else", status: "PENDING_PROVISION" });
      await settle();
      expect(asked.lookup).toHaveLength(1);
      expect(screen.getByText("PENDING_PROVISION")).toBeInTheDocument();
      expect(screen.queryByText("ACTIVE")).not.toBeInTheDocument();
    },
  );

  it.each(["admin", "superadmin"])(
    "an %s's own reservation is read by id alone, with no lookup",
    async (role) => {
      setCallerRole(role);
      const asked = countReads({ ...RESERVATION, status: "ACTIVE" }, 200);
      renderModal({ status: "PENDING_PROVISION" });
      expect(await screen.findByText("ACTIVE")).toBeInTheDocument();
      await settle();
      expect(asked.byId).toBe(1);
      expect(asked.lookup).toHaveLength(0);
    },
  );

  it("the owner's modal sends the by-id read alone (the twin of the cases above)", async () => {
    const asked = countReads({ ...RESERVATION, status: "ACTIVE" }, 200);
    renderModal({ status: "PENDING_PROVISION" });
    expect(await screen.findByText("ACTIVE")).toBeInTheDocument();
    await settle();
    expect(asked.byId).toBe(1);
    expect(asked.lookup).toHaveLength(0);
  });

  it("shows the reservation read by id over the clicked row's snapshot", async () => {
    server.use(
      http.get("/api/reservations/res-1", () => HttpResponse.json({ ...RESERVATION, status: "ACTIVE" })),
    );
    renderModal({ status: "PENDING_PROVISION" });
    expect(screen.getByText("PENDING_PROVISION")).toBeInTheDocument();

    expect(await screen.findByText("ACTIVE")).toBeInTheDocument();
    expect(screen.queryByText("PENDING_PROVISION")).not.toBeInTheDocument();
    // The actions the status gates follow it: Release opens up once ACTIVE.
    expect(screen.getByRole("button", { name: "Release", hidden: true })).toBeInTheDocument();
  });

  it("keeps the snapshot when the read fails", async () => {
    let asked = 0;
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        return HttpResponse.json({ detail: "boom" }, { status: 503 });
      }),
    );
    renderModal({ status: "PENDING_PROVISION" });
    await waitFor(() => expect(asked).toBe(1));
    expect(screen.getByText("PENDING_PROVISION")).toBeInTheDocument();
  });

  it("keeps the open tab when the live answer arrives", async () => {
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.get("/api/reservations/res-1", async () => {
        await gate;
        return HttpResponse.json({ ...RESERVATION, status: "ACTIVE" });
      }),
    );
    renderModal({ status: "PENDING_PROVISION" });
    fireEvent.click(screen.getByRole("button", { name: "Schedule", hidden: true }));
    expect(screen.getByTestId("status-tab")).toBeInTheDocument();

    release();
    // The answer has landed once the ACTIVE-only Edit topology control shows.
    expect(
      await screen.findByRole("button", { name: "Edit topology", hidden: true }),
    ).toBeInTheDocument();
    expect(screen.getByTestId("status-tab")).toBeInTheDocument();
  });
});

// The Wiring tab polls on the reservation only while the modal shows the live
// by-id read; a viewer who does not own the reservation sees the clicked row,
// a copy that never refreshes, so its PENDING_PROVISION must not poll forever.
describe("ReservationDetailModal Wiring tab polling (issue #1331)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  function serveWiring() {
    const calls = { n: 0 };
    server.use(
      http.get("/api/reservations/res-1/wiring-status", () => {
        calls.n += 1;
        return HttpResponse.json({
          reservation_id: "res-1",
          last_applied_fork_version: null,
          frozen: false,
          connections: [],
        });
      }),
    );
    return calls;
  }

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it("does not poll the rows on a frozen copy for a viewer who does not own it", async () => {
    // A regular user: an admin reads the reservation (RES-VIEW-4, issue #2164).
    setCallerRole("user");
    const wiring = serveWiring();
    renderModal({ user_id: "someone-else", status: "PENDING_PROVISION" });
    fireEvent.click(screen.getByRole("button", { name: "Wiring", hidden: true }));
    await waitFor(() => expect(wiring.n).toBe(1));
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(wiring.n).toBe(1);
  });

  it("polls the rows while the owner's live read says PENDING_PROVISION", async () => {
    server.use(
      http.get("/api/reservations/res-1", () =>
        // Provisioning since now: recent work, polled every 4 seconds.
        HttpResponse.json({ ...RESERVATION, status: "PENDING_PROVISION", updated_at: new Date().toISOString() }),
      ),
    );
    const wiring = serveWiring();
    renderModal({ status: "PENDING_PROVISION" });
    fireEvent.click(screen.getByRole("button", { name: "Wiring", hidden: true }));
    await waitFor(() => expect(wiring.n).toBe(1));
    await advance(STATUS_POLL_INTERVAL_MS + 100);
    await waitFor(() => expect(wiring.n).toBe(2));
  });
});

describe("ReservationDetailModal status refresh (issue #1331)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("re-reads the owner's reservation every interval while in flight, and stops at rest", async () => {
    // The caller (user-1) owns RESERVATION. The window is open, so ACTIVE is
    // at rest (an ACTIVE past its end is in flight, RES-LIST-13).
    const end_time = "2999-01-01T00:00:00Z";
    let asked = 0;
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        const status = asked === 1 ? "PENDING_PROVISION" : "ACTIVE";
        // Provisioning since now: recent work, polled every 4 seconds.
        return HttpResponse.json({ ...RESERVATION, end_time, status, updated_at: new Date().toISOString() });
      }),
    );
    renderModal({ status: "PENDING_PROVISION", end_time });
    await waitFor(() => expect(asked).toBe(1));

    await act(async () => {
      await vi.advanceTimersByTimeAsync(STATUS_POLL_INTERVAL_MS + 100);
    });
    expect(await screen.findByText("ACTIVE")).toBeInTheDocument();
    expect(asked).toBe(2);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(STATUS_POLL_INTERVAL_MS * 5);
    });
    expect(asked).toBe(2);
  });
});

// Issue #1331 review: a status refresh that adds Release must not move Cancel,
// or a click aimed at Cancel lands on Release, which has no confirm.
describe("ReservationDetailModal action order", () => {
  function actionLabels() {
    const cancel = screen.getByRole("button", { name: "Cancel", hidden: true });
    return [...cancel.parentElement!.querySelectorAll("button")].map((b) => b.textContent);
  }

  it("puts Cancel before Release for an ACTIVE owner", () => {
    renderModal({ status: "ACTIVE" });
    expect(actionLabels()).toEqual(["Cancel", "Release"]);
  });

  it("keeps Cancel the first action when a refresh flips PENDING_PROVISION to ACTIVE", async () => {
    server.use(
      http.get("/api/reservations/res-1", () => HttpResponse.json({ ...RESERVATION, status: "ACTIVE" })),
    );
    renderModal({ status: "PENDING_PROVISION" });
    expect(actionLabels()).toEqual(["Cancel"]);

    expect(await screen.findByRole("button", { name: "Release", hidden: true })).toBeInTheDocument();
    expect(actionLabels()).toEqual(["Cancel", "Release"]);
  });
});

// RES-FORK-21: an ACTIVE reservation whose wiring cabling refused shows it on
// every tab: the Wiring tab in full, the others as one line with a button that
// opens it. While the server retries, the owner's live read polls, so the
// notice goes and the rows come without a reload.
describe("ReservationDetailModal wiring refusal", () => {
  // Inside the window, so only the refusal can keep the read polling.
  const end_time = "2999-01-01T00:00:00Z";

  function refusal(overrides: Record<string, unknown> = {}) {
    return {
      reason: "port_claimed",
      retrying: true,
      ports: [{ device_id: "d-1", port: "eth1" }],
      other_ports: 0,
      refused_at: new Date().toISOString(),
      ...overrides,
    };
  }

  function wiringAnswer(connections: unknown[] = []) {
    return {
      reservation_id: "res-1",
      last_applied_fork_version: connections.length > 0 ? 1 : null,
      frozen: false,
      connections,
    };
  }

  const ROW = {
    id: "c-1",
    switch_device_id: "sw-1",
    layer: "l1",
    port_a: "et1",
    port_b: "et2",
    physical_connection_id: null,
    status: "ACTIVE",
    intended: "ACTIVE",
    attempts: 1,
    last_error: null,
    retryable: false,
    created_at: null,
    released_at: null,
  };

  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  it("shows one line on the Details tab whose button opens the Wiring tab", async () => {
    server.use(
      http.get("/api/reservations/res-1/wiring-status", () => HttpResponse.json(wiringAnswer())),
    );
    renderModal({ end_time, wiring_refusal: refusal() as never });
    const line = screen.getByTestId("wiring-refusal-notice");
    expect(line).toHaveAttribute("role", "status");
    expect(line).toHaveTextContent("Wiring was not set up for this reservation.");
    expect(line).not.toHaveTextContent("eth1");
    expect(screen.getByText("Owner")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Open Wiring tab", hidden: true }));
    // The Wiring tab says it in full, once, and the one-line form is gone.
    expect(await screen.findByTestId("wiring-refusal-detail")).toHaveTextContent(
      `is in use by another active booking. ${RETRYING}`,
    );
    expect(screen.getAllByTestId("wiring-refusal-notice")).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Open Wiring tab", hidden: true })).not.toBeInTheDocument();
    expect(screen.queryByText("Owner")).not.toBeInTheDocument();
  });

  it("shows the line on the other tabs too", () => {
    renderModal({ end_time, wiring_refusal: refusal() as never });
    for (const tab of ["Inventory", "Routes", "Schedule"]) {
      fireEvent.click(screen.getByRole("button", { name: tab, hidden: true }));
      expect(screen.getByTestId("wiring-refusal-notice")).toHaveTextContent(
        "Wiring was not set up for this reservation.",
      );
    }
  });

  it("disables Edit topology with the reason while wiring is refused", () => {
    renderModal({ end_time, wiring_refusal: refusal() as never });
    const edit = screen.getByRole("button", { name: "Edit topology", hidden: true });
    expect(edit).toBeDisabled();
    expect(edit).toHaveAccessibleDescription(EDIT_TOPOLOGY_REFUSED_TEXT);
  });

  it("keeps Edit topology enabled, with no reason, without a refusal", () => {
    renderModal({ end_time, wiring_refusal: null });
    const edit = screen.getByRole("button", { name: "Edit topology", hidden: true });
    expect(edit).toBeEnabled();
    expect(edit).not.toHaveAccessibleDescription(EDIT_TOPOLOGY_REFUSED_TEXT);
    expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
  });

  it.each(["PENDING", "COMPLETED", "CANCELLED"] as const)("shows nothing of a refusal on a %s reservation", (status) => {
    renderModal({ status, end_time, wiring_refusal: refusal() as never });
    expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
  });

  it("re-reads the owner's reservation while the server retries", async () => {
    let asked = 0;
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        return HttpResponse.json({ ...RESERVATION, end_time, wiring_refusal: refusal() });
      }),
    );
    renderModal({ end_time, wiring_refusal: refusal() as never });
    await waitFor(() => expect(asked).toBe(1));
    await advance(STATUS_POLL_INTERVAL_MS + 100);
    await waitFor(() => expect(asked).toBe(2));
  });

  it("does not re-read it when the server does not retry", async () => {
    let asked = 0;
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        return HttpResponse.json({ ...RESERVATION, end_time, wiring_refusal: refusal({ retrying: false }) });
      }),
    );
    renderModal({ end_time, wiring_refusal: refusal({ retrying: false }) as never });
    await waitFor(() => expect(asked).toBe(1));
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(asked).toBe(1);
  });

  it("does not poll on a snapshot for a regular user who does not own the reservation", async () => {
    setCallerRole("user");
    let asked = 0;
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        return HttpResponse.json({ ...RESERVATION, end_time, wiring_refusal: refusal() });
      }),
    );
    renderModal({ user_id: "someone-else", end_time, wiring_refusal: refusal() as never });
    await advance(STATUS_POLL_INTERVAL_MS * 3);
    expect(asked).toBe(0);
    expect(screen.getByTestId("wiring-refusal-notice")).toBeInTheDocument();
  });

  it("recovers a refusal the server does not retry once the Wiring tab's fork read succeeds", async () => {
    // The cause was fixed (the missing device added): the fork read creates
    // the fork, which clears the refusal on the server.
    let forkCreated = false;
    const asked = { reservation: 0, fork: 0 };
    const notRetried = refusal({ reason: "device_not_in_reservation", retrying: false, ports: [] });
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked.reservation += 1;
        return HttpResponse.json({ ...RESERVATION, end_time, wiring_refusal: forkCreated ? null : notRetried });
      }),
      http.get("/api/reservations/res-1/wiring-status", () =>
        HttpResponse.json(wiringAnswer(forkCreated ? [ROW] : [])),
      ),
      http.get("/api/reservations/res-1/fork", () => {
        asked.fork += 1;
        forkCreated = true;
        return HttpResponse.json({
          versions: [{ id: "v-1", version_number: 1, created_at: new Date().toISOString() }],
        });
      }),
    );
    renderModal({ end_time, wiring_refusal: notRetried as never });
    await waitFor(() => expect(asked.reservation).toBe(1));
    expect(asked.fork).toBe(0);

    fireEvent.click(screen.getByRole("button", { name: "Wiring", hidden: true }));
    expect(await screen.findByText("et1 to et2")).toBeInTheDocument();
    expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
    expect(asked.fork).toBe(1);
    expect(asked.reservation).toBe(2);
  });

  it("asks for the fork once per opening of the Wiring tab while a refusal that is not retried holds", async () => {
    const asked = { reservation: 0, fork: 0 };
    const notRetried = refusal({ reason: "other", retrying: false, ports: [] });
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked.reservation += 1;
        return HttpResponse.json({ ...RESERVATION, end_time, wiring_refusal: notRetried });
      }),
      http.get("/api/reservations/res-1/wiring-status", () => HttpResponse.json(wiringAnswer())),
      http.get("/api/reservations/res-1/fork", () => {
        asked.fork += 1;
        return HttpResponse.json({ detail: "Cabling fork-create answered 409" }, { status: 503 });
      }),
    );
    renderModal({ end_time, wiring_refusal: notRetried as never });
    fireEvent.click(screen.getByRole("button", { name: "Wiring", hidden: true }));
    await waitFor(() => expect(asked.fork).toBe(1));
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(asked.fork).toBe(1);
    expect(screen.getByTestId("wiring-refusal-detail")).toHaveTextContent("HERD does not keep trying by itself.");

    fireEvent.click(screen.getByRole("button", { name: "Details", hidden: true }));
    fireEvent.click(screen.getByRole("button", { name: "Wiring", hidden: true }));
    await waitFor(() => expect(asked.fork).toBe(2));
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(asked.fork).toBe(2);
    // A failed read changes nothing else: the reservation is not read again.
    expect(asked.reservation).toBe(1);
  });

  it("drops the notice, reads the fork, and shows the rows once the refusal clears", async () => {
    let cleared = false;
    let asked = 0;
    const wiring = { n: 0 };
    const fork = { n: 0 };
    server.use(
      http.get("/api/reservations/res-1", () => {
        asked += 1;
        return HttpResponse.json({
          ...RESERVATION,
          end_time,
          wiring_refusal: cleared ? null : refusal(),
        });
      }),
      http.get("/api/reservations/res-1/wiring-status", () => {
        wiring.n += 1;
        return HttpResponse.json(wiringAnswer(cleared ? [ROW] : []));
      }),
      http.get("/api/reservations/res-1/fork", () => {
        fork.n += 1;
        return HttpResponse.json({
          versions: [{ id: "v-1", version_number: 1, created_at: new Date().toISOString() }],
        });
      }),
    );
    renderModal({ end_time, wiring_refusal: refusal() as never });
    fireEvent.click(screen.getByRole("button", { name: "Wiring", hidden: true }));
    expect(await screen.findByTestId("wiring-refusal-detail")).toBeInTheDocument();
    await waitFor(() => expect(wiring.n).toBe(1));
    await waitFor(() => expect(asked).toBe(1));

    // Polling while refused reads neither the fork nor the rows again.
    await advance(STATUS_POLL_INTERVAL_MS + 100);
    await waitFor(() => expect(asked).toBe(2));
    expect(fork.n).toBe(0);
    expect(wiring.n).toBe(1);

    cleared = true;
    await advance(STATUS_POLL_INTERVAL_MS + 100);
    await waitFor(() => expect(asked).toBe(3));
    expect(await screen.findByText("et1 to et2")).toBeInTheDocument();
    expect(screen.queryByTestId("wiring-refusal-notice")).not.toBeInTheDocument();
    expect(fork.n).toBe(1);
    expect(screen.getByRole("button", { name: "Edit topology", hidden: true })).toBeEnabled();

    // At rest now: nothing more is read.
    const settled = { asked, wiring: wiring.n, fork: fork.n };
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect({ asked, wiring: wiring.n, fork: fork.n }).toEqual(settled);
  });
});
