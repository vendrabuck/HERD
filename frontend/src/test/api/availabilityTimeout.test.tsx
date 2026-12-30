import { isCancel } from "axios";
import axios from "axios";
import { http, HttpResponse } from "msw";
import { act, renderHook } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { describe, it, expect, vi, afterEach } from "vitest";

import { server } from "../mocks/server";
import { AVAILABILITY_TIMEOUT_MS, fetchAvailability, useAvailability } from "@/api/reservations";
import apiClient, { REFRESH_TIMEOUT_MS, withClientTimeout } from "@/api/client";
import { createQueryClient } from "@/lib/createQueryClient";
import { LOAD_FAILURE_NO_ANSWER, loadFailureDetail } from "@/lib/errors";
import { useAuthStore } from "@/stores/authStore";
import type { AvailabilityRequest } from "@/types/reservation.types";

// Issue #1971: an availability check that never answers fails at a client
// bound like any other failed check, and a superseded check is aborted.
// Only setTimeout and clearTimeout are faked, and the clock moves only when a
// test moves it, so the bound cannot pass between a step and its assertion.

const realSetTimeout = globalThis.setTimeout;

const REQUEST: AvailabilityRequest = {
  device_ids: ["dev-1"],
  start_time: "2030-01-01T00:00:00Z",
  end_time: "2030-01-02T00:00:00Z",
};

function freeAnswer(ids: string[]) {
  return {
    start_time: REQUEST.start_time,
    end_time: REQUEST.end_time,
    devices: ids.map((id) => ({
      device_id: id,
      exclusive: true,
      free: true,
      free_at: null,
      free_at_is_lower_bound: false,
      busy: [],
    })),
  };
}

async function untilWithoutAdvancing(done: () => boolean) {
  for (let i = 0; i < 200 && !done(); i++) {
    await vi.advanceTimersByTimeAsync(0);
    await new Promise((resolve) => realSetTimeout(resolve, 0));
  }
  expect(done()).toBe(true);
}

async function drainWithoutAdvancing() {
  for (let i = 0; i < 20; i++) {
    await vi.advanceTimersByTimeAsync(0);
    await new Promise((resolve) => realSetTimeout(resolve, 0));
  }
}

/** Settles `promise` into a spy, so a test can see whether and how it settled. */
function watch(promise: Promise<unknown>) {
  const outcome = { resolved: vi.fn(), rejected: vi.fn() };
  promise.then(outcome.resolved, outcome.rejected);
  return outcome;
}

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  useAuthStore.getState().clearAuth();
});

describe("the availability check's client bound (issue #1971)", () => {
  it("bounds the check at 15 seconds, the refresh, login, and canvas batch bound", () => {
    expect(AVAILABILITY_TIMEOUT_MS).toBe(15000);
    expect(AVAILABILITY_TIMEOUT_MS).toBe(REFRESH_TIMEOUT_MS);
  });

  it("a check that never answers is aborted at the bound and fails as a request that got no answer", async () => {
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", () => {
        calls += 1;
        return new Promise<never>(() => {});
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const outcome = watch(fetchAvailability(REQUEST));
    await untilWithoutAdvancing(() => calls === 1);
    const signal = (post.mock.calls[0][2] as { signal: AbortSignal }).signal;

    await vi.advanceTimersByTimeAsync(AVAILABILITY_TIMEOUT_MS - 1);
    await drainWithoutAdvancing();
    expect(outcome.resolved).not.toHaveBeenCalled();
    expect(outcome.rejected).not.toHaveBeenCalled();
    expect(signal.aborted).toBe(false);

    await vi.advanceTimersByTimeAsync(1);
    expect(signal.aborted).toBe(true);
    await untilWithoutAdvancing(() => outcome.rejected.mock.calls.length === 1);
    const error = outcome.rejected.mock.calls[0][0];
    expect(axios.isCancel(error)).toBe(true);
    // The dialog's reason for it: no answer came, never "could not be read".
    expect(loadFailureDetail(error)).toBe(LOAD_FAILURE_NO_ANSWER);
    expect(LOAD_FAILURE_NO_ANSWER).toBe("The server did not answer.");
    expect(outcome.resolved).not.toHaveBeenCalled();
  });

  it("aborts every request of a read past 200 devices together at the bound", async () => {
    const signals: AbortSignal[] = [];
    server.use(http.post("/api/reservations/availability", () => new Promise<never>(() => {})));
    const post = vi.spyOn(apiClient, "post");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const ids = Array.from({ length: 201 }, (_, i) => `dev-${i}`);
    const outcome = watch(fetchAvailability({ ...REQUEST, device_ids: ids }));
    await untilWithoutAdvancing(() => post.mock.calls.length === 2);
    for (const call of post.mock.calls) signals.push((call[2] as { signal: AbortSignal }).signal);
    await vi.advanceTimersByTimeAsync(AVAILABILITY_TIMEOUT_MS);
    expect(signals.map((s) => s.aborted)).toEqual([true, true]);
    await untilWithoutAdvancing(() => outcome.rejected.mock.calls.length === 1);
  });

  it("a check that answers just before the bound is read as usual and is not aborted", async () => {
    let answer: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        calls += 1;
        const body = (await request.json()) as { device_ids: string[] };
        await held;
        return HttpResponse.json(freeAnswer(body.device_ids));
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const outcome = watch(fetchAvailability(REQUEST));
    await untilWithoutAdvancing(() => calls === 1);
    const signal = (post.mock.calls[0][2] as { signal: AbortSignal }).signal;
    await vi.advanceTimersByTimeAsync(AVAILABILITY_TIMEOUT_MS - 1);
    answer();
    await untilWithoutAdvancing(() => outcome.resolved.mock.calls.length === 1);
    expect(outcome.resolved.mock.calls[0][0]).toEqual(freeAnswer(["dev-1"]).devices);
    // The bound passing after the answer changes nothing.
    await vi.advanceTimersByTimeAsync(AVAILABILITY_TIMEOUT_MS);
    expect(signal.aborted).toBe(false);
    expect(outcome.rejected).not.toHaveBeenCalled();
  });

  // A check that got a 401 waits on the API client's token refresh, which its
  // signal does not reach; the refresh has its own bound counted from when it
  // is sent. The check answers 401 five seconds before its bound, so without a
  // bound on the wait itself it would wait until the refresh gives up.
  it("a check whose 401 waits on a token refresh that never answers still fails at the bound", async () => {
    const seen = { checks: 0, refreshes: 0 };
    let answer401: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      answer401 = resolve;
    });
    server.use(
      http.post("/api/reservations/availability", async () => {
        seen.checks += 1;
        await held;
        return HttpResponse.json({ detail: "Token expired" }, { status: 401 });
      }),
      http.post("/api/auth/refresh", () => {
        seen.refreshes += 1;
        return new Promise<never>(() => {});
      }),
    );
    useAuthStore.getState().setTokens("access-1", "refresh-1");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const outcome = watch(fetchAvailability(REQUEST));
    await untilWithoutAdvancing(() => seen.checks === 1);
    await vi.advanceTimersByTimeAsync(AVAILABILITY_TIMEOUT_MS - 5000);
    answer401();
    await untilWithoutAdvancing(() => seen.refreshes === 1);
    await vi.advanceTimersByTimeAsync(4999);
    await drainWithoutAdvancing();
    expect(outcome.rejected).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    await untilWithoutAdvancing(() => outcome.rejected.mock.calls.length === 1);
    expect(loadFailureDetail(outcome.rejected.mock.calls[0][0])).toBe(LOAD_FAILURE_NO_ANSWER);
    // The refresh giving up later changes nothing, and is not a sign-out.
    await vi.advanceTimersByTimeAsync(REFRESH_TIMEOUT_MS);
    await drainWithoutAdvancing();
    expect(seen.checks).toBe(1);
    expect(outcome.rejected).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState().accessToken).toBe("access-1");
  });

  it("a check whose caller's signal fires is aborted at once, before the bound", async () => {
    let calls = 0;
    server.use(
      http.post("/api/reservations/availability", () => {
        calls += 1;
        return new Promise<never>(() => {});
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const caller = new AbortController();
    const outcome = watch(fetchAvailability(REQUEST, caller.signal));
    await untilWithoutAdvancing(() => calls === 1);
    const signal = (post.mock.calls[0][2] as { signal: AbortSignal }).signal;
    expect(signal.aborted).toBe(false);
    caller.abort();
    expect(signal.aborted).toBe(true);
    await untilWithoutAdvancing(() => outcome.rejected.mock.calls.length === 1);
    expect(axios.isCancel(outcome.rejected.mock.calls[0][0])).toBe(true);
  });

  it("useAvailability aborts the request of a window it no longer asks about", async () => {
    const asked: string[] = [];
    server.use(
      http.post("/api/reservations/availability", async ({ request }) => {
        const body = (await request.json()) as { start_time: string };
        asked.push(body.start_time);
        return new Promise<never>(() => {});
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const { rerender } = renderHook(({ request }) => useAvailability(request), {
      wrapper,
      initialProps: { request: REQUEST },
    });
    await act(() => untilWithoutAdvancing(() => asked.length === 1));
    const first = (post.mock.calls[0][2] as { signal: AbortSignal }).signal;
    expect(first.aborted).toBe(false);
    rerender({ request: { ...REQUEST, start_time: "2030-01-01T01:00:00Z" } });
    await act(() => untilWithoutAdvancing(() => asked.length === 2));
    expect(first.aborted).toBe(true);
    const second = (post.mock.calls[1][2] as { signal: AbortSignal }).signal;
    expect(second.aborted).toBe(false);
  });
});

/** What the call rejected with. */
const failure = (call: Promise<unknown>) => call.then(() => undefined, (error: unknown) => error);

describe("withClientTimeout with a caller's signal (issue #1971)", () => {
  it("fires at the bound, or when the caller's signal fires, and lets the caller's signal go after", async () => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    // The bound alone.
    let seen: AbortSignal | null = null;
    const bound = failure(
      withClientTimeout(100, (signal) => {
        seen = signal;
        return new Promise<never>(() => {});
      }),
    );
    await vi.advanceTimersByTimeAsync(99);
    expect(seen!.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(seen!.aborted).toBe(true);
    // The call ends with it, though `send` never heard of the signal (issue #2467).
    expect(isCancel(await bound)).toBe(true);

    // A caller's signal that fires first.
    const caller = new AbortController();
    let inner: AbortSignal | null = null;
    const innerEnd = failure(
      withClientTimeout(
        100,
        (signal) => {
          inner = signal;
          return new Promise<never>(() => {});
        },
        caller.signal,
      ),
    );
    caller.abort();
    expect(inner!.aborted).toBe(true);
    expect(isCancel(await innerEnd)).toBe(true);

    // A caller's signal that already fired.
    const fired = new AbortController();
    fired.abort();
    let early: AbortSignal | null = null;
    const earlyEnd = failure(
      withClientTimeout(
        100,
        (signal) => {
          early = signal;
          return new Promise<never>(() => {});
        },
        fired.signal,
      ),
    );
    expect(early!.aborted).toBe(true);
    expect(isCancel(await earlyEnd)).toBe(true);

    // Once `send` settles, the caller's signal is let go: firing it later
    // aborts nothing.
    const later = new AbortController();
    let settledSignal: AbortSignal | null = null;
    await withClientTimeout(
      100,
      async (signal) => {
        settledSignal = signal;
        return 1;
      },
      later.signal,
    );
    later.abort();
    expect(settledSignal!.aborted).toBe(false);
  });
});
