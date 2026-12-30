import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// The Modal uses a native <dialog>. The global test setup (src/test/setup.ts)
// stubs showModal/close so they toggle the `open` attribute, which keeps the
// dialog's contents in the accessibility tree for getByRole queries.

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual<typeof import("react-router-dom")>("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

// Capture toast.error so the revert-on-failure path can be asserted without
// rendering the real toaster.
const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({
  default: { success: vi.fn(), error: toastError },
}));

// Auth store: id and role are mutable per test so the same reservation can be
// viewed as its owner, an admin, or an unrelated third user.
let currentUserId = "owner-1";
let currentUserRole = "user";
vi.mock("@/stores/authStore", () => {
  const state = () => ({
    user: { id: currentUserId, role: currentUserRole, username: "alice", email: "a@b.c" },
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

// The categories list and the set-category mutation are the two hooks under
// test; everything else on this module is stubbed the same way as the sibling
// ReservationDetailModalEditTopology.test.tsx so the modal renders without a
// QueryClient.
const { setPurposeCategoryMutateAsync, purposeCategoryPendingRef } = vi.hoisted(() => ({
  setPurposeCategoryMutateAsync: vi.fn(),
  purposeCategoryPendingRef: { current: false },
}));
vi.mock("@/api/reservations", () => ({
  useCancelReservation: () => ({ mutate: vi.fn(), isPending: false }),
  useReleaseReservation: () => ({ mutate: vi.fn(), isPending: false }),
  // The long-running test section (issue #1943) is driven through the real
  // hooks in LongRunningSection.test.tsx.
  useDeclareLongRunning: () => ({ mutate: vi.fn(), isPending: false }),
  useClearLongRunning: () => ({ mutate: vi.fn(), isPending: false }),
  usePurposeCategories: () => ({
    data: { categories: ["qa_regression", "training"] },
  }),
  useSetPurposeCategory: () => ({
    mutateAsync: setPurposeCategoryMutateAsync,
    isPending: purposeCategoryPendingRef.current,
  }),
  useClassifyPurpose: () => ({ mutateAsync: vi.fn(), isPending: false }),
  // Issue #1331: the modal reads the reservation by id; no answer here, so it
  // shows the snapshot prop these tests drive.
  useReservation: () => ({ data: undefined }),
  // The activity figure (issue #1946) is driven through the real hook in
  // ActivitySection.test.tsx.
  useReservationActivity: () => ({ data: undefined, isLoading: false, isError: false }),
}));
// The reservation lock (issue #1799) is driven through the Reservations page
// in src/test/removal/; stub it here for the same no-QueryClient reason.
vi.mock("@/hooks/useReservationLocks", () => ({
  useReservationLocks: () => ({
    isLocked: () => false,
    lock: (ids: string[]) => ids,
    unlock: vi.fn(),
    holdUntilRead: vi.fn(),
    send: vi.fn(),
  }),
}));
vi.mock("@/api/ai", () => ({
  useAIStatus: () => ({ data: { enabled: false } }),
}));
vi.mock("@/api/templates", () => ({
  useTemplates: () => ({ data: [] }),
}));
// The dialog names devices the listing lacks through the batch read (issue
// #2075); these tests name every device, so the read never answers.
vi.mock("@/api/inventory", () => ({
  useDevicesByIds: () => ({ isSuccess: false, data: undefined }),
  useAllDeviceNames: () => ({ isSuccess: false, isError: false, data: undefined }),
}));

vi.mock("@/components/reservations/ReservationInventoryTab", () => ({
  ReservationInventoryTab: () => <div data-testid="inventory-tab" />,
}));
vi.mock("@/components/reservations/ReservationRoutesTab", () => ({
  ReservationRoutesTab: () => <div data-testid="routes-tab" />,
}));
vi.mock("@/components/reservations/ReservationStatusTab", () => ({
  ReservationStatusTab: () => <div data-testid="status-tab" />,
}));
vi.mock("@/components/reservations/AIAssistantTab", () => ({
  AIAssistantTab: () => <div data-testid="assistant-tab" />,
}));
vi.mock("@/components/reservations/AIApplyConfirmModal", () => ({
  AIApplyConfirmModal: () => <div data-testid="ai-apply-modal" />,
}));
vi.mock("@/components/reservations/EditDevicesModal", () => ({
  EditDevicesModal: () => <div data-testid="edit-devices-modal" />,
}));

import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import type { Reservation } from "@/types/reservation.types";
import { toastText } from "../toastText";

const BASE: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: "owner-1",
  owner_name: "alice",
  device_ids: ["d-1", "d-2"],
  topology_id: "topo-123",
  topology_type: "PHYSICAL",
  purpose: "fw test",
  purpose_category: null,
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-30T12:00:00Z",
};

function renderModal(reservation: Reservation) {
  return render(
    <ReservationDetailModal reservation={reservation} deviceNames={new Map()} onClose={vi.fn()} />,
  );
}

beforeEach(() => {
  currentUserId = "owner-1";
  currentUserRole = "user";
  purposeCategoryPendingRef.current = false;
  setPurposeCategoryMutateAsync.mockReset();
  toastError.mockReset();
});

describe("ReservationDetailModal purpose category", () => {
  it("shows an editable select for the owner", () => {
    renderModal(BASE);
    expect(screen.getByLabelText("Purpose category")).toBeInTheDocument();
  });

  it("shows an editable select for an admin who does not own the reservation", () => {
    currentUserId = "admin-1";
    currentUserRole = "admin";
    renderModal(BASE);
    expect(screen.getByLabelText("Purpose category")).toBeInTheDocument();
  });

  it("hides the select and shows a read-only tag for a third user", () => {
    currentUserId = "someone-else";
    currentUserRole = "user";
    renderModal(BASE);
    expect(screen.queryByLabelText("Purpose category")).not.toBeInTheDocument();
    expect(screen.getByText("Unclassified")).toBeInTheDocument();
  });

  it("remains editable on a terminal (COMPLETED) reservation for the owner", () => {
    renderModal({ ...BASE, status: "COMPLETED" });
    expect(screen.getByLabelText("Purpose category")).toBeInTheDocument();
  });

  it("shows the current category label as the read-only tag for a non-owner, non-admin", () => {
    currentUserId = "someone-else";
    renderModal({ ...BASE, purpose_category: "training" });
    expect(screen.getByText("Training")).toBeInTheDocument();
  });

  it("renders the fetched category options with their labels in the select", () => {
    renderModal(BASE);
    const select = screen.getByLabelText("Purpose category");
    expect(within(select).getByText("Unclassified")).toBeInTheDocument();
    expect(within(select).getByText("QA and regression")).toBeInTheDocument();
    expect(within(select).getByText("Training")).toBeInTheDocument();
  });

  it("optimistically updates on a successful change and does not toast an error", async () => {
    setPurposeCategoryMutateAsync.mockResolvedValue({ ...BASE, purpose_category: "training" });
    renderModal(BASE);
    const select = screen.getByLabelText("Purpose category") as HTMLSelectElement;

    fireEvent.change(select, { target: { value: "training" } });

    expect(select.value).toBe("training");
    await waitFor(() =>
      expect(setPurposeCategoryMutateAsync).toHaveBeenCalledWith({
        id: BASE.id,
        purposeCategory: "training",
      }),
    );
    expect(toastError).not.toHaveBeenCalled();
    expect(select.value).toBe("training");
  });

  it("reverts to the previous value and toasts an error when the PATCH fails", async () => {
    setPurposeCategoryMutateAsync.mockRejectedValue({
      response: { status: 409, data: { detail: "not allowed" } },
    });
    renderModal(BASE);
    const select = screen.getByLabelText("Purpose category") as HTMLSelectElement;

    // BASE has purpose_category: null, so the select starts on "Unclassified".
    fireEvent.change(select, { target: { value: "qa_regression" } });
    expect(select.value).toBe("qa_regression");

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("not allowed"));
    expect(select.value).toBe("");
  });

  it("falls back to a generic error message when the server sends no detail", async () => {
    setPurposeCategoryMutateAsync.mockRejectedValue(new Error("network down"));
    renderModal(BASE);
    const select = screen.getByLabelText("Purpose category") as HTMLSelectElement;

    fireEvent.change(select, { target: { value: "training" } });

    await waitFor(() =>
      expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the purpose category may have been changed. Check the reservation before trying again.",
      ),
    );
    expect(select.value).toBe("");
  });

  it("resets the displayed value when switching to a different reservation", () => {
    const { rerender } = render(
      <ReservationDetailModal reservation={BASE} deviceNames={new Map()} onClose={vi.fn()} />,
    );
    expect((screen.getByLabelText("Purpose category") as HTMLSelectElement).value).toBe("");

    const other: Reservation = {
      ...BASE,
      id: "99999999-8888-7777-6666-555555555555",
      purpose_category: "qa_regression",
    };
    rerender(
      <ReservationDetailModal reservation={other} deviceNames={new Map()} onClose={vi.fn()} />,
    );
    expect((screen.getByLabelText("Purpose category") as HTMLSelectElement).value).toBe(
      "qa_regression",
    );
  });
});

// AI purpose suggestion display (issue #646 phase 2, ADR 0013 point 9). This
// modal only ever shows the suggestion read-only; accept/dismiss live on the
// admin review page (see PurposeReviewPage.test.tsx).
describe("ReservationDetailModal AI purpose suggestion", () => {
  const SUGGESTION = {
    distribution: [
      { category: "training", probability: 0.65 },
      { category: "qa_regression", probability: 0.25 },
      { category: "other", probability: 0.1 },
    ],
    top_category: "training",
    pass: "end" as const,
    model: "test-model",
    rationale: "session transcript references onboarding",
    generated_at: "2026-06-01T12:00:00Z",
    signals_used: ["purpose_text", "assistant_transcript"],
  };

  it("renders nothing extra when the reservation carries no suggestion", () => {
    renderModal(BASE);
    expect(screen.queryByText(/AI suggested:/)).not.toBeInTheDocument();
  });

  it("shows the suggestion with its rationale as a title tooltip", () => {
    renderModal({ ...BASE, purpose_suggestion: SUGGESTION });
    const line = screen.getByText(/AI suggested: Training 65%/);
    expect(line).toBeInTheDocument();
    expect(line).toHaveAttribute("title", SUGGESTION.rationale);
  });

  it("appends a dismissed marker once purpose_suggestion_dismissed_at is set", () => {
    renderModal({
      ...BASE,
      purpose_suggestion: SUGGESTION,
      purpose_suggestion_dismissed_at: "2026-06-02T00:00:00Z",
    });
    expect(screen.getByText(/AI suggested: Training 65% \(dismissed\)/)).toBeInTheDocument();
  });

  it("marks a suggestion answered with keys withheld, showing only what the answer holds (RES-PURPOSE-17)", () => {
    const { distribution: _dropped, ...withoutDistribution } = SUGGESTION;
    renderModal({
      ...BASE,
      purpose_suggestion: withoutDistribution as typeof SUGGESTION,
      purpose_suggestion_withheld: true,
    });
    const line = screen.getByText(/AI suggested:/);
    expect(line).toHaveTextContent(/^AI suggested: Training$/);
    expect(screen.getByText("Values withheld")).toBeInTheDocument();
  });

  it("says the category is not shown when the withheld answer has none", () => {
    const { distribution: _d, top_category: _t, ...rest } = SUGGESTION;
    renderModal({
      ...BASE,
      purpose_suggestion: rest as typeof SUGGESTION,
      purpose_suggestion_withheld: true,
    });
    expect(screen.getByText(/AI suggested:/)).toHaveTextContent(
      /^AI suggested: category not shown$/,
    );
  });

  it("shows no marker when the flag is false or missing", () => {
    const { unmount } = renderModal({
      ...BASE,
      purpose_suggestion: SUGGESTION,
      purpose_suggestion_withheld: false,
    });
    expect(screen.getByText(/AI suggested: Training 65%/)).toBeInTheDocument();
    expect(screen.queryByText("Values withheld")).not.toBeInTheDocument();
    unmount();

    // The key absent, as in an answer from before issue #1904.
    const missing: Reservation = { ...BASE, purpose_suggestion: SUGGESTION };
    expect("purpose_suggestion_withheld" in missing).toBe(false);
    renderModal(missing);
    expect(screen.getByText(/AI suggested: Training 65%/)).toBeInTheDocument();
    expect(screen.queryByText("Values withheld")).not.toBeInTheDocument();
  });

  // The share shown is the top category's own entry, never the first entry's: the
  // first entry need not be the top category, and a withheld answer can hold a
  // distribution with no top category to name (RES-PURPOSE-17).
  it("shows the top category's own share when the first entry is another category", () => {
    renderModal({
      ...BASE,
      purpose_suggestion: {
        ...SUGGESTION,
        distribution: [
          { category: "qa_regression", probability: 0.25 },
          { category: "training", probability: 0.65 },
        ],
      },
    });
    expect(screen.getByText(/AI suggested:/)).toHaveTextContent(/^AI suggested: Training 65%$/);
  });

  it("shows no share when the top category is withheld but the distribution is kept", () => {
    const { top_category: _t, ...rest } = SUGGESTION;
    renderModal({
      ...BASE,
      purpose_suggestion: rest as typeof SUGGESTION,
      purpose_suggestion_withheld: true,
    });
    expect(screen.getByText(/AI suggested:/)).toHaveTextContent(
      /^AI suggested: category not shown$/,
    );
  });

  it("shows no share when the top category is absent from the distribution", () => {
    renderModal({
      ...BASE,
      purpose_suggestion: {
        ...SUGGESTION,
        distribution: [
          { category: "qa_regression", probability: 0.25 },
          { category: "other", probability: 0.1 },
        ],
      },
    });
    expect(screen.getByText(/AI suggested:/)).toHaveTextContent(/^AI suggested: Training$/);
  });

  it("says the category is not shown when the answer's top category is not a string", () => {
    renderModal({
      ...BASE,
      purpose_suggestion: { ...SUGGESTION, top_category: 7 as unknown as string },
    });
    expect(screen.getByText(/AI suggested:/)).toHaveTextContent(
      /^AI suggested: category not shown$/,
    );
  });

  it("shows the suggestion for a third user too (read-only, same as the tag)", () => {
    currentUserId = "someone-else";
    renderModal({ ...BASE, purpose_suggestion: SUGGESTION });
    expect(screen.getByText(/AI suggested: Training 65%/)).toBeInTheDocument();
  });
});
