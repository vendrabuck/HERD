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
  readReservationDeviceIds,
  useReservation,
  useUpdateReservation,
  usePaginatedReservations,
  useCalendarReservations,
  useCreateReservation,
  useCancelReservation,
  useReleaseReservation,
  usePurposeCategories,
  useSetPurposeCategory,
  AVAILABILITY_MAX_DEVICES,
  fetchAvailability,
  isAvailabilityResponse,
  useAvailability,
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

  // Issue #2228: which devices are booked decides what a stored canvas opens with.
  it("readReservationDeviceIds reads again over a fresh cached copy and refreshes it", async () => {
    server.use(http.get("/api/reservations/:id", () => HttpResponse.json(RESV)));
    const client = createQueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
    client.setQueryData(["reservations", RESV.id], { ...RESV, device_ids: [] });
    expect(await readReservationDeviceIds(client, RESV.id)).toEqual(RESV.device_ids);
    expect(client.getQueryData(["reservations", RESV.id])).toEqual(RESV);
  });

  it.each([[{}], [null], [{ ...RESV, device_ids: "none" }]])(
    "readReservationDeviceIds fails on an answer with no list of ids: %j",
    async (answer) => {
      server.use(http.get("/api/reservations/:id", () => HttpResponse.json(answer)));
      const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
      await expect(readReservationDeviceIds(client, RESV.id)).rejects.toThrow("could not be read");
    },
  );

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

// Issue #1939: POST /reservations/availability takes at most 200 ids
// (RES-AVAIL-1), so a larger set is asked in requests of 200 and answered as
// one list in request order; an answer of the wrong shape fails the read.
describe("fetchAvailability and useAvailability (issue #1939)", () => {
  function answerFor(ids: string[], busy: Set<string> = new Set()) {
    return {
      start_time: "2030-01-01T00:00:00Z",
      end_time: "2030-01-02T00:00:00Z",
      devices: ids.map((id) => ({
        device_id: id,
        exclusive: true,
        free: !busy.has(id),
        free_at: busy.has(id) ? "2030-01-03T00:00:00Z" : null,
        free_at_is_lower_bound: false,
        busy: busy.has(id) ? [{ start_time: "2029-12-31T00:00:00Z", end_time: "2030-01-03T00:00:00Z" }] : [],
      })),
    };
  }

  it("asks in requests of at most 200 ids and answers every device in request order", async () => {
    const bodies: { device_ids: string[]; start_time: string; exclude_reservation_id?: string }[] = [];
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as { device_ids: string[]; start_time: string };
        bodies.push(body);
        return HttpResponse.json(answerFor(body.device_ids));
      }),
    );
    const ids = Array.from({ length: 401 }, (_, i) => `dev-${String(i).padStart(3, "0")}`);
    const answer = await fetchAvailability({
      device_ids: ids,
      start_time: "2030-01-01T00:00:00.000Z",
      end_time: "2030-01-02T00:00:00.000Z",
      exclude_reservation_id: "r-1",
    });
    expect(bodies.map((b) => b.device_ids.length).sort()).toEqual([1, 200, 200]);
    for (const b of bodies) {
      expect(b.start_time).toBe("2030-01-01T00:00:00.000Z");
      expect(b.exclude_reservation_id).toBe("r-1");
    }
    expect(answer.map((d) => d.device_id)).toEqual(ids);
    expect(AVAILABILITY_MAX_DEVICES).toBe(200);
  });

  it("asks once for exactly 200 ids", async () => {
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        calls += 1;
        const body = (await request.json()) as { device_ids: string[] };
        return HttpResponse.json(answerFor(body.device_ids));
      }),
    );
    const ids = Array.from({ length: 200 }, (_, i) => `dev-${i}`);
    await fetchAvailability({ device_ids: ids, start_time: "a", end_time: "b" });
    expect(calls).toBe(1);
  });

  // Each starts from a well-formed answer for ["a"] and breaks one field, so
  // the read fails for that field and no other.
  const one = () => answerFor(["a"]);
  const entryA = () => one().devices[0];
  const UNUSABLE: [string, Record<string, unknown>][] = [
    ["no devices list", { ...one(), devices: undefined }],
    ["no start_time", { ...one(), start_time: undefined }],
    ["an end_time that is not a time", { ...one(), end_time: "tomorrow" }],
    ["a device with no id", { ...one(), devices: [{ ...entryA(), device_id: 3 }] }],
    ["free not a boolean", { ...one(), devices: [{ ...entryA(), free: "yes" }] }],
    ["exclusive missing", { ...one(), devices: [{ ...entryA(), exclusive: undefined }] }],
    ["free_at not a time", { ...one(), devices: [{ ...entryA(), free_at: "later" }] }],
    ["the lower-bound flag missing", { ...one(), devices: [{ ...entryA(), free_at_is_lower_bound: undefined }] }],
    ["busy not a list", { ...one(), devices: [{ ...entryA(), busy: null }] }],
    ["a run with a bad time", { ...one(), devices: [{ ...answerFor(["a"], new Set(["a"])).devices[0], busy: [{ start_time: "x", end_time: "y" }] }] }],
  ];

  it("reads a well-formed answer, the base every unusable case breaks one field of", async () => {
    server.use(http.post("/api/reservations/availability", () => HttpResponse.json(one())));
    await expect(
      fetchAvailability({ device_ids: ["a"], start_time: "s", end_time: "e" }),
    ).resolves.toEqual(one().devices);
  });

  it.each(UNUSABLE)("fails the read for an answer with %s", async (_, body) => {
    server.use(http.post("/api/reservations/availability", () => HttpResponse.json(body)));
    await expect(
      fetchAvailability({ device_ids: ["a"], start_time: "s", end_time: "e" }),
    ).rejects.toThrow("Unusable availability answer");
  });

  // RES-AVAIL-2 answers one entry per distinct device asked about: an answer
  // that leaves one out, adds one, or names one twice cannot be read as the
  // answer for the devices asked, so the read fails.
  const WRONG_SET: [string, (asked: string[]) => ReturnType<typeof answerFor>][] = [
    ["leaves a device out", (asked) => answerFor(asked.slice(1))],
    ["adds a device not asked about", (asked) => answerFor([...asked, "zz-extra"])],
    ["answers a device not asked about in place of one asked", (asked) => answerFor([...asked.slice(0, -1), "zz-extra"])],
    ["names a device twice in place of another", (asked) => answerFor([asked[0], asked[0], ...asked.slice(2)])],
    ["names a device twice beside the rest", (asked) => answerFor([...asked, asked[0]])],
  ];

  it.each(WRONG_SET)("fails the read for an answer that %s", async (_, reply) => {
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as { device_ids: string[] };
        return HttpResponse.json(reply(body.device_ids));
      }),
    );
    await expect(
      fetchAvailability({ device_ids: ["a", "b", "c"], start_time: "s", end_time: "e" }),
    ).rejects.toThrow("Unusable availability answer");
  });

  it("asks about each device once when the question names one twice", async () => {
    const bodies: string[][] = [];
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as { device_ids: string[] };
        bodies.push(body.device_ids);
        return HttpResponse.json(answerFor(body.device_ids));
      }),
    );
    const answer = await fetchAvailability({ device_ids: ["a", "b", "a"], start_time: "s", end_time: "e" });
    expect(bodies).toEqual([["a", "b"]]);
    expect(answer.map((d) => d.device_id)).toEqual(["a", "b"]);
  });

  it("fails the whole read when one of its requests fails, never showing part of the answer as the whole", async () => {
    // 201 ids: the first request (200 ids) answers, the second (1 id) is a 503.
    const asked: number[] = [];
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as { device_ids: string[] };
        asked.push(body.device_ids.length);
        if (body.device_ids.length === 1) {
          return HttpResponse.json(
            { detail: "Could not verify device visibility; availability was not checked. Retry the request." },
            { status: 503 },
          );
        }
        return HttpResponse.json(answerFor(body.device_ids));
      }),
    );
    const ids = Array.from({ length: 201 }, (_, i) => `dev-${String(i).padStart(3, "0")}`);
    await expect(
      fetchAvailability({ device_ids: ids, start_time: "s", end_time: "e" }),
    ).rejects.toMatchObject({ response: { status: 503 } });
    expect(asked.sort((a, b) => a - b)).toEqual([1, 200]);
  });

  it("isAvailabilityResponse accepts an admin's answer without reading its holder ids", () => {
    const admin = answerFor(["a"], new Set(["a"]));
    (admin.devices[0].busy[0] as Record<string, unknown>).reservation_ids = ["r-9"];
    expect(isAvailabilityResponse(admin)).toBe(true);
  });

  it("useAvailability sends nothing while the question is null or names no device", async () => {
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", () => {
        calls += 1;
        return HttpResponse.json(answerFor([]));
      }),
    );
    const { result: none } = renderHook(() => useAvailability(null), { wrapper });
    const { result: empty } = renderHook(
      () => useAvailability({ device_ids: [], start_time: "s", end_time: "e" }),
      { wrapper },
    );
    await new Promise((resolve) => setTimeout(resolve, 20));
    expect(calls).toBe(0);
    expect(none.current.fetchStatus).toBe("idle");
    expect(empty.current.fetchStatus).toBe("idle");
  });

  it("useAvailability does not retry a refusal", async () => {
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", () => {
        calls += 1;
        return HttpResponse.json({ detail: "Reservation not found" }, { status: 404 });
      }),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: 3, retryDelay: 0 } } });
    const { result } = renderHook(
      () => useAvailability({ device_ids: ["a"], start_time: "s", end_time: "e" }),
      { wrapper: ({ children }) => <QueryClientProvider client={client}>{children}</QueryClientProvider> },
    );
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(calls).toBe(1);
  });
});
