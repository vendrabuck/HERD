import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

// Admin purpose-review page (issue #646 phase 2, ADR 0013 point 10).

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: { success: (m: string) => toastSuccess(m), error: (m: string) => toastError(m) },
}));

const AUTH_STATE = {
  user: { id: "admin-1", role: "admin", username: "admin", email: "a@b.c" },
  accessToken: "t",
  refreshToken: null,
  clearAuth: () => {},
  setTokens: () => {},
};
vi.mock("@/stores/authStore", () => {
  const useAuthStore = (sel: (s: unknown) => unknown) => sel(AUTH_STATE);
  useAuthStore.getState = () => AUTH_STATE;
  useAuthStore.setState = () => {};
  return { useAuthStore };
});

import { server } from "../mocks/server";
import { PurposeReviewPage } from "@/pages/admin/PurposeReviewPage";
import { toastText } from "../toastText";

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>);
}

const SUGGESTION_QA = {
  distribution: [
    { category: "qa_regression", probability: 0.8 },
    { category: "training", probability: 0.15 },
    { category: "other", probability: 0.05 },
  ],
  top_category: "qa_regression",
  pass: "end",
  model: "test-model",
  rationale: "matches regression keywords",
  generated_at: "2026-06-02T01:00:00Z",
  signals_used: ["purpose_text"],
};

const SUGGESTION_DEMO = {
  distribution: [{ category: "customer_demo_poc", probability: 0.9 }],
  top_category: "customer_demo_poc",
  pass: "end",
  model: "test-model",
  rationale: "mentions a customer demo",
  generated_at: "2026-06-04T01:00:00Z",
  signals_used: ["purpose_text"],
};

const ITEM_1 = {
  reservation_id: "r-1",
  user_id: "u-1",
  purpose: "regression suite",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "COMPLETED",
  purpose_category: null,
  purpose_suggestion: SUGGESTION_QA,
  purpose_suggested_at: "2026-06-02T01:00:00Z",
  device_count: 3,
};

const ITEM_2 = {
  reservation_id: "r-2",
  user_id: "u-2",
  purpose: "demo for customer",
  start_time: "2026-06-03T00:00:00Z",
  end_time: "2026-06-04T00:00:00Z",
  status: "COMPLETED",
  purpose_category: "training",
  purpose_suggestion: SUGGESTION_DEMO,
  purpose_suggested_at: "2026-06-04T01:00:00Z",
  device_count: 1,
};

function mockUsers() {
  server.use(
    http.get("/api/auth/users", () =>
      HttpResponse.json({
        items: [
          {
            id: "u-1",
            username: "alice",
            email: "a@b.c",
            is_active: true,
            role: "user",
            created_at: "2026-01-01T00:00:00Z",
          },
          {
            id: "u-2",
            username: "bob",
            email: "b@b.c",
            is_active: true,
            role: "user",
            created_at: "2026-01-01T00:00:00Z",
          },
        ],
        total: 2,
        skip: 0,
        limit: 500,
      }),
    ),
  );
}

function mockCategories() {
  server.use(
    http.get("/api/reservations/purpose-categories", () =>
      HttpResponse.json({
        categories: ["qa_regression", "training", "other", "customer_demo_poc"],
      }),
    ),
  );
}

function mockReview(
  items: Array<Record<string, unknown>> = [ITEM_1, ITEM_2],
  totalOverride?: number,
) {
  server.use(
    http.get("/api/reservations/admin/purpose-review", ({ request }) => {
      const url = new URL(request.url);
      const category = url.searchParams.get("category");
      const filtered = category
        ? items.filter(
            (i) =>
              (i.purpose_suggestion as { top_category?: string } | null)?.top_category ===
              category,
          )
        : items;
      return HttpResponse.json({
        items: filtered,
        total: totalOverride ?? filtered.length,
        skip: 0,
        limit: 20,
      });
    }),
  );
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  mockUsers();
  mockCategories();
});

describe("PurposeReviewPage", () => {
  it("a failed queue load is an error with Retry, never 'Nothing to review' (#1320)", async () => {
    server.use(
      http.get("/api/reservations/admin/purpose-review", () =>
        HttpResponse.json({ detail: "queue unavailable" }, { status: 500 }),
      ),
    );
    renderWithProviders(<PurposeReviewPage />);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load the review queue. queue unavailable",
    );
    expect(screen.queryByText("Nothing to review")).not.toBeInTheDocument();

    mockReview();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading the review queue" }));
    expect(await screen.findByText("regression suite")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("groups items by top suggested category, shows owner names and counts", async () => {
    mockReview();
    renderWithProviders(<PurposeReviewPage />);

    await screen.findByText("regression suite");
    // "QA and regression" also appears as an <option> in every category
    // select (the top filter and each row's "Accept as..." picker), so
    // narrow to the one live inside a group's <summary>.
    const qaHeading = screen
      .getAllByText("QA and regression")
      .find((el) => el.closest("summary")) as HTMLElement;
    const qaGroup = qaHeading.closest("summary") as HTMLElement;
    expect(within(qaGroup).getByText("1")).toBeInTheDocument();

    expect(
      screen.getAllByText("Customer demo or POC").some((el) => el.closest("summary")),
    ).toBe(true);
    // The owner-name lookup is a second, independent query (useAllUsers); it
    // can resolve after the review list itself. Regex matchers since the
    // name is only part of a row's combined "owner - dates - devices" text.
    expect(await screen.findByText(/alice/)).toBeInTheDocument();
    expect(await screen.findByText(/bob/)).toBeInTheDocument();
    expect(screen.getByText("regression suite")).toBeInTheDocument();
    expect(screen.getByText("demo for customer")).toBeInTheDocument();
  });

  it("shows the confirmed category tag on a row that already has one", async () => {
    mockReview();
    renderWithProviders(<PurposeReviewPage />);
    const row = (await screen.findByText("demo for customer")).closest("li") as HTMLElement;
    // ITEM_2 carries purpose_category: "training" alongside its suggestion;
    // scope to the tag <span> since the row's own "Accept a different
    // category" select also lists "Training" as an option.
    const tag = within(row)
      .getAllByText("Training")
      .find((el) => el.tagName === "SPAN") as HTMLElement;
    expect(tag).toBeInTheDocument();
  });

  it("shows the distribution as percentage chips with the rationale as a title tooltip", async () => {
    mockReview();
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");
    const chip = screen.getByText("QA and regression 80%");
    expect(chip).toBeInTheDocument();
    expect(screen.getByText("Training 15%")).toBeInTheDocument();
    expect(chip.parentElement).toHaveAttribute("title", SUGGESTION_QA.rationale);
  });

  it("filters the list by category, re-querying the server", async () => {
    mockReview();
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    fireEvent.change(screen.getByLabelText("Category"), {
      target: { value: "customer_demo_poc" },
    });

    await waitFor(() => expect(screen.queryByText("regression suite")).not.toBeInTheDocument());
    expect(screen.getByText("demo for customer")).toBeInTheDocument();
  });

  it("shows the empty state when there is nothing to review", async () => {
    mockReview([]);
    renderWithProviders(<PurposeReviewPage />);
    expect(await screen.findByText("Nothing to review")).toBeInTheDocument();
  });

  it("tells the admin where to classify a reservation that has no suggestion (issue #822)", async () => {
    mockReview([]);
    renderWithProviders(<PurposeReviewPage />);
    expect(
      await screen.findByText(
        "A finished reservation with no suggestion can be classified from its detail view on the Reservations page.",
      ),
    ).toBeInTheDocument();
  });

  it("accepts the top category: removes the row optimistically and posts purpose_category null", async () => {
    mockReview();
    let acceptedBody: unknown = null;
    server.use(
      http.post("/api/reservations/admin/purpose-review/:id/accept", async ({ request }) => {
        acceptedBody = await request.json();
        return HttpResponse.json({ ...ITEM_1, purpose_category: "qa_regression" });
      }),
    );
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    const row = screen.getByText("regression suite").closest("li") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Accept" }));

    // Optimistic: gone immediately, before the server has responded.
    expect(screen.queryByText("regression suite")).not.toBeInTheDocument();

    await waitFor(() => expect(acceptedBody).toEqual({ purpose_category: null }));
    expect(toastSuccess).toHaveBeenCalledWith("Accepted");
  });

  it("accepts a different category from the row's select", async () => {
    mockReview();
    let acceptedBody: unknown = null;
    server.use(
      http.post("/api/reservations/admin/purpose-review/:id/accept", async ({ request }) => {
        acceptedBody = await request.json();
        return HttpResponse.json({ ...ITEM_1, purpose_category: "other" });
      }),
    );
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    const row = screen.getByText("regression suite").closest("li") as HTMLElement;
    fireEvent.change(within(row).getByLabelText("Accept a different category"), {
      target: { value: "other" },
    });

    expect(screen.queryByText("regression suite")).not.toBeInTheDocument();
    await waitFor(() => expect(acceptedBody).toEqual({ purpose_category: "other" }));
  });

  it("dismisses a row: removes it optimistically and calls the dismiss endpoint", async () => {
    mockReview();
    let dismissCalled = false;
    server.use(
      http.post("/api/reservations/admin/purpose-review/:id/dismiss", () => {
        dismissCalled = true;
        return HttpResponse.json({ ...ITEM_1 });
      }),
    );
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    const row = screen.getByText("regression suite").closest("li") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Dismiss" }));

    expect(screen.queryByText("regression suite")).not.toBeInTheDocument();
    await waitFor(() => expect(dismissCalled).toBe(true));
    expect(toastSuccess).toHaveBeenCalledWith("Dismissed");
  });

  it("reverts an optimistic accept and toasts the server error on failure", async () => {
    mockReview();
    server.use(
      http.post("/api/reservations/admin/purpose-review/:id/accept", () =>
        HttpResponse.json({ detail: "reservation already confirmed" }, { status: 409 }),
      ),
    );
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    const row = screen.getByText("regression suite").closest("li") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Accept" }));
    expect(screen.queryByText("regression suite")).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByText("regression suite")).toBeInTheDocument());
    expect(toastError).toHaveBeenCalledWith("reservation already confirmed");
  });

  it("reverts an optimistic dismiss and toasts a fallback error on an unshaped failure", async () => {
    mockReview();
    server.use(
      http.post("/api/reservations/admin/purpose-review/:id/dismiss", () =>
        HttpResponse.error(),
      ),
    );
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    const row = screen.getByText("regression suite").closest("li") as HTMLElement;
    fireEvent.click(within(row).getByRole("button", { name: "Dismiss" }));
    expect(screen.queryByText("regression suite")).not.toBeInTheDocument();

    await waitFor(() => expect(screen.getByText("regression suite")).toBeInTheDocument());
    expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the suggestion may have been dismissed. Check the list before trying again.",
      );
  });

  it("classifies history and toasts the marked count", async () => {
    mockReview();
    server.use(
      http.post("/api/reservations/admin/purpose/backfill", () =>
        HttpResponse.json({ marked: 7 }),
      ),
    );
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");

    fireEvent.click(screen.getByRole("button", { name: "Classify history" }));

    await waitFor(() =>
      expect(toastSuccess).toHaveBeenCalledWith("Marked 7 reservations for classification"),
    );
  });

  describe("an item answered with purpose_suggestion_withheld (RES-PURPOSE-17, #1904)", () => {
    // The server left out the suggestion's keys stored too deeply to answer: here its
    // distribution, and in the second case its top category too.
    const { distribution: _dropped, ...withoutDistribution } = SUGGESTION_QA;
    const WITHHELD = {
      ...ITEM_1,
      reservation_id: "r-3",
      purpose: "withheld suite",
      purpose_suggestion: withoutDistribution,
      purpose_suggestion_withheld: true,
    };
    const { top_category: _top, ...withoutTop } = withoutDistribution;
    const WITHHELD_NO_TOP = {
      ...WITHHELD,
      reservation_id: "r-4",
      purpose: "withheld top",
      purpose_suggestion: withoutTop,
    };

    it("marks only the withheld row Values withheld, and renders it without its distribution", async () => {
      mockReview([ITEM_1, WITHHELD]);
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("withheld suite")).closest("li") as HTMLElement;
      expect(within(row).getByText("Values withheld")).toBeInTheDocument();
      expect(within(row).queryByText(/%$/)).not.toBeInTheDocument();
      const other = screen.getByText("regression suite").closest("li") as HTMLElement;
      expect(within(other).queryByText("Values withheld")).not.toBeInTheDocument();
      expect(screen.getAllByText("Values withheld")).toHaveLength(1);
    });

    it("a flag that is false or missing shows no marker", async () => {
      mockReview([{ ...ITEM_1, purpose_suggestion_withheld: false }, ITEM_2]);
      renderWithProviders(<PurposeReviewPage />);
      await screen.findByText("regression suite");
      expect(screen.queryByText("Values withheld")).not.toBeInTheDocument();
    });

    it("still accepts the top category it shows, posting purpose_category null", async () => {
      mockReview([WITHHELD]);
      let acceptedBody: unknown = null;
      server.use(
        http.post("/api/reservations/admin/purpose-review/:id/accept", async ({ request }) => {
          acceptedBody = await request.json();
          return HttpResponse.json({ ...WITHHELD, purpose_category: "qa_regression" });
        }),
      );
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("withheld suite")).closest("li") as HTMLElement;
      fireEvent.click(within(row).getByRole("button", { name: "Accept" }));
      await waitFor(() => expect(acceptedBody).toEqual({ purpose_category: null }));
    });

    it("with no top category to show, disables Accept and still offers Accept as and Dismiss", async () => {
      mockReview([WITHHELD_NO_TOP]);
      let accepted = false;
      let acceptedBody: unknown = null;
      server.use(
        http.post("/api/reservations/admin/purpose-review/:id/accept", async ({ request }) => {
          accepted = true;
          acceptedBody = await request.json();
          return HttpResponse.json({ ...WITHHELD_NO_TOP, purpose_category: "training" });
        }),
      );
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("withheld top")).closest("li") as HTMLElement;
      expect(within(row).getByText("Values withheld")).toBeInTheDocument();
      const accept = within(row).getByRole("button", { name: "Accept" });
      expect(accept).toBeDisabled();
      expect(accept).toHaveAttribute("title", "The suggested category is not shown");
      fireEvent.click(accept);
      expect(screen.getByText("withheld top")).toBeInTheDocument();
      expect(accepted).toBe(false);
      expect(within(row).getByRole("button", { name: "Dismiss" })).toBeEnabled();

      fireEvent.change(within(row).getByLabelText("Accept a different category"), {
        target: { value: "training" },
      });
      await waitFor(() => expect(acceptedBody).toEqual({ purpose_category: "training" }));
    });

    // The group headings, read from each <details>'s <summary> in page order.
    function groupHeadings(): string[] {
      return Array.from(document.querySelectorAll("summary")).map(
        (el) => (el.querySelector("span") as HTMLElement).textContent ?? "",
      );
    }

    it("groups a withheld row with no top category under Suggestion not shown, never No suggestion", async () => {
      mockReview([ITEM_1, WITHHELD_NO_TOP]);
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("withheld top")).closest("li") as HTMLElement;
      const group = row.closest("details") as HTMLElement;
      expect(within(group).getByText("Suggestion not shown").closest("summary")).not.toBeNull();
      expect(groupHeadings()).toEqual(["QA and regression", "Suggestion not shown"]);
      expect(screen.queryByText("No suggestion")).not.toBeInTheDocument();
    });

    it("keeps a category named like a fixed heading's key in its own group", async () => {
      const namedWithheld = {
        ...ITEM_1,
        reservation_id: "r-5",
        purpose: "named withheld",
        purpose_suggestion: { ...SUGGESTION_QA, top_category: "withheld" },
      };
      const namedNone = {
        ...ITEM_1,
        reservation_id: "r-6",
        purpose: "named none",
        purpose_suggestion: { ...SUGGESTION_QA, top_category: "none" },
      };
      mockReview([namedWithheld, WITHHELD_NO_TOP, namedNone]);
      renderWithProviders(<PurposeReviewPage />);
      await screen.findByText("withheld top");
      expect(groupHeadings().sort()).toEqual(["None", "Suggestion not shown", "Withheld"]);
    });

    it("shows why Accept is disabled as text in the row, named by its aria-describedby", async () => {
      mockReview([ITEM_1, WITHHELD_NO_TOP]);
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("withheld top")).closest("li") as HTMLElement;
      const accept = within(row).getByRole("button", { name: "Accept" });
      const reason = within(row).getByText("The suggested category is not shown");
      expect(reason.id).not.toBe("");
      expect(accept).toHaveAttribute("aria-describedby", reason.id);
      expect(accept).toHaveAccessibleDescription("The suggested category is not shown");
      expect(accept).toHaveAttribute("title", "The suggested category is not shown");
      expect(accept).toHaveClass("disabled:cursor-not-allowed");

      // A row whose Accept is enabled gives no reason and describes nothing.
      const other = screen.getByText("regression suite").closest("li") as HTMLElement;
      const otherAccept = within(other).getByRole("button", { name: "Accept" });
      expect(otherAccept).toBeEnabled();
      expect(otherAccept).not.toHaveAttribute("aria-describedby");
      expect(otherAccept).not.toHaveAttribute("title");
      expect(within(other).queryByText("The suggested category is not shown")).toBeNull();
      expect(screen.getAllByText("The suggested category is not shown")).toHaveLength(1);
    });

    it("treats a top category that is not a string as not shown", async () => {
      const nonString = {
        ...ITEM_1,
        reservation_id: "r-7",
        purpose: "number top",
        purpose_suggestion: { ...SUGGESTION_QA, top_category: 7 },
      };
      mockReview([nonString]);
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("number top")).closest("li") as HTMLElement;
      expect(groupHeadings()).toEqual(["No suggestion"]);
      expect(within(row).getByRole("button", { name: "Accept" })).toBeDisabled();
      expect(within(row).getByText("The suggested category is not shown")).toBeInTheDocument();
    });

    it("renders a distribution that is not a list as no distribution", async () => {
      const objectDistribution = {
        ...ITEM_1,
        reservation_id: "r-8",
        purpose: "object distribution",
        purpose_suggestion: { ...SUGGESTION_QA, distribution: { qa_regression: 0.8 } },
      };
      mockReview([objectDistribution]);
      renderWithProviders(<PurposeReviewPage />);
      const row = (await screen.findByText("object distribution")).closest("li") as HTMLElement;
      expect(within(row).queryByText(/%$/)).not.toBeInTheDocument();
      expect(within(row).getByRole("button", { name: "Accept" })).toBeEnabled();
    });
  });

  it("renders pagination controls once total exceeds the page size", async () => {
    mockReview([ITEM_1, ITEM_2], 45);
    renderWithProviders(<PurposeReviewPage />);
    await screen.findByText("regression suite");
    expect(screen.getByText(/Showing 1-20 of 45/)).toBeInTheDocument();
  });
});
