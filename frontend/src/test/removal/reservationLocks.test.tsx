import { http, HttpResponse } from "msw";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { Link, MemoryRouter, RouterProvider, createMemoryRouter } from "react-router-dom";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: Object.assign((...args: unknown[]) => toastSuccess(...args), {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: vi.fn(),
  }),
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { toastText } from "../toastText";
import { useAuthStore } from "@/stores/authStore";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { ReservationCalendarPage } from "@/pages/ReservationCalendarPage";
import { server } from "../mocks/server";
import { useReservationLocks } from "@/hooks/useReservationLocks";

// The lock on a reservation's Cancel and Release (issue #1799) belongs to the
// reservation, not to the control that sent the action: the Reservations
// page's row buttons, its bulk actions, and the detail modal (opened from the
// list or from the calendar) share it. Driven through the real pages with the
// reservation reads held: an action from one control holds the others until
// the reads land; a failure, or a bulk row whose answer was lost, unlocks at
// once so it can be tried again; a read that lands while the action is still
// out does not unlock it.

const NOW = "2026-01-01T00:00:00Z";
const LATER = "2026-01-01T00:05:00Z";

function reservation(id: string, purpose: string) {
  return {
    id,
    user_id: "user-1",
    owner_name: "Owner",
    device_ids: ["dev-1"],
    topology_id: null,
    topology_type: "physical",
    status: "ACTIVE",
    purpose,
    purpose_category: null,
    start_time: NOW,
    end_time: "2026-01-02T00:00:00Z",
    created_at: NOW,
    updated_at: NOW,
  };
}

type Stored = ReturnType<typeof reservation>;

const A_ID = "res-aaaa-0000-0000-0000-000000000000";
const B_ID = "res-bbbb-0000-0000-0000-000000000000";

let stored: Stored[] = [];
let reads = 0;
let holding = false;
let releaseHeld: () => void = () => {};
let held: Promise<void> = Promise.resolve();
let puts: string[] = [];
let deletes: string[] = [];
// The answer to the next action request; null takes it as the server would.
let nextAnswer: (() => Response | Promise<Response>) | null = null;

function hold() {
  holding = true;
  held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
}

function letGo() {
  holding = false;
  act(() => releaseHeld());
}

/** A reservation read: counted, and held while `holding`. */
async function heldRead<T>(answer: () => T) {
  reads += 1;
  if (holding) await held;
  return HttpResponse.json(answer() as never);
}

function take(id: string, status: string) {
  stored = stored.map((r) => (r.id === id ? { ...r, status, updated_at: LATER } : r));
}

function answerOrTake(apply: () => Response): Response | Promise<Response> {
  const scripted = nextAnswer;
  nextAnswer = null;
  return scripted ? scripted() : apply();
}

function scriptServer() {
  server.use(http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })));
  server.use(
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.get("/api/reservations/calendar", () => heldRead(() => stored)),
    http.get("/api/reservations/", () =>
      heldRead(() => ({ items: stored, total: stored.length, skip: 0, limit: 50 })),
    ),
    http.get("/api/reservations/:id", ({ params }) => heldRead(() => stored.find((r) => r.id === params.id))),
    http.put("/api/reservations/:id/release", ({ params }) => {
      puts.push(String(params.id));
      return answerOrTake(() => {
        take(String(params.id), "COMPLETED");
        return HttpResponse.json(stored.find((r) => r.id === params.id));
      });
    }),
    http.delete("/api/reservations/:id", ({ params }) => {
      deletes.push(String(params.id));
      return answerOrTake(() => {
        take(String(params.id), "CANCELLED");
        return new HttpResponse(null, { status: 204 });
      });
    }),
  );
}

function mount(element: ReactElement, entry: string): QueryClient {
  scriptServer();
  const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[entry]}>{element}</MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

/** The Reservations page beside a link away, and a page with a link back: a route change unmounts it. */
function mountWithElsewhere(): QueryClient {
  scriptServer();
  const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const router = createMemoryRouter(
    [
      {
        path: "/reservations",
        element: (
          <>
            <Link to="/elsewhere">Away</Link>
            <ReservationsPage />
          </>
        ),
      },
      { path: "/elsewhere", element: <Link to="/reservations">Back</Link> },
    ],
    { initialEntries: ["/reservations"] },
  );
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return client;
}

const rowRelease = (id: string) => screen.getByRole("button", { name: `Release reservation ${id.slice(0, 8)}` });
const rowCancel = (id: string) => screen.getByRole("button", { name: `Cancel reservation ${id.slice(0, 8)}` });
const rowBox = (id: string) => screen.getByRole("checkbox", { name: `Select reservation ${id.slice(0, 8)}` });

const modalDialog = () => screen.getByRole("dialog", { name: "Reservation" });

async function openModal(id: string, purpose: string) {
  fireEvent.click(screen.getByRole("button", { name: `${id.slice(0, 8)}, open reservation: ${purpose}` }));
  return within(await screen.findByRole("dialog", { name: "Reservation" }));
}

function expectHeld(button: HTMLElement) {
  expect(button).toHaveAttribute("aria-disabled", "true");
  expect(button).toBeEnabled();
}

function expectFree(button: HTMLElement) {
  expect(button).not.toHaveAttribute("aria-disabled");
  expect(button).toBeEnabled();
}

const errorTexts = () => toastError.mock.calls.map(([message]) => toastText(message));

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  stored = [reservation(A_ID, "lab work"), reservation(B_ID, "soak test")];
  reads = 0;
  holding = false;
  puts = [];
  deletes = [];
  nextAnswer = null;
  useAuthStore.setState({
    user: { id: "user-1", role: "admin", username: "admin", email: "admin@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

afterEach(() => {
  releaseHeld();
  cleanup();
});

describe("one lock per reservation, whichever control sent the action (issue #1799)", () => {
  async function listShown() {
    mount(<ReservationsPage />, "/reservations");
    await screen.findByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` });
  }

  it("a Release sent from the detail modal holds the row's Release until the reads land, and its click sends nothing", async () => {
    await listShown();
    const modal = await openModal(A_ID, "lab work");
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    hold();
    fireEvent.click(modal.getByRole("button", { name: "Release" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Reservation" })).not.toBeInTheDocument());
    // The list still shows the reservation as ACTIVE, with its Release held.
    expectHeld(rowRelease(A_ID));
    expectHeld(rowCancel(A_ID));
    fireEvent.click(rowRelease(A_ID));
    fireEvent.click(rowCancel(A_ID));
    expect(screen.queryByRole("dialog", { name: "Cancel Reservation" })).not.toBeInTheDocument();
    // The other reservation is not locked.
    expectFree(rowRelease(B_ID));
    letGo();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` })).not.toBeInTheDocument(),
    );
    expect(puts).toEqual([A_ID]);
    expect(toastSuccess).toHaveBeenCalledTimes(1);
  });

  it("a Release sent from the row holds the modal's Cancel and Release, opened on the old row", async () => {
    await listShown();
    hold();
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    expectHeld(rowRelease(A_ID));
    const modal = await openModal(A_ID, "lab work");
    const release = modal.getByRole("button", { name: "Release" });
    const cancel = modal.getByRole("button", { name: "Cancel" });
    expectHeld(release);
    expectHeld(cancel);
    fireEvent.click(release);
    fireEvent.click(cancel);
    expect(screen.queryByRole("dialog", { name: "Cancel Reservation" })).not.toBeInTheDocument();
    letGo();
    await waitFor(() => expect(modal.queryByRole("button", { name: "Release" })).not.toBeInTheDocument());
    expect(puts).toEqual([A_ID]);
    expect(deletes).toEqual([]);
  });

  it("a Cancel confirmed in the modal holds the row's Cancel and Release", async () => {
    await listShown();
    const modal = await openModal(A_ID, "lab work");
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    hold();
    fireEvent.click(modal.getByRole("button", { name: "Cancel" }));
    const confirm = await screen.findByRole("dialog", { name: "Cancel Reservation" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel reservation" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation cancelled"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Reservation" })).not.toBeInTheDocument());
    expectHeld(rowCancel(A_ID));
    expectHeld(rowRelease(A_ID));
    fireEvent.click(rowCancel(A_ID));
    expect(screen.queryByRole("dialog", { name: "Cancel Reservation" })).not.toBeInTheDocument();
    letGo();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: `Cancel reservation ${A_ID.slice(0, 8)}` })).not.toBeInTheDocument(),
    );
    expect(deletes).toEqual([A_ID]);
  });

  it("a Release that failed in the modal unlocks the row at once, so the row sends it again", async () => {
    await listShown();
    const modal = await openModal(A_ID, "lab work");
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    hold();
    const dialog = modalDialog();
    nextAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
    fireEvent.click(modal.getByRole("button", { name: "Release" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    // The modal stays open on a failure (looked up again, not through the
    // captured `modal`, which would still find a closed dialog's buttons);
    // the reads it started are still held.
    expect(screen.getByRole("dialog", { name: "Reservation" })).toBe(dialog);
    expectFree(modal.getByRole("button", { name: "Release" }));
    expectFree(rowRelease(A_ID));
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(puts).toEqual([A_ID, A_ID]));
  });

  it("a Cancel that failed in the modal leaves the modal open and unlocks the row at once", async () => {
    await listShown();
    const modal = await openModal(A_ID, "lab work");
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    hold();
    const dialog = modalDialog();
    nextAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
    fireEvent.click(modal.getByRole("button", { name: "Cancel" }));
    const confirm = await screen.findByRole("dialog", { name: "Cancel Reservation" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Cancel reservation" }));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(screen.getByRole("dialog", { name: "Reservation" })).toBe(dialog);
    expectFree(within(dialog).getByRole("button", { name: "Cancel" }));
    expectFree(rowCancel(A_ID));
    expect(deletes).toEqual([A_ID]);
  });

  it("a Release that failed on the row unlocks the modal at once, so the modal sends it again", async () => {
    await listShown();
    hold();
    nextAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expectFree(rowRelease(A_ID));
    const modal = await openModal(A_ID, "lab work");
    const release = modal.getByRole("button", { name: "Release" });
    expectFree(release);
    const dialog = modalDialog();
    nextAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
    fireEvent.click(release);
    await waitFor(() => expect(puts).toEqual([A_ID, A_ID]));
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(2));
    // The modal's own failure leaves it open too.
    expect(screen.getByRole("dialog", { name: "Reservation" })).toBe(dialog);
    expectFree(within(dialog).getByRole("button", { name: "Release" }));
  });

  it("a list read that lands while the Release is out, showing the row changed for another reason, does not unlock it", async () => {
    const client = mount(<ReservationsPage />, "/reservations");
    await screen.findByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` });
    let answer: () => void = () => {};
    nextAnswer = () =>
      new Promise<Response>((resolve) => {
        answer = () => {
          take(A_ID, "COMPLETED");
          resolve(HttpResponse.json(stored.find((r) => r.id === A_ID)));
        };
      });
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(puts).toEqual([A_ID]));
    // Another write changes the row while the Release is out (the poll, or
    // any other read, brings it in): still ACTIVE, a newer latest write.
    stored = stored.map((r) => (r.id === A_ID ? { ...r, purpose: "lab work, extended", updated_at: LATER } : r));
    const before = reads;
    act(() => {
      void client.invalidateQueries({ queryKey: ["reservations", "paginated"] });
    });
    await waitFor(() => expect(reads).toBeGreaterThan(before));
    await screen.findByRole("button", { name: `${A_ID.slice(0, 8)}, open reservation: lab work, extended` });
    expectHeld(rowRelease(A_ID));
    fireEvent.click(rowRelease(A_ID));
    // The Release answers; the read it starts is held, so the row stays locked.
    hold();
    act(() => answer());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    expectHeld(rowRelease(A_ID));
    fireEvent.click(rowRelease(A_ID));
    letGo();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` })).not.toBeInTheDocument(),
    );
    expect(puts).toEqual([A_ID]);
  });

  it("while a row is locked its checkbox is disabled and select-all passes it over", async () => {
    await listShown();
    hold();
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    expect(rowBox(A_ID)).toBeDisabled();
    expect(rowBox(B_ID)).toBeEnabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select all reservations on this page" }));
    expect(rowBox(A_ID)).not.toBeChecked();
    expect(rowBox(B_ID)).toBeChecked();
    expect(within(screen.getByRole("status", { name: "Selection" })).getByText("1 selected")).toBeInTheDocument();
  });
});

describe("a bulk action under the lock (issue #1799)", () => {
  async function listShown() {
    mount(<ReservationsPage />, "/reservations");
    await screen.findByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` });
  }

  it("a row whose answer was lost is unlocked at once, so the bulk action is sent again", async () => {
    await listShown();
    fireEvent.click(rowBox(A_ID));
    hold();
    nextAnswer = () => HttpResponse.error();
    fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Cancel Reservations" })).getByRole("button", {
        name: "Cancel 1 reservation",
      }),
    );
    await waitFor(() =>
      expect(errorTexts()).toEqual([
        "No usable answer came back for 1 reservation, so it may have been cancelled. Check the list before trying again.",
      ]),
    );
    // The reads the bulk action started are still held; the row stays
    // selected and is not locked.
    expect(rowBox(A_ID)).toBeChecked();
    expect(rowBox(A_ID)).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Cancel Reservations" })).getByRole("button", {
        name: "Cancel 1 reservation",
      }),
    );
    await waitFor(() => expect(deletes).toEqual([A_ID, A_ID]));
  });

  it("a selected row that is locked is skipped as already sent, and the confirmation counts only what is sent", async () => {
    await listShown();
    fireEvent.click(rowBox(A_ID));
    fireEvent.click(rowBox(B_ID));
    hold();
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
    const dialog = await screen.findByRole("dialog", { name: "Cancel Reservations" });
    expect(
      within(dialog).getByText(
        "Cancel 1 of the 2 selected reservations? This releases their devices and cannot be undone. 1 will be skipped: 1 already sent.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel 1 reservation" }));
    await waitFor(() => expect(deletes).toEqual([B_ID]));
    expect(puts).toEqual([A_ID]);
  });

  it("when every selected row is locked, the bulk action says so and sends nothing", async () => {
    await listShown();
    fireEvent.click(rowBox(A_ID));
    hold();
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    const cancelSelected = screen.getByRole("button", { name: "Cancel selected" });
    expect(cancelSelected).toBeDisabled();
    expect(cancelSelected).toHaveAccessibleDescription("None of the selected reservations can be cancelled: 1 already sent.");
    fireEvent.click(cancelSelected);
    expect(screen.queryByRole("dialog", { name: "Cancel Reservations" })).not.toBeInTheDocument();
    expect(deletes).toEqual([]);
  });
});

describe("the calendar's detail modal shares the lock (issue #1799)", () => {
  it("a Release sent from the calendar's modal holds the modal's Release when it is opened again on the old block", async () => {
    // Inside the calendar's default week, whenever the test runs.
    const start = new Date(Date.now() - 60 * 60 * 1000).toISOString();
    const end = new Date(Date.now() + 60 * 60 * 1000).toISOString();
    stored = [{ ...reservation(A_ID, "lab work"), start_time: start, end_time: end }];
    mount(<ReservationCalendarPage />, "/reservations/calendar");
    const block = await screen.findByTitle("Owner: lab work");
    fireEvent.click(block);
    let modal = within(await screen.findByRole("dialog", { name: "Reservation" }));
    await waitFor(() => expect(reads).toBeGreaterThanOrEqual(2));
    hold();
    fireEvent.click(modal.getByRole("button", { name: "Release" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Reservation" })).not.toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Owner: lab work"));
    modal = within(await screen.findByRole("dialog", { name: "Reservation" }));
    const release = modal.getByRole("button", { name: "Release" });
    expectHeld(release);
    fireEvent.click(release);
    letGo();
    await waitFor(() => expect(modal.queryByRole("button", { name: "Release" })).not.toBeInTheDocument());
    expect(puts).toEqual([A_ID]);
  });
});

describe("the lock outlives the page and holds against a same-task repeat (issue #1799)", () => {
  it("the list left while the Release is out and entered again while its read is out: the old row's Release is held, and no second PUT is sent", async () => {
    const client = mountWithElsewhere();
    await screen.findByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` });
    let answer: () => void = () => {};
    nextAnswer = () =>
      new Promise<Response>((resolve) => {
        answer = () => {
          take(A_ID, "COMPLETED");
          resolve(HttpResponse.json(stored.find((r) => r.id === A_ID)));
        };
      });
    fireEvent.click(rowRelease(A_ID));
    await waitFor(() => expect(puts).toEqual([A_ID]));
    fireEvent.click(screen.getByRole("link", { name: "Away" }));
    await screen.findByRole("link", { name: "Back" });
    act(() => answer());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    await waitFor(() => expect(client.isMutating()).toBe(0));
    hold();
    fireEvent.click(screen.getByRole("link", { name: "Back" }));
    // The cached list shows the reservation ACTIVE while the read is out.
    const stale = await screen.findByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` });
    expect(client.isFetching()).toBeGreaterThan(0);
    expectHeld(stale);
    expect(rowBox(A_ID)).toBeDisabled();
    fireEvent.click(stale);
    expectFree(rowRelease(B_ID));
    letGo();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` })).not.toBeInTheDocument(),
    );
    expect(rowBox(A_ID)).toBeEnabled();
    expect(puts).toEqual([A_ID]);
  });

  it("two clicks on a row's Release in one task send one PUT", async () => {
    mount(<ReservationsPage />, "/reservations");
    const release = await screen.findByRole("button", { name: `Release reservation ${A_ID.slice(0, 8)}` });
    hold();
    act(() => {
      release.click();
      release.click();
    });
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Reservation released"));
    expect(puts).toEqual([A_ID]);
  });
});

describe("a bulk confirmation with nothing left to send (issue #1799)", () => {
  /** Another control under the same QueryClient that locks a reservation, as a row or the modal does at send. */
  function OtherSender() {
    const locks = useReservationLocks();
    return (
      <button type="button" onClick={() => locks.lock([A_ID])}>
        Other sender
      </button>
    );
  }

  async function confirmationOpen() {
    mount(
      <>
        <OtherSender />
        <ReservationsPage />
      </>,
      "/reservations",
    );
    fireEvent.click(await screen.findByRole("checkbox", { name: `Select reservation ${A_ID.slice(0, 8)}` }));
    fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
    return screen.findByRole("dialog", { name: "Cancel Reservations" });
  }

  it("a row locked while the confirmation is open leaves nothing eligible: Confirm is disabled and sends nothing", async () => {
    const dialog = await confirmationOpen();
    fireEvent.click(screen.getByRole("button", { name: "Other sender" }));
    const confirm = within(dialog).getByRole("button", { name: "Cancel 0 reservations" });
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(deletes).toEqual([]);
    expect(toastError).not.toHaveBeenCalled();
    // Keep still closes it.
    fireEvent.click(within(dialog).getByRole("button", { name: "Keep reservations" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Cancel Reservations" })).not.toBeInTheDocument());
  });

  it("a row locked in the same task as the Confirm click: nothing is sent and the toast says why", async () => {
    const dialog = await confirmationOpen();
    const confirm = within(dialog).getByRole("button", { name: "Cancel 1 reservation" });
    const other = screen.getByRole("button", { name: "Other sender" });
    act(() => {
      other.click();
      confirm.click();
    });
    await waitFor(() =>
      expect(errorTexts()).toEqual([
        "Nothing was sent: every selected reservation was already sent and the list has not been read again yet.",
      ]),
    );
    expect(deletes).toEqual([]);
  });
});
