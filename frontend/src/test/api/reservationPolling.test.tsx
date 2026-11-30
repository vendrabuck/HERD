import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { server } from "../mocks/server";
import {
  usePaginatedReservations,
  useReservation,
  useReservationWiringStatus,
} from "@/api/reservations";
import { STATUS_POLL_INTERVAL_MS } from "@/lib/statusPolling";

// Issue #1331: the reservation detail, the reservations list, and the Wiring
// tab's rows refresh on their own while work is in flight and stop once
// nothing is. These drive the real hooks through MSW under fake timers and
// count requests, so they pin the wiring of each refetchInterval, not only the
// predicates (those are in src/test/lib/statusPolling.test.ts).

const RES_ID = "11111111-1111-1111-1111-111111111111";
// Inside the window, so only the status decides.
const START = "2000-01-01T00:00:00Z";
const END = "2999-01-01T00:00:00Z";

function reservation(status: string, id = RES_ID) {
  return {
    id,
    user_id: "u-1",
    owner_name: "owner",
    device_ids: [],
    topology_id: null,
    topology_type: "PHYSICAL",
    purpose: null,
    start_time: START,
    end_time: END,
    status,
    created_at: START,
  };
}

function wiringAnswer(statuses: string[], lastApplied: number | null = 1) {
  return {
    reservation_id: RES_ID,
    last_applied_fork_version: lastApplied,
    frozen: false,
    connections: statuses.map((status, i) => ({
      id: `c-${i}`,
      switch_device_id: "sw-1",
      layer: "l1",
      port_a: "et1",
      port_b: "et2",
      physical_connection_id: null,
      status,
      attempts: 1,
      last_error: null,
      retryable: false,
      created_at: null,
      released_at: null,
    })),
  };
}

function makeWrapper() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
}

/**
 * Wait for the first answer. It reads `data` as well as `isSuccess`: TanStack
 * Query re-renders a hook only for the result fields read so far, so a test
 * that reads `data` only after a refetch would see the stale render.
 */
async function firstAnswer(result: { current: { isSuccess: boolean; data: unknown } }) {
  await waitFor(() => {
    expect(result.current.isSuccess).toBe(true);
    expect(result.current.data).toBeDefined();
  });
}

/** Advance one poll interval (and a little) and let the answer land. */
async function onePoll() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(STATUS_POLL_INTERVAL_MS + 100);
  });
}

/** Advance well past several intervals. */
async function manyPolls() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(STATUS_POLL_INTERVAL_MS * 5);
  });
}

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
});
afterEach(() => {
  vi.useRealTimers();
});

const NOT_IN_FLIGHT = { reservationInFlight: false, latestForkVersion: null };

describe("useReservationWiringStatus polling (issue #1331)", () => {
  it("refetches while a row has a status it does not know, and stops once every row is at rest", async () => {
    let calls = 0;
    let statuses = ["ACTIVE", "PENDING"];
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        return HttpResponse.json(wiringAnswer(statuses));
      }),
    );
    const { result } = renderHook(() => useReservationWiringStatus(RES_ID, NOT_IN_FLIGHT), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    expect(calls).toBe(1);

    await onePoll();
    await waitFor(() => expect(calls).toBe(2));

    statuses = ["ACTIVE", "RELEASED", "FAILED"];
    await onePoll();
    await waitFor(() => expect(calls).toBe(3));
    await waitFor(() => expect(result.current.data?.connections).toHaveLength(3));

    await manyPolls();
    expect(calls).toBe(3);
  });

  it("does not poll when every row is ACTIVE, RELEASED, or FAILED and nothing else is in flight", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        return HttpResponse.json(wiringAnswer(["ACTIVE", "RELEASED", "FAILED"]));
      }),
    );
    const { result } = renderHook(() => useReservationWiringStatus(RES_ID, NOT_IN_FLIGHT), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await manyPolls();
    expect(calls).toBe(1);
  });

  it("polls while the reservation is in flight even with every row at rest", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        return HttpResponse.json(wiringAnswer([]));
      }),
    );
    const { result } = renderHook(
      () => useReservationWiringStatus(RES_ID, { reservationInFlight: true, latestForkVersion: null }),
      { wrapper: makeWrapper() },
    );
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));
  });

  it("polls until execution has applied the newest saved fork version", async () => {
    let calls = 0;
    let lastApplied = 2;
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        return HttpResponse.json(wiringAnswer(["ACTIVE"], lastApplied));
      }),
    );
    const { result } = renderHook(
      () => useReservationWiringStatus(RES_ID, { reservationInFlight: false, latestForkVersion: 3 }),
      { wrapper: makeWrapper() },
    );
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));

    lastApplied = 3;
    await onePoll();
    await waitFor(() => expect(result.current.data?.last_applied_fork_version).toBe(3));
    const settled = calls;
    await manyPolls();
    expect(calls).toBe(settled);
  });

  it("stops polling when a fetch fails, instead of looping on the error", async () => {
    let calls = 0;
    let fail = false;
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        if (fail) return HttpResponse.json({ detail: "boom" }, { status: 503 });
        return HttpResponse.json(wiringAnswer(["PENDING"]));
      }),
    );
    const { result } = renderHook(() => useReservationWiringStatus(RES_ID, NOT_IN_FLIGHT), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);

    fail = true;
    await onePoll();
    await waitFor(() => expect(result.current.isError).toBe(true));
    // The rows already read stay (a failed refresh keeps them).
    expect(result.current.data?.connections).toHaveLength(1);
    const afterFailure = calls;
    await manyPolls();
    expect(calls).toBe(afterFailure);
  });

  it("never polls without a poll context", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        return HttpResponse.json(wiringAnswer(["PENDING"]));
      }),
    );
    const { result } = renderHook(() => useReservationWiringStatus(RES_ID), { wrapper: makeWrapper() });
    await firstAnswer(result);
    await manyPolls();
    expect(calls).toBe(1);
  });
});

describe("useReservation polling (issue #1331)", () => {
  it("refetches while PENDING_PROVISION and stops once ACTIVE", async () => {
    let calls = 0;
    let status = "PENDING_PROVISION";
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json(reservation(status));
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID, { pollWhileInFlight: true }), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));

    status = "ACTIVE";
    await onePoll();
    await waitFor(() => expect(result.current.data?.status).toBe("ACTIVE"));
    const settled = calls;
    await manyPolls();
    expect(calls).toBe(settled);
  });

  it("treats a status this build does not know as in flight", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json(reservation("PROVISIONING_INSTANCES"));
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID, { pollWhileInFlight: true }), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));
  });

  it("never polls for a caller that does not ask (the topology editor)", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json(reservation("PENDING_PROVISION"));
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID), { wrapper: makeWrapper() });
    await firstAnswer(result);
    await manyPolls();
    expect(calls).toBe(1);
  });
});

describe("usePaginatedReservations polling (issue #1331)", () => {
  it("refetches the same page while a listed row is in flight, and stops once none is", async () => {
    const seen: string[] = [];
    let second = "PENDING_PROVISION";
    server.use(
      http.get("/api/reservations/", ({ request }) => {
        const url = new URL(request.url);
        seen.push(`${url.searchParams.get("skip")}:${url.searchParams.get("limit")}`);
        return HttpResponse.json({
          items: [reservation("ACTIVE", "a"), reservation(second, "b")],
          total: 120,
          skip: 50,
          limit: 50,
        });
      }),
    );
    const { result } = renderHook(() => usePaginatedReservations(50, 50), { wrapper: makeWrapper() });
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(seen).toHaveLength(2));
    // The poll asks for the page the user is on, not the first one.
    expect(seen).toEqual(["50:50", "50:50"]);

    second = "COMPLETED";
    await onePoll();
    await waitFor(() => expect(result.current.data?.items[1].status).toBe("COMPLETED"));
    const settled = seen.length;
    await manyPolls();
    expect(seen).toHaveLength(settled);
  });

  it("stops polling the list when a fetch fails, instead of looping on the error", async () => {
    let calls = 0;
    let fail = false;
    server.use(
      http.get("/api/reservations/", () => {
        calls += 1;
        if (fail) return HttpResponse.json({ detail: "boom" }, { status: 503 });
        return HttpResponse.json({ items: [reservation("PENDING_PROVISION")], total: 1, skip: 0, limit: 50 });
      }),
    );
    const { result } = renderHook(() => usePaginatedReservations(0, 50), { wrapper: makeWrapper() });
    await firstAnswer(result);

    fail = true;
    await onePoll();
    await waitFor(() => expect(result.current.isError).toBe(true));
    const afterFailure = calls;
    expect(afterFailure).toBe(2);
    await manyPolls();
    expect(calls).toBe(afterFailure);
  });

  it("does not poll a page whose rows are all at rest", async () => {
    let calls = 0;
    server.use(
      http.get("/api/reservations/", () => {
        calls += 1;
        return HttpResponse.json({
          items: [reservation("ACTIVE", "a"), reservation("PENDING", "b"), reservation("FAILED", "c")].map(
            (r) => (r.status === "PENDING" ? { ...r, start_time: END } : r),
          ),
          total: 3,
          skip: 0,
          limit: 50,
        });
      }),
    );
    const { result } = renderHook(() => usePaginatedReservations(0, 50), { wrapper: makeWrapper() });
    await firstAnswer(result);
    await manyPolls();
    expect(calls).toBe(1);
  });
});
