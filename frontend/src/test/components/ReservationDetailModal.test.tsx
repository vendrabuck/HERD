import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Routes, Route, useLocation } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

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
  ReservationInventoryTab: ({ deviceIds }: { deviceIds: string[] }) => (
    <div data-testid="inventory-tab">inventory {deviceIds.length}</div>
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
  const client = new QueryClient({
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
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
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
  });

  it("shows the AI assistant tab and renders it when AI is enabled", () => {
    aiStatusMock.mockReturnValue({ data: { enabled: true } });
    renderModal();
    const assistantTabButton = screen.getByRole("button", { name: "AI Assistant", hidden: true });
    fireEvent.click(assistantTabButton);
    expect(screen.getByTestId("assistant-tab")).toBeInTheDocument();
  });

  it("switches to the inventory tab and forwards the device ids", () => {
    renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Inventory", hidden: true }));
    expect(screen.getByTestId("inventory-tab")).toHaveTextContent("inventory 2");
    expect(screen.queryByText("Owner")).not.toBeInTheDocument();
  });

  it("opens the edit devices modal from the Edit Resources button", () => {
    renderModal();
    fireEvent.click(screen.getByRole("button", { name: "Edit Resources", hidden: true }));
    expect(screen.getByTestId("edit-devices-modal")).toBeInTheDocument();
  });

  // Cancel follows the backend's cancel rule (owner or admin, issue #340);
  // Release follows its release rule (owner only). Issue #843.
  it("offers an admin Cancel but not Release on another user's reservation", () => {
    renderModal({ user_id: "someone-else" });
    expect(screen.queryByRole("button", { name: "Release", hidden: true })).not.toBeInTheDocument();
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

  it("renders dynamic requests grouped by template with resolved names (issue #473)", async () => {
    // The modal resolves template ids through GET /inventory/templates
    // (template_type=dynamic). tpl-vm resolves to a name; tpl-db is absent from
    // the response, so its row falls back to the truncated id.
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
    // Unresolvable template id renders truncated.
    expect(screen.getByText("tpl-db-2")).toBeInTheDocument();
    expect(screen.getByText("x1")).toBeInTheDocument();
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
  const client = new QueryClient({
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

describe("ReservationDetailModal live status (issue #1331)", () => {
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
