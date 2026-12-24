import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import { describe, it, expect, vi, beforeAll, beforeEach } from "vitest";

// The REAL assistant tab inside the reservation dialog (#1338): the tab stays
// mounted while the dialog is open and is hidden when another tab is active, so
// a thread, a turn still streaming, and the conversation id survive a tab switch.
// The other tabs are stubbed; the assistant talks to MSW.

beforeAll(() => {
  // jsdom has no dialog behavior: opening sets `open` so the dialog's content
  // counts as visible, which the visibility assertions below depend on.
  HTMLDialogElement.prototype.showModal = function (this: HTMLDialogElement) {
    this.setAttribute("open", "");
  };
  HTMLDialogElement.prototype.close = function (this: HTMLDialogElement) {
    this.removeAttribute("open");
  };
});

vi.mock("@/stores/authStore", () => {
  const authState = {
    user: { id: "user-1", role: "user", username: "alice", email: "a@b.c" },
    accessToken: "access-1",
    refreshToken: null,
    setTokens: () => {},
    clearAuth: () => {},
  };
  const useAuthStore = (selector: (state: typeof authState) => unknown) => selector(authState);
  useAuthStore.getState = () => authState;
  useAuthStore.subscribe = () => () => {};
  return { useAuthStore, readStoredTokens: () => null };
});

vi.mock("react-hot-toast", () => ({ default: { error: vi.fn(), success: vi.fn() } }));

vi.mock("@/components/reservations/ReservationInventoryTab", () => ({
  ReservationInventoryTab: () => <div data-testid="inventory-tab">inventory</div>,
}));
vi.mock("@/components/reservations/ReservationRoutesTab", () => ({
  ReservationRoutesTab: () => <div data-testid="routes-tab">routes</div>,
}));
vi.mock("@/components/reservations/ReservationStatusTab", () => ({
  ReservationStatusTab: () => <div data-testid="status-tab">schedule</div>,
}));
vi.mock("@/components/reservations/ReservationWiringTab", () => ({
  ReservationWiringTab: () => <div data-testid="wiring-tab">wiring</div>,
}));

import { server } from "../mocks/server";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import type { Reservation } from "@/types/reservation.types";

const RESERVATION: Reservation = {
  id: "res-1",
  user_id: "user-1",
  owner_name: "alice",
  device_ids: ["d-1"],
  topology_id: "topo-1",
  topology_type: "PHYSICAL",
  purpose: "fw test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-01T00:00:00Z",
};

const STREAM_URL = "/api/ai/reservations/res-1/assistant/stream";
const encoder = new TextEncoder();

function frame(event: string, data: unknown): Uint8Array {
  return encoder.encode(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`);
}

function done(answer: string, conversationId: string) {
  return {
    answer,
    model: "m",
    input_tokens: 1,
    output_tokens: 1,
    stop_reason: "end_turn",
    tool_calls: [],
    tool_iterations: 1,
    conversation_id: conversationId,
    pending_apply: null,
  };
}

/**
 * Answer the stream route: the first turn is held open until `release()` is
 * called, every later turn answers at once. Each request body is recorded.
 */
function holdFirstTurn() {
  const bodies: Record<string, unknown>[] = [];
  let release!: () => void;
  const released = new Promise<void>((resolve) => {
    release = resolve;
  });
  server.use(
    http.post(STREAM_URL, async ({ request }) => {
      bodies.push((await request.json()) as Record<string, unknown>);
      const turn = bodies.length;
      const body = new ReadableStream<Uint8Array>({
        async start(controller) {
          controller.enqueue(frame("token", { text: `answer ${turn}` }));
          if (turn === 1) await released;
          controller.enqueue(frame("done", done(`answer ${turn}`, "conv-1")));
          controller.close();
        },
      });
      return new HttpResponse(body, { headers: { "Content-Type": "text/event-stream" } });
    }),
  );
  return { bodies, release };
}

function renderDialog() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const dialog = (reservation: Reservation | null) => (
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <ReservationDetailModal
          reservation={reservation}
          deviceNames={new Map([["d-1", "fw"]])}
          onClose={vi.fn()}
        />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(dialog(RESERVATION));
  // `null` closes the dialog: the modal stays mounted and renders nothing.
  return { ...view, showReservation: (r: Reservation | null) => view.rerender(dialog(r)) };
}

function showTab(label: string) {
  fireEvent.click(screen.getByRole("button", { name: label }));
}

function ask(question: string) {
  fireEvent.change(screen.getByTestId("assistant-input"), { target: { value: question } });
  fireEvent.click(screen.getByTestId("assistant-send"));
}

beforeEach(() => {
  sessionStorage.clear();
  server.use(
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
    http.get("/api/reservations/:id", () => HttpResponse.json({ detail: "x" }, { status: 404 })),
  );
});

describe("ReservationDetailModal assistant tab (#1338)", () => {
  it("shows a turn that finished while another tab was active and continues its conversation", async () => {
    const { bodies, release } = holdFirstTurn();
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "AI Assistant" }));

    ask("first question");
    await waitFor(() => expect(screen.getByTestId("assistant-streaming")).toBeInTheDocument());
    showTab("Details");
    release();
    await waitFor(() => expect(screen.queryByTestId("assistant-streaming")).not.toBeInTheDocument());

    showTab("AI Assistant");
    expect(screen.getByText("answer 1")).toBeVisible();
    expect(screen.getByText(/Conversation:/)).toBeVisible();

    ask("follow-up");
    expect(await screen.findByText("answer 2")).toBeVisible();
    expect(bodies).toEqual([
      { question: "first question" },
      { question: "follow-up", conversation_id: "conv-1" },
    ]);
  });

  it("keeps the thread across a tab switch after an answer", async () => {
    holdFirstTurn().release();
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "AI Assistant" }));
    ask("first question");
    expect(await screen.findByText("answer 1")).toBeVisible();

    showTab("Inventory");
    expect(screen.getByTestId("inventory-tab")).toBeVisible();
    expect(screen.getByText("answer 1")).not.toBeVisible();
    showTab("AI Assistant");
    expect(screen.getByText("first question")).toBeVisible();
    expect(screen.getByText("answer 1")).toBeVisible();
  });

  it("hides the mounted assistant from keyboard and assistive technology until its tab is shown", async () => {
    const { bodies } = holdFirstTurn();
    renderDialog();
    await screen.findByRole("button", { name: "AI Assistant" });

    // Mounted but hidden: `hidden` is display:none, so nothing inside can take
    // focus or reach the accessibility tree, and mounting sent no request.
    const panel = screen.getByTestId("assistant-panel");
    expect(panel).toHaveAttribute("hidden");
    expect(screen.getByTestId("assistant-input")).not.toBeVisible();
    expect(screen.getByTestId("assistant-send")).not.toBeVisible();
    expect(screen.queryByRole("textbox", { name: "Question" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Start new conversation" })).not.toBeInTheDocument();

    showTab("AI Assistant");
    expect(panel).not.toHaveAttribute("hidden");
    expect(screen.getByRole("textbox", { name: "Question" })).toBeVisible();

    showTab("Wiring");
    expect(panel).toHaveAttribute("hidden");
    expect(screen.queryByRole("textbox", { name: "Question" })).not.toBeInTheDocument();
    expect(bodies).toEqual([]);
  });

  it("never shows one reservation's thread on another", async () => {
    holdFirstTurn().release();
    const { showReservation } = renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "AI Assistant" }));
    ask("first question");
    expect(await screen.findByText("answer 1")).toBeVisible();

    showReservation({ ...RESERVATION, id: "res-2" });
    expect(screen.queryByText("first question")).not.toBeInTheDocument();
    expect(screen.queryByText("answer 1")).not.toBeInTheDocument();
    expect(screen.getByText("New conversation will start on send.")).toBeVisible();
  });

  it("scrolls the thread to the latest message when the assistant tab is shown again", async () => {
    holdFirstTurn().release();
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "AI Assistant" }));
    ask("first question");
    expect(await screen.findByText("answer 1")).toBeVisible();
    showTab("Details");

    // jsdom lays nothing out: give the thread a height and record the writes
    // to its scroll offset, the call the auto-scroll effect makes.
    const thread = screen.getByTestId("assistant-thread");
    const scrollWrites: number[] = [];
    Object.defineProperty(thread, "scrollHeight", { configurable: true, get: () => 480 });
    Object.defineProperty(thread, "scrollTop", {
      configurable: true,
      get: () => 0,
      set: (value: number) => scrollWrites.push(value),
    });
    showTab("AI Assistant");
    expect(scrollWrites).toEqual([480]);
  });
});

describe("ReservationDetailModal AI-proposed change belongs to its reservation (#1338)", () => {
  const KEY = "herd.assistant.conversationId.res-1";
  const PENDING_APPLY = {
    job_id: "jobres1aaaaaaaa",
    version_id: "v-1",
    device_id: "d-1",
    dry_run: true,
    scheduled_for: "2026-06-01T00:00:00Z",
  };

  /** Serve res-1's stream with a dry run scheduled; held until release when `hold`. */
  function serveDryRun(hold: boolean) {
    let release!: () => void;
    const released = new Promise<void>((resolve) => {
      release = resolve;
    });
    server.use(
      http.post(STREAM_URL, () => {
        const body = new ReadableStream<Uint8Array>({
          async start(controller) {
            controller.enqueue(frame("token", { text: "plan" }));
            if (hold) await released;
            controller.enqueue(
              frame("done", { ...done("plan for res-1", "conv-1"), pending_apply: PENDING_APPLY }),
            );
            controller.close();
          },
        });
        return new HttpResponse(body, { headers: { "Content-Type": "text/event-stream" } });
      }),
      http.get("/api/inventory/apply-jobs/:id", () =>
        HttpResponse.json({ detail: "x" }, { status: 404 }),
      ),
    );
    return release;
  }

  it("shows a dry run in the dialog of the reservation whose turn scheduled it", async () => {
    serveDryRun(false);
    renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "AI Assistant" }));
    ask("apply it");
    expect(await screen.findByText("Review AI-proposed change")).toBeInTheDocument();
    expect(screen.getByText("jobres1a")).toBeInTheDocument();
    expect(screen.getAllByText("plan for res-1").length).toBeGreaterThan(0);
  });

  it("never shows a turn's dry run in another reservation's dialog, or after its own reopens", async () => {
    const release = serveDryRun(true);
    const { showReservation } = renderDialog();
    fireEvent.click(await screen.findByRole("button", { name: "AI Assistant" }));
    ask("apply it");
    await waitFor(() => expect(screen.getByTestId("assistant-streaming")).toBeInTheDocument());

    // Close res-1's dialog mid-turn and open res-2's; the turn ends there.
    showReservation(null);
    showReservation({ ...RESERVATION, id: "res-2", purpose: "other" });
    release();
    // The done frame's handler stores the conversation id, then hands the
    // answer and the pending apply to the modal, in one synchronous call.
    await waitFor(() => expect(sessionStorage.getItem(KEY)).toBe("conv-1"));
    await act(async () => {});
    expect(screen.queryByText("Review AI-proposed change")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("jobres1a");

    // Nor does it come back when res-1's own dialog opens again.
    showReservation(null);
    showReservation(RESERVATION);
    await act(async () => {});
    expect(screen.queryByText("Review AI-proposed change")).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("jobres1a");
  });
});
