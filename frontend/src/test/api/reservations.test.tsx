import { http, HttpResponse } from "msw";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: { success: toastSuccess, error: toastError },
}));

import { server } from "../mocks/server";
import {
  useReservation,
  useUpdateReservation,
  usePaginatedReservations,
  useCalendarReservations,
  useCreateReservation,
  useCancelReservation,
  useReleaseReservation,
  usePurposeCategories,
  useSetPurposeCategory,
} from "@/api/reservations";
import { purposeCategoryLabel } from "@/lib/purposeCategories";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const RESV = {
  id: "11111111-1111-1111-1111-111111111111",
  user_id: "22222222-2222-2222-2222-222222222222",
  start_time: "2026-05-01T00:00:00+00:00",
  end_time: "2026-05-02T00:00:00+00:00",
  status: "CONFIRMED",
  device_ids: ["33333333-3333-3333-3333-333333333333"],
};

describe("reservations api hooks", () => {
  // Issue #1319: the one reservation is read by id, never found by scanning a
  // page of the caller's list.
  it("useReservation reads exactly the reservation named and never the list", async () => {
    let listHit = false;
    const requested: string[] = [];
    server.use(
      http.get("/api/reservations/", () => {
        listHit = true;
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 });
      }),
      http.get("/api/reservations/:id", ({ params }) => {
        requested.push(String(params.id));
        return HttpResponse.json(RESV);
      }),
    );
    const { result } = renderHook(() => useReservation(RESV.id), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(RESV);
    expect(requested).toEqual([RESV.id]);
    expect(listHit).toBe(false);
  });

  it("useReservation is disabled without an id and sends nothing", () => {
    for (const id of [null, undefined, ""]) {
      const { result } = renderHook(() => useReservation(id), { wrapper });
      expect(result.current.fetchStatus).toBe("idle");
      expect(result.current.data).toBeUndefined();
    }
  });

  it("useReservation is an error, not empty data, when the read is refused", async () => {
    // RES-VIEW-1 and RES-VIEW-2: anyone but the owner, an admin included, gets 404.
    server.use(
      http.get("/api/reservations/:id", () =>
        HttpResponse.json({ detail: "Reservation not found" }, { status: 404 }),
      ),
    );
    const { result } = renderHook(() => useReservation(RESV.id), { wrapper });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(result.current.data).toBeUndefined();
  });

  it("a mutation that invalidates ['reservations'] refetches useReservation", async () => {
    let reads = 0;
    server.use(
      http.get("/api/reservations/:id", () => {
        reads += 1;
        return HttpResponse.json({ ...RESV, device_ids: reads === 1 ? ["a"] : ["a", "b"] });
      }),
      http.patch("/api/reservations/:id", () => HttpResponse.json(RESV)),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const shared = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => ({ one: useReservation(RESV.id), update: useUpdateReservation() }),
      { wrapper: shared },
    );
    await waitFor(() => expect(result.current.one.data?.device_ids).toEqual(["a"]));
    await result.current.update.mutateAsync({ id: RESV.id, data: { device_ids: ["a", "b"] } });
    await waitFor(() => expect(result.current.one.data?.device_ids).toEqual(["a", "b"]));
    expect(reads).toBe(2);
  });

  // Issue #1799: the update settles without waiting for the read it starts,
  // so its answer (the stored reservation) is in the reservation's own entry
  // when it settles: the editor's next commit and the detail modal read that
  // entry, never the reservation as it was before the update.
  it("useUpdateReservation puts its answer in the reservation's entry before it settles", async () => {
    let reads = 0;
    let releaseRead: () => void = () => {};
    server.use(
      http.get("/api/reservations/:id", async () => {
        reads += 1;
        if (reads > 1) await new Promise<void>((resolve) => (releaseRead = resolve));
        return HttpResponse.json({ ...RESV, device_ids: reads === 1 ? ["a"] : ["a", "b"] });
      }),
      http.patch("/api/reservations/:id", () => HttpResponse.json({ ...RESV, device_ids: ["a", "b"] })),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const shared = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () => ({ one: useReservation(RESV.id), update: useUpdateReservation() }),
      { wrapper: shared },
    );
    await waitFor(() => expect(result.current.one.data?.device_ids).toEqual(["a"]));
    await result.current.update.mutateAsync({ id: RESV.id, data: { device_ids: ["a", "b"] } });
    // Settled; the read it started arrives and is held.
    await waitFor(() => expect(reads).toBe(2));
    expect(client.getQueryData<{ device_ids: string[] }>(["reservations", RESV.id])?.device_ids).toEqual(["a", "b"]);
    releaseRead();
    await waitFor(() => expect(result.current.one.isFetching).toBe(false));
  });

  it("usePaginatedReservations forwards skip/limit", async () => {
    let capturedUrl = "";
    server.use(
      http.get("/api/reservations/", ({ request }) => {
        capturedUrl = request.url;
        return HttpResponse.json({ items: [], total: 0, skip: 40, limit: 20 });
      }),
    );
    const { result } = renderHook(() => usePaginatedReservations(40, 20), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(capturedUrl).toMatch(/skip=40/);
    expect(capturedUrl).toMatch(/limit=20/);
  });

  it("useCalendarReservations serializes multi-status params", async () => {
    let capturedUrl = "";
    server.use(
      http.get("/api/reservations/calendar", ({ request }) => {
        capturedUrl = request.url;
        return HttpResponse.json([]);
      }),
    );
    const { result } = renderHook(
      () =>
        useCalendarReservations({
          range_start: "2026-05-01T00:00:00Z",
          range_end: "2026-05-08T00:00:00Z",
          status: ["PENDING", "ACTIVE"],
          device_id: "33333333-3333-3333-3333-333333333333",
        }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(capturedUrl).toMatch(/status=PENDING/);
    expect(capturedUrl).toMatch(/status=ACTIVE/);
    expect(capturedUrl).toMatch(/device_id=33333333-3333-3333-3333-333333333333/);
  });

  it("useCreateReservation POSTs to /reservations/", async () => {
    let captured: unknown;
    server.use(
      http.post("/api/reservations/", async ({ request }) => {
        captured = await request.json();
        return HttpResponse.json(RESV, { status: 201 });
      }),
    );
    const { result } = renderHook(() => useCreateReservation(), { wrapper });
    result.current.mutate({
      start_time: RESV.start_time,
      end_time: RESV.end_time,
      device_ids: RESV.device_ids,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(captured).toMatchObject({ device_ids: RESV.device_ids });
  });

  it("useCreateReservation surfaces 409 conflict errors", async () => {
    server.use(
      http.post("/api/reservations/", () =>
        HttpResponse.json({ detail: "conflicts with reservation X" }, { status: 409 }),
      ),
    );
    const { result } = renderHook(() => useCreateReservation(), { wrapper });
    result.current.mutate({
      start_time: RESV.start_time,
      end_time: RESV.end_time,
      device_ids: RESV.device_ids,
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
  });
});

describe("cancel / release reservation hooks", () => {
  beforeEach(() => {
    toastSuccess.mockClear();
    toastError.mockClear();
  });

  it("useCancelReservation DELETEs and toasts success", async () => {
    let method = "";
    server.use(
      http.delete("/api/reservations/:id", ({ request }) => {
        method = request.method;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const { result } = renderHook(() => useCancelReservation(), { wrapper });
    result.current.mutate(RESV.id);
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(method).toBe("DELETE");
    expect(toastSuccess).toHaveBeenCalledWith("Reservation cancelled");
    expect(toastError).not.toHaveBeenCalled();
  });

  it("useCancelReservation toasts the server detail on error", async () => {
    server.use(
      http.delete("/api/reservations/:id", () =>
        HttpResponse.json({ detail: "not your reservation" }, { status: 403 }),
      ),
    );
    const { result } = renderHook(() => useCancelReservation(), { wrapper });
    result.current.mutate(RESV.id);
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith("not your reservation");
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("useReleaseReservation PUTs and toasts success", async () => {
    server.use(
      http.put("/api/reservations/:id/release", () => HttpResponse.json(RESV)),
    );
    const { result } = renderHook(() => useReleaseReservation(), { wrapper });
    result.current.mutate(RESV.id);
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(toastSuccess).toHaveBeenCalledWith("Reservation released");
  });

  it("useReleaseReservation falls back to a generic error message", async () => {
    server.use(
      http.put("/api/reservations/:id/release", () =>
        HttpResponse.json({}, { status: 403 }),
      ),
    );
    const { result } = renderHook(() => useReleaseReservation(), { wrapper });
    result.current.mutate(RESV.id);
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith("Failed to release reservation");
  });
});

// --- Lab purpose classification (issue #646 phase 1) ------------------------

describe("purpose category hooks", () => {
  it("usePurposeCategories fetches the server-configured category list", async () => {
    const categories = ["qa_regression", "other"];
    server.use(
      http.get("/api/reservations/purpose-categories", () =>
        HttpResponse.json({ categories }),
      ),
    );
    const { result } = renderHook(() => usePurposeCategories(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ categories });
  });

  it("useSetPurposeCategory PATCHes the reservation with the chosen category", async () => {
    let captured: unknown;
    let method = "";
    server.use(
      http.patch("/api/reservations/:id/purpose-category", async ({ request }) => {
        method = request.method;
        captured = await request.json();
        return HttpResponse.json({ ...RESV, purpose_category: "training" });
      }),
    );
    const { result } = renderHook(() => useSetPurposeCategory(), { wrapper });
    result.current.mutate({ id: RESV.id, purposeCategory: "training" });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(method).toBe("PATCH");
    expect(captured).toEqual({ purpose_category: "training" });
  });

  it("useSetPurposeCategory sends null to clear the category", async () => {
    let captured: unknown;
    server.use(
      http.patch("/api/reservations/:id/purpose-category", async ({ request }) => {
        captured = await request.json();
        return HttpResponse.json({ ...RESV, purpose_category: null });
      }),
    );
    const { result } = renderHook(() => useSetPurposeCategory(), { wrapper });
    result.current.mutate({ id: RESV.id, purposeCategory: null });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(captured).toEqual({ purpose_category: null });
  });
});

describe("purposeCategoryLabel", () => {
  it("maps each of the seven shipped defaults to its human label", () => {
    expect(purposeCategoryLabel("qa_regression")).toBe("QA and regression");
    expect(purposeCategoryLabel("support_case_replication")).toBe(
      "Support case replication",
    );
    expect(purposeCategoryLabel("feature_development")).toBe("Feature development");
    expect(purposeCategoryLabel("customer_demo_poc")).toBe("Customer demo or POC");
    expect(purposeCategoryLabel("training")).toBe("Training");
    expect(purposeCategoryLabel("performance_benchmark")).toBe("Performance benchmark");
    expect(purposeCategoryLabel("other")).toBe("Other");
  });

  it("renders null and the literal 'unclassified' bucket key the same way", () => {
    expect(purposeCategoryLabel(null)).toBe("Unclassified");
    expect(purposeCategoryLabel(undefined)).toBe("Unclassified");
    expect(purposeCategoryLabel("unclassified")).toBe("Unclassified");
  });

  it("humanizes a category outside the shipped defaults from its snake_case value", () => {
    // Configurable via the backend's PURPOSE_CATEGORIES override; never hardcoded
    // here, so an admin-added category still renders as a readable label.
    expect(purposeCategoryLabel("network_debug")).toBe("Network Debug");
    expect(purposeCategoryLabel("chaos_testing")).toBe("Chaos Testing");
  });
});
