import { act, renderHook } from "@testing-library/react";
import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";

import {
  AVAILABILITY_SETTLE_MS,
  useSettledAvailabilityRequest,
} from "@/hooks/useSettledAvailabilityRequest";
import type { AvailabilityRequest } from "@/types/reservation.types";

// Issue #1968: the availability check asks about a typed window only once it
// has stayed unchanged for a pause, and about the window it mounted with at
// once. Only setTimeout and clearTimeout are faked; the clock moves only when
// a test moves it.

function question(start: string): AvailabilityRequest {
  return { device_ids: ["d-1"], start_time: start, end_time: "2030-03-02T00:00:00.000Z" };
}

const A = question("2030-03-01T10:00:00.000Z");
const B = question("2030-03-01T11:00:00.000Z");
const C = question("2030-03-01T12:00:00.000Z");
const D = question("2030-03-01T13:00:00.000Z");

function mount(initial: AvailabilityRequest | null) {
  return renderHook(({ request }) => useSettledAvailabilityRequest(request), {
    initialProps: { request: initial },
  });
}

async function advance(ms: number) {
  await act(() => vi.advanceTimersByTimeAsync(ms));
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
});

afterEach(() => {
  vi.useRealTimers();
});

describe("useSettledAvailabilityRequest (issue #1968)", () => {
  it("waits 300 ms, the list pages' search pause", () => {
    expect(AVAILABILITY_SETTLE_MS).toBe(300);
  });

  it("asks about the window it mounts with at once", () => {
    const { result } = mount(A);
    expect(result.current).toEqual({ settled: A, pending: false });
  });

  it("asks about a changed window only once it has stayed unchanged for the pause, and says it is pending until then", async () => {
    const { result, rerender } = mount(A);
    rerender({ request: B });
    expect(result.current).toEqual({ settled: A, pending: true });
    await advance(AVAILABILITY_SETTLE_MS - 1);
    expect(result.current).toEqual({ settled: A, pending: true });
    await advance(1);
    expect(result.current).toEqual({ settled: B, pending: false });
  });

  it("restarts the pause on each change inside it, so only the last window is asked about", async () => {
    const { result, rerender } = mount(A);
    const seen: (AvailabilityRequest | null)[] = [];
    rerender({ request: B });
    seen.push(result.current.settled);
    await advance(AVAILABILITY_SETTLE_MS - 1);
    rerender({ request: C });
    seen.push(result.current.settled);
    await advance(AVAILABILITY_SETTLE_MS - 1);
    rerender({ request: D });
    seen.push(result.current.settled);
    await advance(AVAILABILITY_SETTLE_MS - 1);
    seen.push(result.current.settled);
    expect(seen).toEqual([A, A, A, A]);
    await advance(1);
    expect(result.current).toEqual({ settled: D, pending: false });
  });

  it("does not restart the pause for an equal window rebuilt as a new object", async () => {
    const { result, rerender } = mount(A);
    rerender({ request: B });
    await advance(AVAILABILITY_SETTLE_MS - 1);
    rerender({ request: { ...B, device_ids: [...B.device_ids] } });
    expect(result.current.pending).toBe(true);
    await advance(1);
    expect(result.current).toEqual({ settled: B, pending: false });
  });

  it("is not pending once the window is back to the one already asked about", async () => {
    const { result, rerender } = mount(A);
    rerender({ request: B });
    expect(result.current.pending).toBe(true);
    rerender({ request: { ...A } });
    expect(result.current).toEqual({ settled: A, pending: false });
    await advance(AVAILABILITY_SETTLE_MS);
    expect(result.current).toEqual({ settled: A, pending: false });
  });

  it("lets go of the asked window after the pause once there is nothing to ask, and is never pending for nothing", async () => {
    const { result, rerender } = mount(A);
    rerender({ request: null });
    expect(result.current).toEqual({ settled: A, pending: false });
    await advance(AVAILABILITY_SETTLE_MS);
    expect(result.current).toEqual({ settled: null, pending: false });
  });

  it("waits the pause for a window that follows nothing to ask, mounted with nothing", async () => {
    const { result, rerender } = mount(null);
    expect(result.current).toEqual({ settled: null, pending: false });
    rerender({ request: A });
    expect(result.current).toEqual({ settled: null, pending: true });
    await advance(AVAILABILITY_SETTLE_MS);
    expect(result.current).toEqual({ settled: A, pending: false });
  });
});
