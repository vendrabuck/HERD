import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// Auth store: by default the logged-in user owns the reservation below.
// The component reads `user` via the selector form, while the shared axios
// client reads tokens via `useAuthStore.getState()` in its request/refresh
// interceptors, so the mock must support both call shapes.
let currentUserId = "owner-1";
let currentRole = "user";
vi.mock("@/stores/authStore", () => {
  const state = () => ({
    user: {
      id: currentUserId,
      role: currentRole,
      username: "alice",
      email: "alice@example.com",
    },
    accessToken: "test-token",
    refreshToken: "test-refresh",
    isAuthenticated: true,
    setTokens: vi.fn(),
    clearAuth: vi.fn(),
    setUser: vi.fn(),
  });
  const useAuthStore = (sel: (s: unknown) => unknown) => sel(state());
  useAuthStore.getState = state;
  return { useAuthStore };
});

// react-hot-toast is fired on save success/failure; stub it so the calls are
// observable without rendering the toaster.
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: { success: (m: string) => toastSuccess(m), error: (m: string) => toastError(m) },
}));

import { server } from "../mocks/server";
import { ReservationStatusTab } from "@/components/reservations/ReservationStatusTab";
import { AVAILABILITY_SETTLE_MS } from "@/hooks/useSettledAvailabilityRequest";
import type { Reservation } from "@/types/reservation.types";
import { toastText } from "../toastText";

const BASE: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: "owner-1",
  owner_name: "alice",
  device_ids: ["d-1", "d-2"],
  topology_id: "abcdef0123456789",
  topology_type: "PHYSICAL",
  purpose: "fw test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-30T12:00:00Z",
};

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

beforeEach(() => {
  currentUserId = "owner-1";
  currentRole = "user";
  toastSuccess.mockReset();
  toastError.mockReset();
});

describe("ReservationStatusTab", () => {
  it("renders status, purpose, and read-only schedule fields", () => {
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);
    expect(screen.getByText("ACTIVE")).toBeInTheDocument();
    expect(screen.getByText("fw test")).toBeInTheDocument();
    expect(screen.getByText("Edit Schedule")).toBeInTheDocument();
    // Not editing yet: no inputs present.
    expect(screen.queryByPlaceholderText("Purpose")).not.toBeInTheDocument();
  });

  it("renders a dash when purpose is null", () => {
    renderWithProviders(
      <ReservationStatusTab reservation={{ ...BASE, purpose: null }} onUpdated={vi.fn()} />,
    );
    expect(screen.getByText("-")).toBeInTheDocument();
  });

  // Issue #2164: an admin or superadmin edits the end time and purpose of
  // another user's reservation as its owner does, in the same statuses; a
  // regular user who is not the owner sees no Edit.
  it.each([
    ["admin", "PENDING", true],
    ["admin", "ACTIVE", true],
    ["admin", "PENDING_PROVISION", false],
    ["admin", "COMPLETED", false],
    ["superadmin", "PENDING", true],
    ["superadmin", "ACTIVE", true],
    ["superadmin", "CANCELLED", false],
    ["user", "ACTIVE", false],
    ["user", "PENDING", false],
  ] as const)("a %s who does not own a %s reservation sees Edit Schedule: %s", (role, status, shown) => {
    currentUserId = "someone-else";
    currentRole = role;
    renderWithProviders(
      <ReservationStatusTab reservation={{ ...BASE, status }} onUpdated={vi.fn()} />,
    );
    if (shown) {
      expect(screen.getByText("Edit Schedule")).toBeInTheDocument();
    } else {
      expect(screen.queryByText("Edit Schedule")).not.toBeInTheDocument();
    }
  });

  it("an admin's end-time save on another user's reservation sends the PATCH and notifies the parent", async () => {
    currentUserId = "admin-9";
    currentRole = "admin";
    let received: unknown = null;
    server.use(
      http.patch("/api/reservations/:id", async ({ request }) => {
        received = await request.json();
        return HttpResponse.json(BASE);
      }),
    );
    const onUpdated = vi.fn();
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={onUpdated} />);
    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2026-06-03T10:00" } });
    fireEvent.click(screen.getByText("Save"));
    await waitFor(() => expect(onUpdated).toHaveBeenCalledTimes(1));
    expect(received).toEqual({ end_time: new Date("2026-06-03T10:00").toISOString() });
  });

  it("hides the edit button when the viewer is not the owner", () => {
    currentUserId = "someone-else";
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);
    expect(screen.queryByText("Edit Schedule")).not.toBeInTheDocument();
  });

  it("hides the edit button on a terminal status even for the owner", () => {
    renderWithProviders(
      <ReservationStatusTab reservation={{ ...BASE, status: "COMPLETED" }} onUpdated={vi.fn()} />,
    );
    expect(screen.queryByText("Edit Schedule")).not.toBeInTheDocument();
  });

  it("reveals editable inputs when Edit Schedule is clicked and hides them on Cancel", () => {
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);

    fireEvent.click(screen.getByText("Edit Schedule"));
    expect(screen.getByPlaceholderText("Purpose")).toBeInTheDocument();
    // Both editors carry an accessible name (issue #1405); the visible
    // captions beside them are plain spans, not labels.
    expect(screen.getByRole("textbox", { name: "Purpose" })).toBeInTheDocument();
    expect(screen.getByLabelText("End time")).toHaveAttribute("type", "datetime-local");
    expect(screen.getByText("Save")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Cancel"));
    expect(screen.queryByPlaceholderText("Purpose")).not.toBeInTheDocument();
    expect(screen.getByText("Edit Schedule")).toBeInTheDocument();
  });

  it("saving a changed purpose calls the update endpoint, toasts, and notifies the parent", async () => {
    let received: unknown = null;
    server.use(
      http.patch("/api/reservations/:id", async ({ request }) => {
        received = await request.json();
        return HttpResponse.json({ ...BASE, purpose: "new purpose" });
      }),
    );
    const onUpdated = vi.fn();
    // Millisecond-precise UTC end_time so only the purpose change shows up in the
    // payload (the untouched end_time round-trips identically and is omitted).
    const res = { ...BASE, end_time: "2026-06-02T00:00:00.000Z" };
    renderWithProviders(<ReservationStatusTab reservation={res} onUpdated={onUpdated} />);

    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByPlaceholderText("Purpose"), {
      target: { value: "new purpose" },
    });
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() => expect(onUpdated).toHaveBeenCalledTimes(1));
    expect(received).toEqual({ purpose: "new purpose" });
    expect(toastSuccess).toHaveBeenCalledWith("Reservation updated");
    // Editor closes on success.
    expect(screen.queryByPlaceholderText("Purpose")).not.toBeInTheDocument();
  });

  it("saving with no changes closes the editor without hitting the endpoint", async () => {
    const patch = vi.fn();
    server.use(
      http.patch("/api/reservations/:id", () => {
        patch();
        return HttpResponse.json(BASE);
      }),
    );
    const onUpdated = vi.fn();
    // The editor seeds the datetime-local field from end_time and only sends it
    // back if the minute-truncated round-trip differs from the stored value.
    // Use a millisecond-precise UTC end_time so opening then saving with no edits
    // round-trips to the identical ISO string, exercising the genuine no-op path.
    const noopRes = { ...BASE, end_time: "2026-06-02T00:00:00.000Z" };
    renderWithProviders(<ReservationStatusTab reservation={noopRes} onUpdated={onUpdated} />);

    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() => expect(screen.getByText("Edit Schedule")).toBeInTheDocument());
    expect(patch).not.toHaveBeenCalled();
    expect(onUpdated).not.toHaveBeenCalled();
  });

  it("toasts an error and keeps the editor open when the update fails", async () => {
    server.use(
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json({ detail: "boom" }, { status: 422 }),
      ),
    );
    const onUpdated = vi.fn();
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={onUpdated} />);

    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByPlaceholderText("Purpose"), {
      target: { value: "changed" },
    });
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("boom"));
    expect(onUpdated).not.toHaveBeenCalled();
    expect(screen.getByPlaceholderText("Purpose")).toBeInTheDocument();
  });

  it("shows the server's duration-cap refusal verbatim (issue #995)", async () => {
    server.use(
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          { detail: "reservation duration exceeds the maximum of 2592000s" },
          { status: 400 },
        ),
      ),
    );
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);

    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByPlaceholderText("Purpose"), {
      target: { value: "changed" },
    });
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "reservation duration exceeds the maximum of 2592000s",
      ),
    );
  });

  it("falls back to a generic message when the error carries no detail", async () => {
    server.use(http.patch("/api/reservations/:id", () => HttpResponse.error()));
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);

    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByPlaceholderText("Purpose"), {
      target: { value: "changed" },
    });
    fireEvent.click(screen.getByText("Save"));

    await waitFor(() => expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the reservation may have been changed. Check it before trying again.",
      ));
  });
});

// Issue #1939: a later end is judged over the added span [old end, new end)
// (RES-PATCH-4). While one is typed, the tab says which booked devices
// another reservation holds in that span and when each is free again; a
// refused extension names them in its toast. Times are computed with the
// same toLocaleString and new Date(local) the tab uses, so any TZ passes.
describe("ReservationStatusTab extension availability (issue #1939)", () => {
  const FREE_AT = "2026-06-02T09:00:00Z";
  const FREE_FROM = `free from ${new Date(FREE_AT).toLocaleString()}`;
  // A local value one day after the stored end, in the viewer's zone.
  const laterLocal = (() => {
    const d = new Date(Date.parse(BASE.end_time) + 24 * 3600 * 1000);
    return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 16);
  })();

  function names() {
    return http.get("/api/inventory/devices", () =>
      HttpResponse.json({
        items: [
          { id: "d-1", name: "router-alpha" },
          { id: "d-2", name: "router-beta" },
        ],
        total: 2,
        skip: 0,
        limit: 500,
      }),
    );
  }

  type Body = {
    device_ids: string[];
    start_time: string;
    end_time: string;
    exclude_reservation_id?: string;
  };

  it("asks over [old end, new end) for the booked devices and lists the busy one", async () => {
    const bodies: Body[] = [];
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        bodies.push(body);
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: id !== "d-2",
            free_at: id === "d-2" ? FREE_AT : null,
            free_at_is_lower_bound: false,
            busy: id === "d-2" ? [{ start_time: "2026-06-02T03:00:00Z", end_time: FREE_AT }] : [],
          })),
        });
      }),
    );
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByText("Edit Schedule"));
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(bodies).toHaveLength(0); // the stored end asks nothing
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: laterLocal } });

    const list = await screen.findByRole("list", { name: "Busy in this window" });
    await waitFor(() => expect(list.textContent).toBe(`router-betaBusy${FREE_FROM}`));
    // Announced: the list is inside the polite status region.
    expect(list.closest('[role="status"]')).not.toBeNull();
    expect(bodies.at(-1)).toEqual({
      device_ids: ["d-1", "d-2"],
      start_time: "2026-06-02T00:00:00Z",
      end_time: new Date(laterLocal).toISOString(),
      exclude_reservation_id: BASE.id,
    });
    expect(screen.getByText("Save")).toBeEnabled();
  });

  it("lists a busy device the names read lacks as Unknown device, never by its id (issue #2140)", async () => {
    const UNLISTED = "9c8b7a6f-0000-4000-8000-0000000000b1";
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: id !== UNLISTED,
            free_at: id === UNLISTED ? FREE_AT : null,
            free_at_is_lower_bound: false,
            busy: id === UNLISTED ? [{ start_time: "2026-06-02T03:00:00Z", end_time: FREE_AT }] : [],
          })),
        });
      }),
    );
    renderWithProviders(
      <ReservationStatusTab reservation={{ ...BASE, device_ids: ["d-1", UNLISTED] }} onUpdated={vi.fn()} />,
    );
    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: laterLocal } });
    const list = await screen.findByRole("list", { name: "Busy in this window" });
    await waitFor(() => expect(list.textContent).toBe(`Unknown deviceBusy${FREE_FROM}`));
    expect(list.textContent).not.toContain(UNLISTED.slice(0, 8));
  });

  it("names a busy device the listing lacks through the batch read (issue #2141)", async () => {
    const INSTANCE = "9c8b7a6f-0000-4000-8000-0000000000c1";
    const batchBodies: string[][] = [];
    server.use(
      names(),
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
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: id !== INSTANCE,
            free_at: id === INSTANCE ? FREE_AT : null,
            free_at_is_lower_bound: false,
            busy: id === INSTANCE ? [{ start_time: "2026-06-02T03:00:00Z", end_time: FREE_AT }] : [],
          })),
        });
      }),
    );
    renderWithProviders(
      <ReservationStatusTab reservation={{ ...BASE, device_ids: ["d-1", INSTANCE] }} onUpdated={vi.fn()} />,
    );
    // Nothing is asked until the schedule is edited.
    await new Promise((r) => setTimeout(r, 20));
    expect(batchBodies).toEqual([]);
    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: laterLocal } });
    const list = await screen.findByRole("list", { name: "Busy in this window" });
    await waitFor(() => expect(list.textContent).toBe(`client-vm-1Busy${FREE_FROM}`));
    expect(batchBodies).toEqual([[INSTANCE]]);
  });

  // Issue #1968: the end's day typed digit by digit (1, then 12) passes through
  // a later end the user never meant; only the settled end is asked about.
  it("asks about a typed end once it has settled, never about the value a digit passed through", async () => {
    const realSetTimeout = globalThis.setTimeout;
    const flush = async () => {
      for (let i = 0; i < 20; i++) {
        await act(() => vi.advanceTimersByTimeAsync(0));
        await act(() => new Promise((resolve) => realSetTimeout(resolve, 0)));
      }
    };
    const bodies: Body[] = [];
    server.use(
      names(),
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as Body;
        bodies.push(body);
        return HttpResponse.json({
          start_time: body.start_time,
          end_time: body.end_time,
          devices: body.device_ids.map((id) => ({
            device_id: id,
            exclusive: true,
            free: true,
            free_at: null,
            free_at_is_lower_bound: false,
            busy: [],
          })),
        });
      }),
    );
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);
      fireEvent.click(screen.getByText("Edit Schedule"));
      // Both later than the stored end (2026-06-02), whatever the viewer's zone.
      fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2026-06-05T12:00" } });
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS - 1));
      await flush();
      fireEvent.change(screen.getByLabelText("End time"), { target: { value: "2026-06-15T12:00" } });
      await act(() => vi.advanceTimersByTimeAsync(AVAILABILITY_SETTLE_MS - 1));
      await flush();
      expect(bodies).toHaveLength(0);
      expect(screen.getByText("Checking availability...")).toBeInTheDocument();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flush();
      expect(bodies.map((b) => b.end_time)).toEqual([new Date("2026-06-15T12:00").toISOString()]);
    } finally {
      vi.useRealTimers();
    }
  });

  it("a refused extension's toast names each busy device and when it is free, a device it cannot name in words (issue #2140)", async () => {
    const sentence = "Time conflict: devices ['d-2', 'eeeeeeee-unlisted'] already reserved in the extended window";
    server.use(
      names(),
      http.post("/api/reservations/availability", () =>
        HttpResponse.json({ detail: "Reservation not found" }, { status: 404 }),
      ),
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          {
            detail: sentence,
            conflicts: [
              {
                device_id: "d-2",
                free_at: FREE_AT,
                free_at_is_lower_bound: true,
                busy: [{ start_time: "2026-06-02T03:00:00Z", end_time: FREE_AT }],
              },
              {
                device_id: "eeeeeeee-unlisted",
                free_at: FREE_AT,
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2026-06-02T03:00:00Z", end_time: FREE_AT }],
              },
            ],
          },
          { status: 409 },
        ),
      ),
    );
    renderWithProviders(<ReservationStatusTab reservation={BASE} onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: laterLocal } });
    // A failed check is said and does not block the save.
    await screen.findByText(/Could not check availability for this window\. Reservation not found/);
    fireEvent.click(screen.getByText("Save"));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Update refused: 2 devices are booked in this window\n" +
          `⁨router-beta⁩: busy in this window, ${FREE_FROM} at the earliest\n` +
          `Unknown device: busy in this window, ${FREE_FROM}`,
      ),
    );
    expect(String(toastError.mock.calls.at(-1)?.[0])).not.toMatch(/eeeeeeee|Time conflict/);
  });

  it("a refused extension's toast says Hidden device, with no time, for an entry that has none", async () => {
    server.use(
      names(),
      http.post("/api/inventory/devices/batch", () => HttpResponse.json({ items: [] })),
      http.post("/api/reservations/availability", () =>
        HttpResponse.json(
          { detail: "You do not have access to one or more requested devices" },
          { status: 403 },
        ),
      ),
      http.patch("/api/reservations/:id", () =>
        HttpResponse.json(
          {
            detail: "Time conflict: devices ['eeeeeeee-hidden', 'd-2'] already reserved in the extended window",
            conflicts: [
              { device_id: "eeeeeeee-hidden" },
              {
                device_id: "d-2",
                free_at: FREE_AT,
                free_at_is_lower_bound: false,
                busy: [{ start_time: "2026-06-02T03:00:00Z", end_time: FREE_AT }],
              },
            ],
          },
          { status: 409 },
        ),
      ),
    );
    const held = { ...BASE, device_ids: ["eeeeeeee-hidden", "d-2"] };
    renderWithProviders(<ReservationStatusTab reservation={held} onUpdated={vi.fn()} />);
    fireEvent.click(screen.getByText("Edit Schedule"));
    fireEvent.change(screen.getByLabelText("End time"), { target: { value: laterLocal } });
    await screen.findByText(/Could not check availability for this window\. You do not have access to one or more/);
    fireEvent.click(screen.getByText("Save"));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Update refused: 2 devices are booked in this window\n" +
          "Hidden device: busy in this window\n" +
          `\u2068router-beta\u2069: busy in this window, ${FREE_FROM}`,
      ),
    );
  });
});
