import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider, focusManager } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { server } from "../mocks/server";
import {
  usePaginatedReservations,
  useReservation,
  useReservationFork,
  useReservationWiringStatus,
} from "@/api/reservations";
import {
  STATUS_POLL_INTERVAL_MS,
  STATUS_POLL_SLOW_INTERVAL_MS,
  STATUS_POLL_STALE_THRESHOLD_MS,
} from "@/lib/statusPolling";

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
    // The latest write is now, so a PENDING_PROVISION row is recent work
    // (polled every 4 seconds) unless a test dates it otherwise.
    updated_at: new Date().toISOString(),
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
  const client = createQueryClient({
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

const NOT_IN_FLIGHT = { reservationInFlightSince: null, latestForkVersion: null, latestForkVersionSavedAt: null };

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
      () => useReservationWiringStatus(RES_ID, { ...NOT_IN_FLIGHT, reservationInFlightSince: Date.now() }),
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
      () => useReservationWiringStatus(RES_ID, { ...NOT_IN_FLIGHT, latestForkVersion: 3, latestForkVersionSavedAt: Date.now() }),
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

  // RES-FORK-21: a wiring refusal the server retries keeps the read going
  // until the answer no longer carries it.
  it("refetches an ACTIVE reservation while its wiring refusal is retried, and stops once it clears", async () => {
    let calls = 0;
    let refusal: unknown = {
      reason: "port_claimed",
      retrying: true,
      ports: [],
      other_ports: 1,
      refused_at: new Date().toISOString(),
    };
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json({ ...reservation("ACTIVE"), wiring_refusal: refusal });
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID, { pollWhileInFlight: true }), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));

    refusal = null;
    await onePoll();
    await waitFor(() => expect(result.current.data?.wiring_refusal).toBeNull());
    const settled = calls;
    await manyPolls();
    expect(calls).toBe(settled);
  });

  it("does not refetch an ACTIVE reservation whose wiring refusal is not retried", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json({
          ...reservation("ACTIVE"),
          wiring_refusal: {
            reason: "device_not_in_reservation",
            retrying: false,
            ports: [],
            other_ports: 0,
            refused_at: new Date().toISOString(),
          },
        });
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID, { pollWhileInFlight: true }), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await manyPolls();
    expect(calls).toBe(1);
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

// Issue #1331 review: work can stay in flight for hours by design, so once it
// has been in flight past STATUS_POLL_STALE_THRESHOLD_MS, dated from the data
// (or, for wiring rows, from the first answer that showed them in flight),
// the views poll every STATUS_POLL_SLOW_INTERVAL_MS instead.
describe("the slow rate for work in flight a long time (issue #1331)", () => {
  async function advance(ms: number) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  function iso(ms: number) {
    return new Date(ms).toISOString();
  }

  it("re-reads a reservation provisioning since long ago every 30 seconds, not every 4", async () => {
    let calls = 0;
    const updated_at = iso(Date.now() - STATUS_POLL_STALE_THRESHOLD_MS - 60_000);
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json({ ...reservation("PENDING_PROVISION"), updated_at });
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID, { pollWhileInFlight: true }), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(calls).toBe(1);
    await advance(STATUS_POLL_SLOW_INTERVAL_MS - STATUS_POLL_INTERVAL_MS * 5 + 500);
    await waitFor(() => expect(calls).toBe(2));
  });

  it("switches from 4 to 30 seconds once the work passes the threshold", async () => {
    let calls = 0;
    // Provisioning since 6 seconds short of the threshold: the reads at 0 and
    // 4 seconds see recent work, the read at 8 seconds sees stale work.
    const updated_at = iso(Date.now() - STATUS_POLL_STALE_THRESHOLD_MS + 6_000);
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        calls += 1;
        return HttpResponse.json({ ...reservation("PENDING_PROVISION"), updated_at });
      }),
    );
    const { result } = renderHook(() => useReservation(RES_ID, { pollWhileInFlight: true }), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await advance(STATUS_POLL_INTERVAL_MS * 2 + 200);
    await waitFor(() => expect(calls).toBe(3));
    await advance(STATUS_POLL_SLOW_INTERVAL_MS - 5_000);
    expect(calls).toBe(3);
    await advance(6_000);
    await waitFor(() => expect(calls).toBe(4));
  });

  it("keeps the list at 4 seconds while any in-flight row is recent, and slows it once none is", async () => {
    let calls = 0;
    let rows: ReturnType<typeof reservation>[] = [];
    server.use(
      http.get("/api/reservations/", () => {
        calls += 1;
        return HttpResponse.json({ items: rows, total: rows.length, skip: 0, limit: 50 });
      }),
    );
    const old = { ...reservation("PENDING_PROVISION", "a"), updated_at: iso(Date.now() - 2 * STATUS_POLL_STALE_THRESHOLD_MS) };
    const recent = { ...reservation("PENDING_PROVISION", "b"), updated_at: iso(Date.now()) };
    rows = [old, recent];
    const { result } = renderHook(() => usePaginatedReservations(0, 50), { wrapper: makeWrapper() });
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));

    // The recent row finishes; only the old one is in flight.
    rows = [old, { ...recent, status: "ACTIVE" }];
    await onePoll();
    await waitFor(() => expect(calls).toBe(3));
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(calls).toBe(3);
    await advance(STATUS_POLL_SLOW_INTERVAL_MS - STATUS_POLL_INTERVAL_MS * 5 + 500);
    await waitFor(() => expect(calls).toBe(4));
  });

  it("slows the Wiring rows once they have been seen in flight past the threshold, across refetches", async () => {
    let calls = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        calls += 1;
        return HttpResponse.json(wiringAnswer(["PENDING"]));
      }),
    );
    const { result } = renderHook(() => useReservationWiringStatus(RES_ID, NOT_IN_FLIGHT), {
      wrapper: makeWrapper(),
    });
    await firstAnswer(result);
    await onePoll();
    await waitFor(() => expect(calls).toBe(2));

    // The clock passes the threshold without firing any timer; the poll
    // already scheduled still fires 4 seconds after the last answer.
    vi.setSystemTime(Date.now() + STATUS_POLL_STALE_THRESHOLD_MS);
    await onePoll();
    await waitFor(() => expect(calls).toBe(3));
    await advance(STATUS_POLL_INTERVAL_MS * 5);
    expect(calls).toBe(3);
    await advance(STATUS_POLL_SLOW_INTERVAL_MS - STATUS_POLL_INTERVAL_MS * 5 + 500);
    await waitFor(() => expect(calls).toBe(4));
  });

  it("dates the Wiring rows afresh for another reservation", async () => {
    const OTHER_ID = "22222222-2222-2222-2222-222222222222";
    const calls: Record<string, number> = { [RES_ID]: 0, [OTHER_ID]: 0 };
    server.use(
      http.get("/api/reservations/:id/wiring-status", ({ params }) => {
        calls[params.id as string] += 1;
        return HttpResponse.json(wiringAnswer(["PENDING"]));
      }),
    );
    const { result, rerender } = renderHook(
      ({ id }: { id: string }) => useReservationWiringStatus(id, NOT_IN_FLIGHT),
      { wrapper: makeWrapper(), initialProps: { id: RES_ID } },
    );
    await firstAnswer(result);
    vi.setSystemTime(Date.now() + STATUS_POLL_STALE_THRESHOLD_MS);
    await onePoll();
    await waitFor(() => expect(calls[RES_ID]).toBe(2));

    // The same hook now shows another reservation whose rows are in flight:
    // it has just been seen, so it polls at 4 seconds.
    rerender({ id: OTHER_ID });
    await waitFor(() => expect(calls[OTHER_ID]).toBe(1));
    await onePoll();
    await waitFor(() => expect(calls[OTHER_ID]).toBe(2));
  });
});

// RES-FORK-21: the Wiring tab of a reservation whose wiring refusal the
// server does not retry reads the fork once per opening; that read asks
// cabling to create it, and a read that succeeds clears the refusal.
describe("useReservationFork while a wiring refusal shows", () => {
  // Retries on, as the app's own client has, so a read that is not told
  // otherwise would be sent twice on a failure.
  function retryingWrapper() {
    const client = createQueryClient({ defaultOptions: { queries: { retry: 1, retryDelay: 0 } } });
    return ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
  }

  function serveRefusedFork() {
    const calls = { n: 0 };
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, () => {
        calls.n += 1;
        return HttpResponse.json({ detail: "Cabling fork-create answered 409" }, { status: 503 });
      }),
    );
    return calls;
  }

  it("asks once, with no retry and no refetch on focus, while the refusal holds", async () => {
    const fork = serveRefusedFork();
    const { result } = renderHook(() => useReservationFork(RES_ID, { whileRefused: true }), {
      wrapper: retryingWrapper(),
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await manyPolls();
    expect(fork.n).toBe(1);
    focusManager.setFocused(undefined);
  });

  it("retries a failed read that is not refused (the twin of the case above)", async () => {
    const fork = serveRefusedFork();
    const { result } = renderHook(() => useReservationFork(RES_ID), { wrapper: retryingWrapper() });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(fork.n).toBe(2);
  });

  it("reads the reservation and its wiring rows again once the read succeeds, and not the fork", async () => {
    const asked = { reservation: 0, wiring: 0, fork: 0 };
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        asked.reservation += 1;
        return HttpResponse.json(reservation("ACTIVE"));
      }),
      http.get(`/api/reservations/${RES_ID}/wiring-status`, () => {
        asked.wiring += 1;
        return HttpResponse.json(wiringAnswer([]));
      }),
      http.get(`/api/reservations/${RES_ID}/fork`, () => {
        asked.fork += 1;
        return HttpResponse.json({ versions: [] });
      }),
    );
    const { result } = renderHook(
      () => ({
        reservation: useReservation(RES_ID),
        wiring: useReservationWiringStatus(RES_ID),
        fork: useReservationFork(RES_ID, { whileRefused: true }),
      }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.fork.isSuccess).toBe(true));
    await waitFor(() => expect(asked).toEqual({ reservation: 2, wiring: 2, fork: 1 }));
    await manyPolls();
    expect(asked).toEqual({ reservation: 2, wiring: 2, fork: 1 });
  });

  it("reads nothing else once the read succeeds without a refusal", async () => {
    const asked = { reservation: 0, fork: 0 };
    server.use(
      http.get(`/api/reservations/${RES_ID}`, () => {
        asked.reservation += 1;
        return HttpResponse.json(reservation("ACTIVE"));
      }),
      http.get(`/api/reservations/${RES_ID}/fork`, () => {
        asked.fork += 1;
        return HttpResponse.json({ versions: [] });
      }),
    );
    const { result } = renderHook(
      () => ({ reservation: useReservation(RES_ID), fork: useReservationFork(RES_ID) }),
      { wrapper: makeWrapper() },
    );
    await waitFor(() => expect(result.current.fork.isSuccess).toBe(true));
    await waitFor(() => expect(result.current.reservation.isSuccess).toBe(true));
    await manyPolls();
    expect(asked).toEqual({ reservation: 1, fork: 1 });
  });
});
