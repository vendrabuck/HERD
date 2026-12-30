import { http, HttpResponse } from "msw";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// The toast surface, spied so a test reads every text a toast was given.
const { toastSuccess, toastError } = vi.hoisted(() => ({ toastSuccess: vi.fn(), toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: Object.assign((...args: unknown[]) => toastSuccess(...args), {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: vi.fn(),
  }),
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import { longRunningDeclaredText } from "@/lib/longRunning";
import type { Reservation, ReservationStatus } from "@/types/reservation.types";
import { server } from "../mocks/server";
import { toastText } from "../toastText";

// The holder's long-running test declaration on the detail modal's Details tab
// (issue #1943, RES-LONGRUN-7), driven through the real modal, its real hooks,
// and the real API client; only the network answers are scripted.

const OWNER = "owner-1";
const DECLARED_AT = "2026-06-01T08:30:00Z";

const BASE: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: OWNER,
  owner_name: "alice",
  device_ids: [],
  topology_id: null,
  topology_type: "PHYSICAL",
  purpose: "soak",
  purpose_category: null,
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-30T12:00:00Z",
  long_running_declared_at: null,
  long_running_note: null,
};

// Every status, classified: does the owner get the control in it? A status
// added to the type fails the enumeration below until it is listed here.
const OWNER_MAY_EDIT: Record<ReservationStatus, boolean> = {
  PENDING: true,
  ACTIVE: true,
  PENDING_PROVISION: false,
  COMPLETED: false,
  CANCELLED: false,
  FAILED: false,
};

let stored: Reservation;
let requests: { method: string; body: unknown }[];
let writeAnswer: (() => Response | Promise<Response>) | null;
// When set, every read of the reservation by id waits for it (a held read).
let byIdHeld: Promise<void> | null;
let byIdReads: number;

function setCaller(id: string, role = "user") {
  useAuthStore.setState({
    user: { id, role, username: "u", email: "u@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

function serve() {
  server.use(http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })));
  server.use(
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.get("/api/reservations/", () => HttpResponse.json({ items: [stored], total: 1, skip: 0, limit: 50 })),
    http.get("/api/reservations/:id", async () => {
      byIdReads += 1;
      if (byIdHeld) await byIdHeld;
      return HttpResponse.json(stored);
    }),
    http.put("/api/reservations/:id/long-running", async ({ request }) => {
      const body = (await request.json()) as { note: string | null };
      requests.push({ method: "PUT", body });
      if (writeAnswer) return writeAnswer();
      stored = {
        ...stored,
        long_running_declared_at: stored.long_running_declared_at ?? DECLARED_AT,
        long_running_note: body.note,
      };
      return HttpResponse.json(stored);
    }),
    http.delete("/api/reservations/:id/long-running", () => {
      requests.push({ method: "DELETE", body: null });
      if (writeAnswer) return writeAnswer();
      stored = { ...stored, long_running_declared_at: null, long_running_note: null };
      return HttpResponse.json(stored);
    }),
  );
}

function renderModal(reservation: Reservation) {
  stored = reservation;
  serve();
  const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ReservationDetailModal reservation={reservation} deviceNames={new Map()} onClose={vi.fn()} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

function section() {
  return within(screen.getByRole("group", { name: "Long-running test" }));
}

beforeEach(() => {
  requests = [];
  writeAnswer = null;
  byIdHeld = null;
  byIdReads = 0;
  toastSuccess.mockClear();
  toastError.mockClear();
  setCaller(OWNER);
});

afterEach(() => cleanup());

describe("the long-running test on the Details tab (RES-LONGRUN-7)", () => {
  it("the owner of an ACTIVE reservation declares one with a note, and the modal shows it", async () => {
    renderModal(BASE);
    expect(section().getByText("Not declared")).toBeInTheDocument();
    expect(section().queryByRole("button", { name: "Clear long-running test" })).toBeNull();
    const field = section().getByLabelText(/^Note \(optional, up to 200 characters\)$/);
    expect(field).toHaveAttribute("maxlength", "200");
    fireEvent.change(field, { target: { value: "week-long soak" } });
    fireEvent.click(section().getByRole("button", { name: "Save long-running test" }));
    await waitFor(() => expect(section().getByText(longRunningDeclaredText(DECLARED_AT))).toBeInTheDocument());
    expect(requests).toEqual([{ method: "PUT", body: { note: "week-long soak" } }]);
    expect(section().getByText("week-long soak", { selector: "p" })).toBeInTheDocument();
    expect(section().getByRole("button", { name: "Clear long-running test" })).toBeInTheDocument();
    expect(toastSuccess).toHaveBeenCalledWith("Long-running test saved");
    expect(toastError).not.toHaveBeenCalled();
  });

  it("an empty note declares with a null note", async () => {
    renderModal(BASE);
    fireEvent.click(section().getByRole("button", { name: "Save long-running test" }));
    await waitFor(() => expect(requests).toEqual([{ method: "PUT", body: { note: null } }]));
  });

  it("the declared time is shown in local time, and the field starts from the stored note", () => {
    renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: "traffic run" });
    expect(longRunningDeclaredText(DECLARED_AT)).toBe(
      `Long-running test declared ${new Date(DECLARED_AT).toLocaleString()}`,
    );
    expect(section().getByText(longRunningDeclaredText(DECLARED_AT))).toBeInTheDocument();
    expect(section().getByLabelText(/^Note/)).toHaveValue("traffic run");
  });

  it("the owner clears a declaration, and the modal shows it undeclared with no Clear", async () => {
    renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: "traffic run" });
    fireEvent.click(section().getByRole("button", { name: "Clear long-running test" }));
    await waitFor(() => expect(section().getByText("Not declared")).toBeInTheDocument());
    expect(requests).toEqual([{ method: "DELETE", body: null }]);
    expect(section().queryByRole("button", { name: "Clear long-running test" })).toBeNull();
    expect(section().queryByText("traffic run", { selector: "p" })).toBeNull();
    expect(toastSuccess).toHaveBeenCalledWith("Long-running test cleared");
  });

  it.each(["save", "clear"] as const)(
    "a %s's answer is shown at once, while the reads it starts are still out",
    async (action) => {
      renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: "old" });
      await waitFor(() => expect(byIdReads).toBe(1));
      let release: () => void = () => {};
      byIdHeld = new Promise<void>((resolve) => {
        release = resolve;
      });
      if (action === "save") {
        fireEvent.change(section().getByLabelText(/^Note/), { target: { value: "new" } });
        fireEvent.click(section().getByRole("button", { name: "Save long-running test" }));
        await waitFor(() => expect(section().getByText("new", { selector: "p" })).toBeInTheDocument());
      } else {
        fireEvent.click(section().getByRole("button", { name: "Clear long-running test" }));
        await waitFor(() => expect(section().getByText("Not declared")).toBeInTheDocument());
        expect(section().queryByRole("button", { name: "Clear long-running test" })).toBeNull();
      }
      // The read the write started has gone out and has not been answered.
      await waitFor(() => expect(byIdReads).toBe(2));
      release();
    },
  );

  it.each(Object.entries(OWNER_MAY_EDIT) as [ReservationStatus, boolean][])(
    "for its owner, a %s reservation offers the control: %s",
    (status, offered) => {
      renderModal({ ...BASE, status, long_running_declared_at: DECLARED_AT, long_running_note: "kept" });
      // Anyone who opens it sees the declared state and the note.
      expect(section().getByText(longRunningDeclaredText(DECLARED_AT))).toBeInTheDocument();
      expect(section().getByText("kept", { selector: "p" })).toBeInTheDocument();
      expect(section().queryByRole("button", { name: "Save long-running test" }) !== null).toBe(offered);
      expect(section().queryByRole("button", { name: "Clear long-running test" }) !== null).toBe(offered);
      expect(section().queryByLabelText(/^Note/) !== null).toBe(offered);
    },
  );

  it("every reservation status is classified", () => {
    const all: ReservationStatus[] = ["PENDING", "PENDING_PROVISION", "ACTIVE", "COMPLETED", "CANCELLED", "FAILED"];
    expect(Object.keys(OWNER_MAY_EDIT).sort()).toEqual([...all].sort());
  });

  it.each(["admin", "superadmin", "user"])(
    "a %s who does not own it sees a declaration and its note but no control",
    (role) => {
      setCaller("someone-else", role);
      renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: "kept" });
      expect(section().getByText(longRunningDeclaredText(DECLARED_AT))).toBeInTheDocument();
      expect(section().getByText("kept", { selector: "p" })).toBeInTheDocument();
      expect(section().queryByRole("button")).toBeNull();
      expect(section().queryByRole("textbox")).toBeNull();
    },
  );

  it("someone who does not own an undeclared reservation sees nothing of it", () => {
    setCaller("someone-else", "admin");
    renderModal(BASE);
    expect(screen.queryByRole("group", { name: "Long-running test" })).toBeNull();
  });

  it("the note is text, never markup", () => {
    const note = '<b id="injected">bold</b> & <script>x()</script>';
    renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: note });
    expect(section().getByText(note, { selector: "p" })).toBeInTheDocument();
    expect(document.getElementById("injected")).toBeNull();
  });

  it("a refused save toasts the server's text and changes nothing shown", async () => {
    writeAnswer = () =>
      HttpResponse.json(
        { detail: "Only a pending or active reservation can declare a long-running test" },
        { status: 409 },
      );
    renderModal(BASE);
    fireEvent.click(section().getByRole("button", { name: "Save long-running test" }));
    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith(
        "Only a pending or active reservation can declare a long-running test",
      ),
    );
    expect(section().getByText("Not declared")).toBeInTheDocument();
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("a failed save with no text toasts the fallback", async () => {
    writeAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
    renderModal(BASE);
    fireEvent.click(section().getByRole("button", { name: "Save long-running test" }));
    await waitFor(() => expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the long-running test may have been saved. Check the reservation before trying again.",
      ));
  });

  it("Save and Clear are disabled while a request is out, so a second click sends nothing", async () => {
    let answer: () => void = () => {};
    writeAnswer = () =>
      new Promise<Response>((resolve) => {
        answer = () => resolve(HttpResponse.json({ ...stored, long_running_note: "x" }));
      });
    renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: "old" });
    const save = section().getByRole("button", { name: "Save long-running test" });
    const clear = section().getByRole("button", { name: "Clear long-running test" });
    fireEvent.click(save);
    await waitFor(() => expect(save).toBeDisabled());
    expect(clear).toBeDisabled();
    fireEvent.click(save);
    fireEvent.click(clear);
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Long-running test saved"));
    expect(requests.map((r) => r.method)).toEqual(["PUT"]);
  });

  it("Save and Clear are disabled while a Clear is out, so a second click sends nothing", async () => {
    let answer: () => void = () => {};
    writeAnswer = () =>
      new Promise<Response>((resolve) => {
        answer = () => resolve(HttpResponse.json({ ...stored, long_running_declared_at: null, long_running_note: null }));
      });
    renderModal({ ...BASE, long_running_declared_at: DECLARED_AT, long_running_note: "old" });
    const save = section().getByRole("button", { name: "Save long-running test" });
    const clear = section().getByRole("button", { name: "Clear long-running test" });
    fireEvent.click(clear);
    await waitFor(() => expect(clear).toBeDisabled());
    expect(save).toBeDisabled();
    fireEvent.click(clear);
    fireEvent.click(save);
    answer();
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Long-running test cleared"));
    expect(requests.map((r) => r.method)).toEqual(["DELETE"]);
  });
});
