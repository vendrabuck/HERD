import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from "react-router-dom";
import { openReservationState } from "@/lib/openReservation";
import type { Reservation } from "@/types/reservation.types";
import userEvent from "@testing-library/user-event";
import { renderInCountingRouter, tabTo } from "../rowNavigationHarness";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeAll, beforeEach, afterEach } from "vitest";

beforeAll(() => {
  // Toggle the `open` property so tests can observe whether a <dialog> (the
  // create-reservation modal) is actually shown; jsdom has no real dialog
  // behavior.
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

// The sort controls (issue #844) persist through usePreferencesStore, which
// best-effort PATCHes the backend on every change. Mock that transport (the
// InventoryPage.test.tsx pattern) so sort-control tests assert on the queued
// payload directly instead of racing a real network call.
const { patchPreferencesMock } = vi.hoisted(() => ({ patchPreferencesMock: vi.fn() }));
vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: patchPreferencesMock,
  resetPreferences: vi.fn(),
}));

// The reservation detail modal pulls in heavy nested UI (AI tab, inventory tab,
// etc.) that is exercised elsewhere. Stub it to keep this test page-focused.
// The close button is wired to the real onClose prop so the page's own
// onClose callback (setSelectedReservation(null)) stays under test.
vi.mock("@/components/reservations/ReservationDetailModal", () => ({
  ReservationDetailModal: ({
    reservation,
    onClose,
  }: {
    reservation: { id: string } | null;
    onClose: () => void;
  }) =>
    reservation ? (
      <div data-testid="reservation-detail-modal">
        {reservation.id}
        <button onClick={onClose}>close-detail-modal</button>
      </div>
    ) : null,
}));

// Bulk Cancel and Release (issue #843) report through toast; capture the calls.
const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError } }));

import { server } from "../mocks/server";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

function setRole(role: string | null, id = "1") {
  useAuthStore.setState({
    user: role
      ? {
          id,
          email: "a@b.c",
          username: "u",
          full_name: "u",
          contact_email: null,
          phone: null,
          is_active: true,
          role,
          created_at: "2026-01-01T00:00:00Z",
        }
      : null,
  });
}

function renderWithProviders(
  node: ReactNode,
  client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  }),
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
}

// A row's purpose cell; each row's closed cancel confirm also holds the purpose, in a <bdi>.
const ROW_PURPOSE = { selector: "td span" };

const RESERVATION = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: "user-1",
  owner_name: "alice",
  status: "ACTIVE",
  topology_id: "abcdef0123456789",
  topology_type: "PHYSICAL",
  device_ids: ["d-1", "d-2"],
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  purpose: "fw test",
};

function reservationWithStatus(status: string) {
  return { ...RESERVATION, status };
}

beforeEach(() => {
  // The caller owns RESERVATION (user_id "user-1"), so the row actions show.
  setRole("user", "user-1");
  server.use(
    http.get("/api/inventory/devices", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    // An unserved category list is a failed one, which the Category filter reports (#2226).
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    // The create-reservation modal fetches dynamic templates once opened.
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
  );
  toastSuccess.mockReset();
  toastError.mockReset();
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

describe("ReservationsPage", () => {
  it("shows the loading state", () => {
    server.use(
      http.get("/api/reservations/", async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderWithProviders(<ReservationsPage />);
    expect(screen.getByText(/Loading reservations/i)).toBeInTheDocument();
  });

  it("renders an empty state when there are no reservations", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    await waitFor(() =>
      expect(screen.getByText("No reservations yet")).toBeInTheDocument(),
    );
  });

  it("renders a reservation row with owner, status, and devices", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({
          items: [RESERVATION],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    expect(screen.getByText("ACTIVE")).toBeInTheDocument();
    expect(screen.getByText("2 devices")).toBeInTheDocument();
    expect(screen.getByText("fw test", ROW_PURPOSE)).toBeInTheDocument();
  });

  it("marks a declared long-running test beside the activity figure, in that row only (issues #1943, #1946)", async () => {
    const declared = {
      ...RESERVATION,
      long_running_declared_at: "2026-06-01T08:30:00Z",
      long_running_note: "soak",
    };
    const plain = {
      ...RESERVATION,
      id: "22222222-3333-4444-5555-666666666666",
      purpose: "plain run",
      long_running_declared_at: null,
      long_running_note: null,
    };
    const finished = {
      ...declared,
      id: "33333333-4444-5555-6666-777777777777",
      purpose: "finished soak",
      status: "COMPLETED",
    };
    // Declared with no note: the badge follows the declaration, not the note.
    const noNote = {
      ...declared,
      id: "44444444-5555-6666-7777-888888888888",
      purpose: "declared without a note",
      long_running_note: null,
    };
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [declared, plain, finished, noNote], total: 4, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    const row = async (shortId: string) =>
      (await screen.findByRole("button", { name: new RegExp(`^${shortId}, open reservation`) })).closest(
        "tr",
      ) as HTMLElement;
    const declaredRow = await row("11111111");
    const badge = within(declaredRow).getByText("Long-running test", { exact: true });
    expect(within(declaredRow).getByText("ACTIVE")).toBeInTheDocument();
    // Beside the figure, in the Activity cell, not beside the status.
    const activityColumn = screen
      .getAllByRole("columnheader")
      .findIndex((th) => th.textContent === "Activity");
    expect(badge.closest("td")).toBe(declaredRow.querySelectorAll("td")[activityColumn]);
    expect(within(await row("22222222")).queryByText("Long-running test")).toBeNull();
    expect(within(await row("33333333")).getByText("Long-running test", { exact: true })).toBeInTheDocument();
    expect(within(await row("44444444")).getByText("Long-running test", { exact: true })).toBeInTheDocument();
  });

  it("clicking a row opens the detail modal", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({
          items: [RESERVATION],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    const ownerCell = await screen.findByText("alice");
    fireEvent.click(ownerCell);
    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(
      RESERVATION.id,
    );
  });

  // The facts the e2e locator for a row's purpose relies on
  // (tests/e2e/test_device_config_apply_playwright.py): in the row, exactly one
  // element carries the purpose as its title, the purpose cell's span, and a
  // click on it opens the detail. An exact text match in the row is not
  // unique: the row's closed cancel confirm holds the purpose, cut as in the
  // row's control name, in a <bdi> (issue #1854), so a purpose short enough to
  // be held whole there is exact text twice. Each matched element here holds
  // the purpose as its only text, so its own text is its whole text.
  it.each([
    {
      kind: "a purpose held whole in the confirm",
      purpose: "e2e config apply 718e242a",
      confirmText: "e2e config apply 718e242a",
      exactTextTags: ["SPAN", "BDI"],
    },
    {
      kind: "a purpose the confirm cuts",
      purpose: `e2e config apply ${"a".repeat(50)}`,
      confirmText: `e2e config apply ${"a".repeat(40)}...`,
      exactTextTags: ["SPAN"],
    },
  ])(
    "a row names its purpose once by title and the click on it opens the detail, $kind",
    async ({ purpose, confirmText, exactTextTags }) => {
      server.use(
        http.get("/api/reservations/", () =>
          HttpResponse.json({
            items: [{ ...RESERVATION, purpose }],
            total: 1,
            skip: 0,
            limit: 50,
          }),
        ),
      );
      renderWithProviders(<ReservationsPage />);
      const row = (await screen.findByText("alice")).closest("tr") as HTMLElement;

      const titled = within(row).getAllByTitle(purpose);
      expect(titled).toHaveLength(1);
      expect(titled[0].tagName).toBe("SPAN");
      expect(titled[0]).toHaveTextContent(purpose);

      const confirmBdi = row.querySelector("dialog p bdi") as HTMLElement | null;
      expect(confirmBdi).not.toBeNull();
      expect(confirmBdi?.textContent).toBe(confirmText);
      expect(confirmBdi?.closest("dialog")?.open).toBe(false);
      const exact = within(row).getAllByText(purpose);
      expect(exact.map((element) => element.tagName)).toEqual(exactTextTags);

      fireEvent.click(titled[0]);
      expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(
        RESERVATION.id,
      );
    },
  );

  it("hides the all-reservations toggle from non-admins", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    setRole("user");
    renderWithProviders(<ReservationsPage />);
    await waitFor(() =>
      expect(screen.getByText("No reservations yet")).toBeInTheDocument(),
    );
    expect(
      screen.queryByLabelText("All reservations"),
    ).not.toBeInTheDocument();
    expect(screen.getByText("My Reservations")).toBeInTheDocument();
  });

  it("admin toggle switches the list query to all=true", async () => {
    const seenAllParams: string[] = [];
    server.use(
      http.get("/api/reservations/", ({ request }) => {
        seenAllParams.push(new URL(request.url).searchParams.get("all") ?? "");
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 });
      }),
    );
    setRole("admin");
    renderWithProviders(<ReservationsPage />);

    const toggle = await screen.findByLabelText("All reservations");
    // Default view is the caller's own reservations: no all param sent.
    await waitFor(() => expect(seenAllParams.length).toBeGreaterThan(0));
    expect(seenAllParams.every((v) => v === "")).toBe(true);

    fireEvent.click(toggle);
    // After toggling, the refetch carries all=true and the header relabels.
    await waitFor(() =>
      expect(seenAllParams.some((v) => v === "true")).toBe(true),
    );
    expect(screen.getByText("All Reservations")).toBeInTheDocument();
  });

  it("renders an error state when the fetch fails", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ detail: "boom" }, { status: 500 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load reservations. boom",
    );
    expect(screen.queryByText("No reservations yet")).not.toBeInTheDocument();

    // Issue #1320: Retry refetches, and a good empty answer is the empty state.
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry loading reservations" }));
    expect(await screen.findByText("No reservations yet")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("releases an ACTIVE reservation without navigating to its detail modal", async () => {
    const releaseCalls: string[] = [];
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
      http.put("/api/reservations/:id/release", ({ params }) => {
        releaseCalls.push(params.id as string);
        return HttpResponse.json({ ...RESERVATION, status: "COMPLETED" });
      }),
    );
    renderWithProviders(<ReservationsPage />);

    const releaseButton = await screen.findByRole("button", {
      name: `Release reservation ${RESERVATION.id.slice(0, 8)}`,
    });
    fireEvent.click(releaseButton);

    await waitFor(() => expect(releaseCalls).toEqual([RESERVATION.id]));
    // The row's own onClick (which opens the detail modal) must not have
    // fired: the cell's stopPropagation swallowed the click bubble.
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
  });

  it("cancels an ACTIVE reservation through the confirm dialog, and Keep aborts it", async () => {
    const cancelCalls: string[] = [];
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
      http.delete("/api/reservations/:id", ({ params }) => {
        cancelCalls.push(params.id as string);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderWithProviders(<ReservationsPage />);

    const cancelButton = await screen.findByRole("button", {
      name: `Cancel reservation ${RESERVATION.id.slice(0, 8)}`,
    });
    fireEvent.click(cancelButton);

    // The confirm dialog opens; Keep reservation backs out without calling
    // the API.
    const keepButton = await screen.findByRole("button", { name: "Keep reservation" });
    fireEvent.click(keepButton);
    expect(screen.queryByRole("button", { name: "Keep reservation" })).not.toBeInTheDocument();
    expect(cancelCalls).toEqual([]);

    // Re-opening and confirming actually cancels.
    fireEvent.click(cancelButton);
    const confirmButton = await screen.findByRole("button", { name: "Cancel reservation" });
    fireEvent.click(confirmButton);

    await waitFor(() => expect(cancelCalls).toEqual([RESERVATION.id]));
    expect(screen.queryByRole("button", { name: "Cancel reservation" })).not.toBeInTheDocument();
  });

  it("names the reservation in the row's cancel confirm, by short id and purpose", async () => {
    // Rows can reorder under a status refresh (issue #1331), so the confirm
    // must say which reservation it cancels.
    const other = { ...RESERVATION, id: "99999999-0000-0000-0000-000000000000", purpose: null };
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION, other], total: 2, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    // Every row mounts its own (closed) dialog, so read the one that is open.
    const openDescription = () => document.querySelector("dialog[open] p")?.textContent;

    fireEvent.click(await screen.findByRole("button", { name: "Cancel reservation 11111111" }));
    await waitFor(() =>
      expect(openDescription()).toBe(
        'Cancel reservation 11111111 ("fw test")? This releases its devices and cannot be undone.',
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Keep reservation" }));

    // A reservation without a purpose is named by its short id alone.
    fireEvent.click(screen.getByRole("button", { name: "Cancel reservation 99999999" }));
    await waitFor(() =>
      expect(openDescription()).toBe("Cancel reservation 99999999? This releases its devices and cannot be undone."),
    );
  });

  it("the cancel confirm holds a purpose with a stray U+2069, an open isolate, and a separator contained in its <bdi>, the sentence around it exact (issue #1854)", async () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({
          items: [{ ...RESERVATION, purpose: "fw\u2069\u202E test\u2029\u2067x" }],
          total: 1,
          skip: 0,
          limit: 50,
        }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    fireEvent.click(await screen.findByRole("button", { name: "Cancel reservation 11111111" }));
    const text = await waitFor(() => document.querySelector("dialog[open] p") as HTMLElement);
    const bdis = text.querySelectorAll("bdi");
    expect(bdis).toHaveLength(1);
    expect(bdis[0].textContent).toBe("fw\u202E test \u2067x\u2069");
    expect(bdis[0]).toHaveClass("[overflow-wrap:anywhere]");
    expect(text.textContent).toBe(
      'Cancel reservation 11111111 ("fw\u202E test \u2067x\u2069")? This releases its devices and cannot be undone.',
    );
  });

  it("shows Cancel but not Release for a PENDING reservation (issue #841)", async () => {
    const pending = reservationWithStatus("PENDING");
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [pending], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    await screen.findByRole("button", {
      name: `Cancel reservation ${pending.id.slice(0, 8)}`,
    });
    expect(
      screen.queryByRole("button", {
        name: `Release reservation ${pending.id.slice(0, 8)}`,
      }),
    ).not.toBeInTheDocument();
  });

  it("shows Cancel but not Release for a PENDING_PROVISION reservation", async () => {
    const pendingProvision = reservationWithStatus("PENDING_PROVISION");
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [pendingProvision], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    await screen.findByRole("button", {
      name: `Cancel reservation ${pendingProvision.id.slice(0, 8)}`,
    });
    expect(
      screen.queryByRole("button", {
        name: `Release reservation ${pendingProvision.id.slice(0, 8)}`,
      }),
    ).not.toBeInTheDocument();
  });

  it("shows both Release and Cancel for an ACTIVE reservation (regression guard)", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    await screen.findByRole("button", {
      name: `Release reservation ${RESERVATION.id.slice(0, 8)}`,
    });
    expect(
      screen.getByRole("button", {
        name: `Cancel reservation ${RESERVATION.id.slice(0, 8)}`,
      }),
    ).toBeInTheDocument();
  });

  it("puts Cancel before Release in an ACTIVE owner's row, so a refresh that adds Release never moves Cancel", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    const cancel = await screen.findByRole("button", {
      name: `Cancel reservation ${RESERVATION.id.slice(0, 8)}`,
    });
    const actions = [...cancel.parentElement!.querySelectorAll("button")].map((b) => b.textContent);
    expect(actions).toEqual(["Details", "Cancel", "Release"]);
  });

  it("labels the way into a row's details: a Details button on every row opens the detail dialog", async () => {
    const cancelled = { ...reservationWithStatus("CANCELLED"), id: "99999999-2222-3333-4444-555555555555" };
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION, cancelled], total: 2, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    // A terminal row has no Cancel or Release, and still has Details.
    const details = await screen.findByRole("button", { name: "Details of reservation 99999999" });
    expect(details).toHaveTextContent(/^Details$/);
    expect(screen.getByRole("button", { name: "Details of reservation 11111111" })).toHaveTextContent(
      /^Details$/,
    );
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
    fireEvent.click(details);
    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(cancelled.id);
  });

  it("opens the reservation another page asked for in its navigation state, once, and drops the request from history", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    let location: { state: unknown } | null = null;
    function LocationProbe() {
      location = useLocation();
      return null;
    }
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter
          initialEntries={[{ pathname: "/reservations", state: openReservationState(RESERVATION as Reservation) }]}
        >
          <ReservationsPage />
          <LocationProbe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id);
    await waitFor(() => expect(location!.state).toBeNull());
    // Still open after the history entry lost the request.
    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id);
  });

  // Open reservation pressed while the Reservations page is already showing (the
  // editor's toast outlives the editor): the page stays mounted and must still open
  // the booking, and the request is consumed by replacing the entry, not by adding one.
  function renderWithNavigator(entries: Parameters<typeof MemoryRouter>[0]["initialEntries"], index?: number) {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const probe: {
      navigate: ReturnType<typeof useNavigate> | null;
      location: ReturnType<typeof useLocation> | null;
    } = { navigate: null, location: null };
    function Probe() {
      probe.navigate = useNavigate();
      probe.location = useLocation();
      return null;
    }
    const view = render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={entries} initialIndex={index}>
          <Routes>
            <Route path="/reservations" element={<ReservationsPage />} />
            <Route path="/topology/:id" element={<div>editor page</div>} />
          </Routes>
          <Probe />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    return { probe, view };
  }

  it("opens the booking when Open reservation navigates to the page that is already showing, and adds no history entry", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
    );
    const { probe } = renderWithNavigator(["/topology/t-1", "/reservations"], 1);
    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();

    act(() => {
      probe.navigate!("/reservations", { state: openReservationState(RESERVATION as Reservation) });
    });
    await waitFor(() =>
      expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id),
    );
    await waitFor(() => expect(probe.location!.state).toBeNull());

    // Back goes to the entry before the toast's navigation, which never held a
    // request; forward returns to the consumed entry. Neither reopens the dialog.
    fireEvent.click(screen.getByText("close-detail-modal"));
    act(() => probe.navigate!(-1));
    await waitFor(() => expect(probe.location!.pathname).toBe("/reservations"));
    act(() => probe.navigate!(1));
    await waitFor(() => expect(probe.location!.pathname).toBe("/reservations"));
    expect(probe.location!.state).toBeNull();
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
    // One more back passes the page's first entry and reaches the editor, so the
    // consumed request replaced its entry instead of adding one.
    act(() => probe.navigate!(-2));
    await waitFor(() => expect(screen.getByText("editor page")).toBeInTheDocument());
  });

  it("opens the booking when arriving from the editor, and a refresh of the consumed entry opens nothing", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    const { probe, view } = renderWithNavigator(["/topology/t-1"]);
    act(() => {
      probe.navigate!("/reservations", { state: openReservationState(RESERVATION as Reservation) });
    });
    await waitFor(() =>
      expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id),
    );
    await waitFor(() => expect(probe.location!.state).toBeNull());
    const consumed = { pathname: probe.location!.pathname, state: probe.location!.state };
    view.unmount();

    // A refresh mounts the page again on the entry as it now stands.
    renderWithNavigator([consumed]);
    await waitFor(() => expect(screen.getByText("No reservations yet")).toBeInTheDocument());
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
  });

  it("opens a booking the list does not show: the dialog reads it by id", async () => {
    const other = { ...RESERVATION, id: "77777777-2222-3333-4444-555555555555", purpose: "other run" };
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [other], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithNavigator([
      { pathname: "/reservations", state: openReservationState(RESERVATION as Reservation) },
    ]);
    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id);
    await waitFor(() => expect(screen.getByText("other run", ROW_PURPOSE)).toBeInTheDocument());
    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id);
  });

  it.each([
    ["no state", null],
    ["another page's state", { from: "/login" }],
    ["a reservation without an id", { openReservation: { device_ids: [] } }],
    ["a reservation with an empty id", { openReservation: { id: "", device_ids: [] } }],
    ["a reservation without a device list", { openReservation: { id: "abc" } }],
  ])("opens nothing for %s", async (_label, state) => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={[{ pathname: "/reservations", state }]}>
          <ReservationsPage />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await waitFor(() => expect(screen.getByText("No reservations yet")).toBeInTheDocument());
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
  });

  it("shows neither Release nor Cancel for a terminal (CANCELLED) reservation", async () => {
    const cancelled = reservationWithStatus("CANCELLED");
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [cancelled], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
    expect(
      screen.queryByRole("button", {
        name: `Cancel reservation ${cancelled.id.slice(0, 8)}`,
      }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", {
        name: `Release reservation ${cancelled.id.slice(0, 8)}`,
      }),
    ).not.toBeInTheDocument();
  });

  it("cancels a PENDING reservation through the confirm dialog", async () => {
    const pending = reservationWithStatus("PENDING");
    const cancelCalls: string[] = [];
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [pending], total: 1, skip: 0, limit: 50 }),
      ),
      http.delete("/api/reservations/:id", ({ params }) => {
        cancelCalls.push(params.id as string);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderWithProviders(<ReservationsPage />);

    const cancelButton = await screen.findByRole("button", {
      name: `Cancel reservation ${pending.id.slice(0, 8)}`,
    });
    fireEvent.click(cancelButton);

    const confirmButton = await screen.findByRole("button", { name: "Cancel reservation" });
    fireEvent.click(confirmButton);

    await waitFor(() => expect(cancelCalls).toEqual([pending.id]));
  });

  it("closes the detail modal when its onClose fires", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);

    const ownerCell = await screen.findByText("alice");
    fireEvent.click(ownerCell);
    const modal = screen.getByTestId("reservation-detail-modal");
    expect(modal).toHaveTextContent(RESERVATION.id);

    // The mocked modal exposes a close button wired to the real onClose prop.
    fireEvent.click(screen.getByRole("button", { name: "close-detail-modal" }));
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
  });

  it("shows a New Reservation button that opens the create modal", async () => {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    await waitFor(() =>
      expect(screen.getByText("No reservations yet")).toBeInTheDocument(),
    );

    // With no reservation rows there is exactly one <dialog>: the create
    // modal, closed until the button is clicked.
    const dialog = document.querySelector("dialog");
    expect(dialog?.open).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "New Reservation" }));
    expect(dialog?.open).toBe(true);
    expect(screen.getByText("Create Reservation")).toBeInTheDocument();
    // The non-canvas entry point preselects no devices.
    expect(screen.getByText("0 devices selected")).toBeInTheDocument();

    // Closing via Cancel returns the dialog to its closed state.
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(dialog?.open).toBe(false);
  });

  describe("column sort controls (issue #844)", () => {
    interface SeenRequest {
      skip: string | null;
      sortBy: string | null;
      sortDir: string | null;
    }

    function captureRequests(): SeenRequest[] {
      const seen: SeenRequest[] = [];
      server.use(
        http.get("/api/reservations/", ({ request }) => {
          const params = new URL(request.url).searchParams;
          seen.push({
            skip: params.get("skip"),
            sortBy: params.get("sort_by"),
            sortDir: params.get("sort_dir"),
          });
          // total=100 with one item keeps the Pagination nav visible (it
          // hides at total <= limit) without needing 100 seeded rows.
          return HttpResponse.json({ items: [RESERVATION], total: 100, skip: 0, limit: 50 });
        }),
      );
      return seen;
    }

    it("sends no sort params by default and marks every sortable heading aria-sort=none", async () => {
      const seen = captureRequests();
      renderWithProviders(<ReservationsPage />);
      await waitFor(() => expect(seen.length).toBeGreaterThan(0));
      expect(seen[0].sortBy).toBeNull();
      expect(seen[0].sortDir).toBeNull();

      for (const name of ["Owner", "Status", "Period", "Purpose"]) {
        expect(screen.getByRole("columnheader", { name })).toHaveAttribute(
          "aria-sort",
          "none",
        );
      }
    });

    it("clicking a heading sorts ascending, sends sort_by/sort_dir, and resets to page 1", async () => {
      const seen = captureRequests();
      renderWithProviders(<ReservationsPage />);
      await waitFor(() => expect(seen.length).toBeGreaterThan(0));

      // Move off the first page first so the reset is actually observable.
      fireEvent.click(screen.getByText("Next"));
      await waitFor(() => expect(seen.some((r) => r.skip === "50")).toBe(true));

      fireEvent.click(screen.getByRole("button", { name: "Owner" }));
      await waitFor(() =>
        expect(seen.some((r) => r.sortBy === "user_id" && r.sortDir === "asc")).toBe(true),
      );
      const lastAscending = seen[seen.length - 1];
      expect(lastAscending.skip).toBe("0");
      expect(screen.getByRole("columnheader", { name: "Owner" })).toHaveAttribute(
        "aria-sort",
        "ascending",
      );
    });

    it("cycles a heading through ascending, descending, and back to the default on a third click", async () => {
      const seen = captureRequests();
      renderWithProviders(<ReservationsPage />);
      await waitFor(() => expect(seen.length).toBeGreaterThan(0));

      const heading = () => screen.getByRole("button", { name: "Status" });
      const cell = () => screen.getByRole("columnheader", { name: "Status" });

      fireEvent.click(heading());
      await waitFor(() =>
        expect(seen.some((r) => r.sortBy === "status" && r.sortDir === "asc")).toBe(true),
      );
      expect(cell()).toHaveAttribute("aria-sort", "ascending");

      fireEvent.click(heading());
      await waitFor(() =>
        expect(seen.some((r) => r.sortBy === "status" && r.sortDir === "desc")).toBe(true),
      );
      expect(cell()).toHaveAttribute("aria-sort", "descending");

      fireEvent.click(heading());
      await waitFor(() =>
        expect(seen[seen.length - 1]).toEqual({ skip: "0", sortBy: null, sortDir: null }),
      );
      expect(cell()).toHaveAttribute("aria-sort", "none");
    });

    it("switching to a different heading replaces the previous sort", async () => {
      const seen = captureRequests();
      renderWithProviders(<ReservationsPage />);
      await waitFor(() => expect(seen.length).toBeGreaterThan(0));

      fireEvent.click(screen.getByRole("button", { name: "Owner" }));
      await waitFor(() => expect(seen.some((r) => r.sortBy === "user_id")).toBe(true));

      fireEvent.click(screen.getByRole("button", { name: "Purpose" }));
      await waitFor(() =>
        expect(
          seen.some((r) => r.sortBy === "purpose_category" && r.sortDir === "asc"),
        ).toBe(true),
      );
      expect(screen.getByRole("columnheader", { name: "Owner" })).toHaveAttribute(
        "aria-sort",
        "none",
      );
      expect(screen.getByRole("columnheader", { name: "Purpose" })).toHaveAttribute(
        "aria-sort",
        "ascending",
      );
    });

    it("persists the chosen sort through the preferences store", async () => {
      const seen = captureRequests();
      renderWithProviders(<ReservationsPage />);
      await waitFor(() => expect(seen.length).toBeGreaterThan(0));

      fireEvent.click(screen.getByRole("button", { name: "Period" }));
      await waitFor(() =>
        expect(seen.some((r) => r.sortBy === "start_time" && r.sortDir === "asc")).toBe(true),
      );

      expect(usePreferencesStore.getState().getSortState("reservations")).toEqual({
        sortBy: "start_time",
        sortDir: "asc",
      });
      await waitFor(() => expect(patchPreferencesMock).toHaveBeenCalled());
      const lastCall = patchPreferencesMock.mock.calls[patchPreferencesMock.mock.calls.length - 1];
      expect(lastCall[0].extras).toEqual({
        "sort:reservations": { sortBy: "start_time", sortDir: "asc" },
      });
    });

    it("a previously persisted sort is applied on load", async () => {
      usePreferencesStore.setState({
        extras: { "sort:reservations": { sortBy: "purpose_category", sortDir: "desc" } },
      });
      const seen = captureRequests();
      renderWithProviders(<ReservationsPage />);
      await waitFor(() =>
        expect(
          seen.some((r) => r.sortBy === "purpose_category" && r.sortDir === "desc"),
        ).toBe(true),
      );
      expect(screen.getByRole("columnheader", { name: "Purpose" })).toHaveAttribute(
        "aria-sort",
        "descending",
      );
    });
  });
  describe("who sees Cancel and Release on a row (issue #843)", () => {
    const cancelBtn = { name: `Cancel reservation ${RESERVATION.id.slice(0, 8)}` };
    const releaseBtn = { name: `Release reservation ${RESERVATION.id.slice(0, 8)}` };

    function serveOne() {
      server.use(
        http.get("/api/reservations/", () =>
          HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
        ),
      );
    }

    // Issue #2164: Release is open to an admin on any owner's row, as Cancel is.
    it.each([
      ["admin", "admin-id"],
      ["superadmin", "super-id"],
    ])("an %s sees Cancel and Release on another user's row", async (role, id) => {
      serveOne();
      setRole(role, id);
      renderWithProviders(<ReservationsPage />);
      await screen.findByRole("button", cancelBtn);
      expect(screen.getByRole("button", releaseBtn)).toBeInTheDocument();
    });

    it("a non-admin non-owner sees neither", async () => {
      serveOne();
      setRole("user", "stranger-id");
      renderWithProviders(<ReservationsPage />);
      await waitFor(() => expect(screen.getByText("alice")).toBeInTheDocument());
      expect(screen.queryByRole("button", cancelBtn)).not.toBeInTheDocument();
      expect(screen.queryByRole("button", releaseBtn)).not.toBeInTheDocument();
    });

    it("an admin owner sees both", async () => {
      serveOne();
      setRole("admin", "user-1");
      renderWithProviders(<ReservationsPage />);
      await screen.findByRole("button", releaseBtn);
      expect(screen.getByRole("button", cancelBtn)).toBeInTheDocument();
    });

    it("bulk: an admin's cross-owner rows are eligible for Cancel and for Release (issue #2164)", async () => {
      serveOne();
      setRole("admin", "admin-id");
      renderWithProviders(<ReservationsPage />);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Select reservation/ }));

      expect(screen.getByRole("button", { name: "Cancel selected" })).toBeEnabled();
      expect(screen.getByRole("button", { name: "Release selected" })).toBeEnabled();
      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
      expect(await screen.findByText(/^Cancel 1 reservation\?/)).toBeInTheDocument();
    });

    it("bulk: a non-admin non-owner can neither cancel nor release the row", async () => {
      serveOne();
      setRole("user", "stranger-id");
      renderWithProviders(<ReservationsPage />);
      // No row buttons and a checkbox is still offered; both actions are disabled.
      fireEvent.click(await screen.findByRole("checkbox", { name: /Select reservation/ }));
      expect(screen.getByRole("button", { name: "Cancel selected" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Release selected" })).toBeDisabled();
    });
  });

  describe("bulk cancel and release (issue #843)", () => {
    const ME = "me-id";
    const uuid = (n: number) => `0000000${n}-2222-3333-4444-555555555555`;
    const row = (n: number, status: string, userId = ME) => ({
      ...RESERVATION,
      id: uuid(n),
      status,
      user_id: userId,
      owner_name: `owner${n}`,
      purpose: `purpose ${n}`,
    });
    const rowBox = (n: number) =>
      screen.getByRole("checkbox", { name: `Select reservation ${uuid(n).slice(0, 8)}` });
    const selectAllBox = () =>
      screen.getByRole("checkbox", { name: "Select all reservations on this page" });

    function serveList(items: ReturnType<typeof row>[], total = items.length) {
      const seen: URLSearchParams[] = [];
      server.use(
        http.get("/api/reservations/", ({ request }) => {
          seen.push(new URL(request.url).searchParams);
          return HttpResponse.json({ items, total, skip: 0, limit: 50 });
        }),
      );
      return seen;
    }

    beforeEach(() => setRole("user", ME));

    it("a row checkbox selects without opening the detail modal", async () => {
      serveList([row(1, "ACTIVE")]);
      renderWithProviders(<ReservationsPage />);
      const box = await screen.findByRole("checkbox", { name: /Select reservation/ });
      fireEvent.click(box);
      expect(box).toBeChecked();
      expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
      expect(screen.getByRole("status", { name: "Selection" })).toHaveTextContent("1 selected");
    });

    it("select-all takes the current page only and goes indeterminate on a partial selection", async () => {
      // total 100 with two rows: the page holds two, the list holds more.
      serveList([row(1, "ACTIVE"), row(2, "PENDING")], 100);
      renderWithProviders(<ReservationsPage />);
      await screen.findByText("purpose 1", ROW_PURPOSE);

      fireEvent.click(selectAllBox());
      expect(rowBox(1)).toBeChecked();
      expect(rowBox(2)).toBeChecked();
      expect(screen.getByRole("status", { name: "Selection" })).toHaveTextContent("2 selected");
      expect((selectAllBox() as HTMLInputElement).indeterminate).toBe(false);

      fireEvent.click(rowBox(2));
      expect((selectAllBox() as HTMLInputElement).indeterminate).toBe(true);
      expect(selectAllBox()).not.toBeChecked();

      fireEvent.click(selectAllBox());
      expect(rowBox(2)).toBeChecked();
      fireEvent.click(selectAllBox());
      expect(rowBox(1)).not.toBeChecked();
      expect(screen.getByRole("status", { name: "Selection" })).not.toHaveTextContent("selected");
    });

    it("clears the selection when the page changes", async () => {
      const seen = serveList([row(1, "ACTIVE")], 100);
      renderWithProviders(<ReservationsPage />);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Select reservation/ }));
      expect(screen.getByRole("status", { name: "Selection" })).toHaveTextContent("1 selected");

      fireEvent.click(screen.getByText("Next"));
      await waitFor(() => expect(seen.some((p) => p.get("skip") === "50")).toBe(true));
      await waitFor(() =>
        expect(screen.getByRole("status", { name: "Selection" })).not.toHaveTextContent("selected"),
      );
      fireEvent.click(screen.getByText("Prev"));
      await waitFor(() => expect(seen.filter((p) => p.get("skip") === "0").length).toBeGreaterThan(0));
      expect(rowBox(1)).not.toBeChecked();
    });

    it("clears the selection when the sort changes", async () => {
      serveList([row(1, "ACTIVE")]);
      renderWithProviders(<ReservationsPage />);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Select reservation/ }));
      fireEvent.click(screen.getByRole("button", { name: "Status" }));
      await waitFor(() => expect(rowBox(1)).not.toBeChecked());
      expect(screen.getByRole("status", { name: "Selection" })).not.toHaveTextContent("selected");
    });

    it("clears the selection when the all-reservations toggle changes", async () => {
      serveList([row(1, "ACTIVE")]);
      setRole("admin", ME);
      renderWithProviders(<ReservationsPage />);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Select reservation/ }));
      fireEvent.click(screen.getByLabelText("All reservations"));
      await waitFor(() => expect(rowBox(1)).not.toBeChecked());
      expect(screen.getByRole("status", { name: "Selection" })).not.toHaveTextContent("selected");
    });

    it("the confirmation counts what will run and what will be skipped, and why", async () => {
      const calls: string[] = [];
      serveList([
        row(1, "ACTIVE"),
        row(2, "PENDING"),
        row(3, "CANCELLED"),
        row(4, "ACTIVE", "another-user"),
      ]);
      server.use(
        http.delete("/api/reservations/:id", ({ params }) => {
          calls.push(params.id as string);
          return new HttpResponse(null, { status: 204 });
        }),
      );
      renderWithProviders(<ReservationsPage />);
      await screen.findByText("purpose 1", ROW_PURPOSE);
      fireEvent.click(selectAllBox());
      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));

      const desc = await screen.findByText(/Cancel 2 of the 4 selected reservations\?/);
      expect(desc).toHaveTextContent("This releases their devices and cannot be undone.");
      expect(desc).toHaveTextContent("2 will be skipped: 1 already finished, 1 not yours.");

      // Keeping aborts: nothing is sent.
      fireEvent.click(screen.getByRole("button", { name: "Keep reservations" }));
      expect(calls).toEqual([]);

      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
      fireEvent.click(await screen.findByRole("button", { name: "Cancel 2 reservations" }));
      await waitFor(() => expect(calls.sort()).toEqual([uuid(1), uuid(2)]));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled 2 reservations"));
      // The two cancelled rows leave the selection; the two skipped rows stay.
      await waitFor(() =>
        expect(screen.getByRole("status", { name: "Selection" })).toHaveTextContent("2 selected"),
      );
    });

    it("disables an action with an explanation when no selected row is eligible", async () => {
      serveList([row(1, "PENDING"), row(2, "COMPLETED")]);
      renderWithProviders(<ReservationsPage />);
      await screen.findByText("purpose 1", ROW_PURPOSE);
      fireEvent.click(selectAllBox());

      const release = screen.getByRole("button", { name: "Release selected" });
      expect(release).toBeDisabled();
      expect(screen.getByRole("status", { name: "Selection" })).toHaveTextContent(
        "None of the selected reservations can be released: 1 already finished, 1 not active.",
      );
      fireEvent.click(release);
      expect(screen.queryByRole("button", { name: /^Release \d+ reservation/ })).not.toBeInTheDocument();
      // Cancel is still available for the PENDING row.
      expect(screen.getByRole("button", { name: "Cancel selected" })).toBeEnabled();
    });

    it("disables the action buttons while the fan-out is in flight", async () => {
      let release!: () => void;
      const gate = new Promise<void>((resolve) => (release = resolve));
      serveList([row(1, "ACTIVE")]);
      server.use(
        http.delete("/api/reservations/:id", async () => {
          await gate;
          return new HttpResponse(null, { status: 204 });
        }),
      );
      renderWithProviders(<ReservationsPage />);
      fireEvent.click(await screen.findByRole("checkbox", { name: /Select reservation/ }));
      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
      fireEvent.click(await screen.findByRole("button", { name: "Cancel 1 reservation" }));

      await waitFor(() => expect(screen.getByRole("button", { name: "Cancel selected" })).toBeDisabled());
      expect(screen.getByRole("button", { name: "Release selected" })).toBeDisabled();
      expect(screen.getByRole("button", { name: "Clear selection" })).toBeDisabled();

      release();
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Cancelled 1 reservation"));
    });

    it("keeps failed rows selected, reports the counts and reason, and invalidates once", async () => {
      serveList([row(1, "ACTIVE"), row(2, "ACTIVE"), row(3, "ACTIVE")]);
      server.use(
        http.delete("/api/reservations/:id", ({ params }) =>
          params.id === uuid(2)
            ? HttpResponse.json({ detail: "Reservation not found" }, { status: 404 })
            : new HttpResponse(null, { status: 204 }),
        ),
      );
      const client = createQueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      const invalidate = vi.spyOn(client, "invalidateQueries");
      renderWithProviders(<ReservationsPage />, client);
      await screen.findByText("purpose 1", ROW_PURPOSE);
      fireEvent.click(selectAllBox());
      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
      fireEvent.click(await screen.findByRole("button", { name: "Cancel 3 reservations" }));

      await waitFor(() =>
        expect(toastError).toHaveBeenCalledWith("Cancelled 2, failed 1: Reservation not found"),
      );
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(rowBox(2)).toBeChecked();
      expect(rowBox(1)).not.toBeChecked();
      expect(rowBox(3)).not.toBeChecked();
      expect(screen.getByRole("status", { name: "Selection" })).toHaveTextContent("1 selected");
      expect(invalidate).toHaveBeenCalledTimes(1);
      expect(invalidate).toHaveBeenCalledWith({ queryKey: ["reservations"] });
    });

    it("gives only the counts when the failures have different reasons", async () => {
      serveList([row(1, "ACTIVE"), row(2, "ACTIVE")]);
      server.use(
        http.put("/api/reservations/:id/release", ({ params }) =>
          HttpResponse.json(
            { detail: params.id === uuid(1) ? "one reason" : "another reason" },
            { status: 409 },
          ),
        ),
      );
      renderWithProviders(<ReservationsPage />);
      await screen.findByText("purpose 1", ROW_PURPOSE);
      fireEvent.click(selectAllBox());
      fireEvent.click(screen.getByRole("button", { name: "Release selected" }));
      fireEvent.click(await screen.findByRole("button", { name: "Release 2 reservations" }));
      await waitFor(() => expect(toastError).toHaveBeenCalledWith("Released 0, failed 2"));
      expect(rowBox(1)).toBeChecked();
      expect(rowBox(2)).toBeChecked();
    });
  });
});

describe("ReservationsPage keyboard row access (issue #1317)", () => {
  function oneReservation() {
    server.use(
      http.get("/api/reservations/", () =>
        HttpResponse.json({ items: [RESERVATION], total: 1, skip: 0, limit: 50 }),
      ),
    );
  }

  it("Tab reaches the reservation id button and Enter opens the detail dialog", async () => {
    oneReservation();
    const user = userEvent.setup();
    const { navigations } = renderInCountingRouter(<ReservationsPage />, "/reservations");
    const open = await screen.findByRole("button", {
      name: "11111111, open reservation: fw test",
    });
    expect(open).toHaveTextContent("11111111");

    await tabTo(user, open);
    await user.keyboard("{Enter}");

    expect(screen.getByTestId("reservation-detail-modal")).toHaveTextContent(RESERVATION.id);
    expect(navigations).toEqual([]);
  });

  it("a click on the row select checkbox does not open the detail dialog", async () => {
    oneReservation();
    const user = userEvent.setup();
    renderInCountingRouter(<ReservationsPage />, "/reservations");
    const checkbox = await screen.findByRole("checkbox", { name: "Select reservation 11111111" });

    await user.click(checkbox);

    expect(checkbox).toBeChecked();
    expect(screen.queryByTestId("reservation-detail-modal")).not.toBeInTheDocument();
  });
});

describe("ReservationsPage status polling (issue #1331)", () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("refreshes the list while a row provisions, keeping the open dialog and the selection, then stops", async () => {
    let provisioning = "PENDING_PROVISION";
    let calls = 0;
    // Inside the window, and written just now, so the provisioning row is
    // recent work (polled every 4 seconds).
    const inWindow = {
      start_time: "2000-01-01T00:00:00Z",
      end_time: "2999-01-01T00:00:00Z",
      updated_at: new Date().toISOString(),
    };
    server.use(
      http.get("/api/reservations/", () => {
        calls += 1;
        return HttpResponse.json({
          items: [
            { ...RESERVATION, ...inWindow, id: "aaaaaaaa-0000-0000-0000-000000000001", status: provisioning },
            { ...RESERVATION, ...inWindow, id: "bbbbbbbb-0000-0000-0000-000000000002", purpose: "other" },
          ],
          total: 2,
          skip: 0,
          limit: 50,
        });
      }),
    );
    renderWithProviders(<ReservationsPage />);
    const checkbox = await screen.findByRole("checkbox", { name: "Select reservation bbbbbbbb" });
    fireEvent.click(checkbox);
    fireEvent.click(screen.getByRole("button", { name: "aaaaaaaa, open reservation: fw test" }));
    expect(screen.getByTestId("reservation-detail-modal")).toBeInTheDocument();
    expect(calls).toBe(1);

    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_100);
    });
    await waitFor(() => expect(calls).toBe(2));
    expect(screen.getByTestId("reservation-detail-modal")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: "Select reservation bbbbbbbb" })).toBeChecked();

    provisioning = "ACTIVE";
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4_100);
    });
    await waitFor(() => expect(calls).toBe(3));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(20_000);
    });
    expect(calls).toBe(3);
    expect(screen.getByTestId("reservation-detail-modal")).toBeInTheDocument();
  });
});

// Issue #2140: the Topology column shows the topology's NAME, read for the whole
// page in one request; the Type column holds PHYSICAL or CLOUD. An id never stands
// where the name belongs: a topology the read leaves out is deleted, a failed read
// says the name is not available.
describe("ReservationsPage Topology column (issue #2140)", () => {
  const TOPO_A = "aaaaaaaa-0000-4000-8000-000000000001";
  const TOPO_B = "bbbbbbbb-0000-4000-8000-000000000002";
  const rowA = { ...RESERVATION, id: "11111111-0000-4000-8000-00000000000a", topology_id: TOPO_A, purpose: "row a" };
  const rowA2 = { ...RESERVATION, id: "11111111-0000-4000-8000-00000000000b", topology_id: TOPO_A, purpose: "row a2" };
  const rowB = { ...RESERVATION, id: "11111111-0000-4000-8000-00000000000c", topology_id: TOPO_B, purpose: "row b", topology_type: "CLOUD" };
  const rowNone = { ...RESERVATION, id: "11111111-0000-4000-8000-00000000000d", topology_id: null, purpose: "row none" };

  function listOf(...rows: object[]) {
    return http.get("/api/reservations/", () =>
      HttpResponse.json({ items: rows, total: rows.length, skip: 0, limit: 50 }),
    );
  }

  /** The text of the given column's cell in the row whose purpose is `purpose`. */
  function cellOf(purpose: string, heading: string): HTMLElement {
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim());
    const column = headers.indexOf(heading);
    expect(column).toBeGreaterThanOrEqual(0);
    const row = screen.getByText(purpose, ROW_PURPOSE).closest("tr") as HTMLElement;
    return within(row).getAllByRole("cell")[column];
  }

  it("heads the name column Topology and the type column Type, and has no Topo ID heading", async () => {
    server.use(listOf(rowA), http.get("/api/cabling/topologies", () => HttpResponse.json({ items: [] })));
    renderWithProviders(<ReservationsPage />);
    await screen.findByText("row a", ROW_PURPOSE);
    const headers = screen.getAllByRole("columnheader").map((h) => h.textContent?.trim());
    expect(headers).not.toContain("Topo ID");
    expect(headers.indexOf("Type")).toBe(headers.indexOf("Topology") + 1);
    expect(cellOf("row a", "Type")).toHaveTextContent("PHYSICAL");
  });

  it("names each row's topology from one read of the page's distinct ids, never the id", async () => {
    const asked: URLSearchParams[] = [];
    server.use(
      listOf(rowA, rowA2, rowB, rowNone),
      http.get("/api/cabling/topologies", ({ request }) => {
        asked.push(new URL(request.url).searchParams);
        return HttpResponse.json({
          items: [
            { id: TOPO_A, name: "HA pair lab" },
            { id: TOPO_B, name: "cloud edge" },
          ],
          total: 2,
          skip: 0,
          limit: 2,
        });
      }),
    );
    renderWithProviders(<ReservationsPage />);
    await waitFor(() => expect(cellOf("row a", "Topology")).toHaveTextContent("HA pair lab"));
    expect(cellOf("row a2", "Topology")).toHaveTextContent("HA pair lab");
    expect(cellOf("row b", "Topology")).toHaveTextContent("cloud edge");
    expect(cellOf("row b", "Type")).toHaveTextContent("CLOUD");
    expect(cellOf("row none", "Topology").textContent).toBe("-");
    expect(asked).toHaveLength(1);
    expect(asked[0].getAll("id").sort()).toEqual([TOPO_A, TOPO_B]);
    expect(asked[0].get("limit")).toBe("2");
    expect(screen.getByRole("table").textContent).not.toMatch(/aaaaaaaa|bbbbbbbb/);
  });

  it("holds the name in a <bdi> as contained text, with the whole name in the cell's title", async () => {
    server.use(
      listOf(rowA),
      http.get("/api/cabling/topologies", () =>
        HttpResponse.json({ items: [{ id: TOPO_A, name: "lab\u2069\u202Eone" }] }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    await waitFor(() => expect(cellOf("row a", "Topology").querySelector("bdi")).not.toBeNull());
    const cell = cellOf("row a", "Topology");
    expect(cell.querySelector("bdi")?.textContent).toBe("lab\u202Eone");
    expect(cell).toHaveAttribute("title", "lab\u2069\u202Eone");
  });

  it("says Deleted topology for an id the read leaves out", async () => {
    server.use(
      listOf(rowA, rowB),
      http.get("/api/cabling/topologies", () =>
        HttpResponse.json({ items: [{ id: TOPO_A, name: "HA pair lab" }] }),
      ),
    );
    renderWithProviders(<ReservationsPage />);
    await waitFor(() => expect(cellOf("row b", "Topology")).toHaveTextContent("Deleted topology"));
    expect(cellOf("row a", "Topology")).toHaveTextContent("HA pair lab");
  });

  it.each([
    ["a failed read", () => HttpResponse.json({ detail: "boom" }, { status: 500 })],
    ["an answer whose items are not a list", () => HttpResponse.json({ items: {} })],
    ["an answer whose item has no name", () => HttpResponse.json({ items: [{ id: TOPO_A }] })],
    [
      "an answer that holds a topology it did not ask for",
      () => HttpResponse.json({ items: [{ id: "99999999-0000-4000-8000-000000000099", name: "not asked" }] }),
    ],
  ])("says Name not available after %s, never Deleted topology", async (_case, answer) => {
    server.use(listOf(rowA), http.get("/api/cabling/topologies", answer));
    renderWithProviders(<ReservationsPage />);
    await waitFor(
      () => expect(cellOf("row a", "Topology")).toHaveTextContent("Name not available"),
      { timeout: 5000 },
    );
  });

  it("says Loading while the read is out", async () => {
    server.use(
      listOf(rowA),
      http.get("/api/cabling/topologies", async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderWithProviders(<ReservationsPage />);
    await screen.findByText("row a", ROW_PURPOSE);
    expect(cellOf("row a", "Topology")).toHaveTextContent("Loading");
  });

  it("asks nothing when no row on the page has a topology", async () => {
    let asked = 0;
    server.use(
      listOf(rowNone),
      http.get("/api/cabling/topologies", () => {
        asked += 1;
        return HttpResponse.json({ items: [] });
      }),
    );
    renderWithProviders(<ReservationsPage />);
    await screen.findByText("row none", ROW_PURPOSE);
    expect(cellOf("row none", "Topology").textContent).toBe("-");
    expect(asked).toBe(0);
  });
});
