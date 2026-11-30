import { describe, expect, it } from "vitest";

import { RESERVATION_STATUSES } from "@/lib/reservationFilters";
import {
  RESERVATION_STATUSES_AT_REST,
  STATUS_POLL_INTERVAL_MS,
  WIRING_ROW_STATUSES_AT_REST,
  pollWhileInFlight,
  reservationInFlight,
  wiringApplyPending,
  wiringInFlight,
} from "@/lib/statusPolling";
import type { WiringConnectionStatus, WiringStatusResponse } from "@/types/reservation.types";

// Issue #1331. The clock is passed in, so no case depends on when it runs.
const NOW = Date.parse("2026-06-15T12:00:00Z");
const PAST = "2026-06-15T11:59:59Z";
const FUTURE = "2026-06-15T12:00:01Z";

function resv(status: string, start_time = PAST, end_time = FUTURE) {
  return { status: status as never, start_time, end_time };
}

function row(status: string): WiringConnectionStatus {
  return {
    id: `row-${status}`,
    switch_device_id: "sw-1",
    layer: "l1",
    port_a: "et1",
    port_b: "et2",
    status: status as never,
    attempts: 1,
    last_error: null,
    retryable: false,
    created_at: null,
    released_at: null,
  };
}

function wiring(overrides: Partial<WiringStatusResponse> = {}): WiringStatusResponse {
  return {
    reservation_id: "r-1",
    last_applied_fork_version: 2,
    frozen: false,
    connections: [],
    ...overrides,
  };
}

const AT_REST = { reservationInFlight: false, latestForkVersion: null };

describe("reservation statuses in flight (issue #1331)", () => {
  it("lists every known status at rest except PENDING_PROVISION", () => {
    const atRest = RESERVATION_STATUSES.filter((s) => s in RESERVATION_STATUSES_AT_REST);
    expect(atRest).toEqual(RESERVATION_STATUSES.filter((s) => s !== "PENDING_PROVISION"));
    expect(Object.keys(RESERVATION_STATUSES_AT_REST).sort()).toEqual(
      ["ACTIVE", "CANCELLED", "COMPLETED", "FAILED", "PENDING"],
    );
  });

  it.each([
    ["PENDING_PROVISION inside its window", resv("PENDING_PROVISION"), true],
    ["an unknown status", resv("PROVISIONING_INSTANCES"), true],
    ["COMPLETED", resv("COMPLETED", PAST, PAST), false],
    ["CANCELLED", resv("CANCELLED", PAST, PAST), false],
    ["FAILED", resv("FAILED", PAST, PAST), false],
    ["PENDING before its start", resv("PENDING", FUTURE, FUTURE), false],
    ["PENDING once its start has passed", resv("PENDING", PAST, FUTURE), true],
    ["ACTIVE before its end", resv("ACTIVE", PAST, FUTURE), false],
    ["ACTIVE once its end has passed", resv("ACTIVE", PAST, PAST), true],
    ["PENDING with a start that does not parse", resv("PENDING", "not a time", FUTURE), false],
  ])("decides whether %s is in flight", (_label, reservation, expected) => {
    expect(reservationInFlight(reservation, NOW)).toBe(expected);
  });

  it("treats the start instant itself as passed", () => {
    expect(reservationInFlight(resv("PENDING", "2026-06-15T12:00:00Z", FUTURE), NOW)).toBe(true);
  });
});

describe("wiring in flight (issue #1331)", () => {
  it("holds exactly the three ledger statuses at rest", () => {
    expect([...WIRING_ROW_STATUSES_AT_REST].sort()).toEqual(["ACTIVE", "FAILED", "RELEASED"]);
  });

  it("is at rest when every row is ACTIVE, RELEASED, or FAILED and the last save is applied", () => {
    const answer = wiring({ connections: [row("ACTIVE"), row("RELEASED"), row("FAILED")] });
    expect(wiringInFlight(answer, { reservationInFlight: false, latestForkVersion: 2 })).toBe(false);
  });

  it("treats a row status it does not know as in flight", () => {
    const answer = wiring({ connections: [row("ACTIVE"), row("PENDING")] });
    expect(wiringInFlight(answer, AT_REST)).toBe(true);
  });

  it("is in flight while the reservation itself is", () => {
    expect(wiringInFlight(wiring(), { reservationInFlight: true, latestForkVersion: null })).toBe(true);
  });

  it.each([
    ["a newer saved version", { last_applied_fork_version: 2 }, 3, true],
    ["the applied version", { last_applied_fork_version: 3 }, 3, false],
    ["an older version (applied past it)", { last_applied_fork_version: 4 }, 3, false],
    ["a first version with nothing applied yet", { last_applied_fork_version: null }, 1, true],
    ["an unknown fork version", { last_applied_fork_version: null }, null, false],
    ["a newer version on frozen wiring", { last_applied_fork_version: 2, frozen: true }, 3, false],
  ])("decides whether a fork apply is pending for %s", (_label, overrides, latest, expected) => {
    expect(wiringApplyPending(wiring(overrides), latest)).toBe(expected);
    expect(wiringInFlight(wiring(overrides), { reservationInFlight: false, latestForkVersion: latest })).toBe(
      expected,
    );
  });
});

describe("pollWhileInFlight (issue #1331)", () => {
  const interval = pollWhileInFlight((n: number) => n > 0);

  it("polls every 4 seconds while the last answer is in flight", () => {
    expect(STATUS_POLL_INTERVAL_MS).toBe(4_000);
    expect(interval({ state: { status: "success", data: 1 } })).toBe(STATUS_POLL_INTERVAL_MS);
  });

  it("does not poll once the answer is at rest", () => {
    expect(interval({ state: { status: "success", data: 0 } })).toBe(false);
  });

  it("does not poll before the first answer", () => {
    expect(interval({ state: { status: "pending", data: undefined } })).toBe(false);
  });

  it("does not poll in the error state, even over an earlier answer in flight", () => {
    expect(interval({ state: { status: "error", data: 1 } })).toBe(false);
  });
});
