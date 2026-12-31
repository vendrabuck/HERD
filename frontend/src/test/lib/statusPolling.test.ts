import { describe, expect, it } from "vitest";

import { RESERVATION_STATUSES } from "@/lib/reservationFilters";
import {
  FirstSeenInFlight,
  RESERVATION_STATUSES_AT_REST,
  STATUS_POLL_INTERVAL_MS,
  STATUS_POLL_SLOW_INTERVAL_MS,
  STATUS_POLL_STALE_THRESHOLD_MS,
  WIRING_ROW_STATUSES_AT_REST,
  lastReadFailed,
  newestInFlightSince,
  pollUntilKnown,
  pollWhileInFlight,
  reservationDetailInFlightSince,
  reservationInFlight,
  reservationInFlightSince,
  statusPollInterval,
  wiringApplyPending,
  wiringInFlight,
  wiringInFlightSince,
  wiringRefusalRetryingSince,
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

const AT_REST = { reservationInFlightSince: null, latestForkVersion: null, latestForkVersionSavedAt: null };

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
    expect(wiringInFlight(answer, { ...AT_REST, latestForkVersion: 2 })).toBe(false);
  });

  it("treats a row status it does not know as in flight", () => {
    const answer = wiring({ connections: [row("ACTIVE"), row("PENDING")] });
    expect(wiringInFlight(answer, AT_REST)).toBe(true);
  });

  it("treats a FAILED row that is in progress as in flight, and one that is not as at rest", () => {
    const joining = (in_progress?: boolean) =>
      wiring({ connections: [row("ACTIVE"), { ...row("FAILED"), in_progress }] });
    expect(wiringInFlight(joining(true), AT_REST)).toBe(true);
    expect(wiringInFlight(joining(false), AT_REST)).toBe(false);
    expect(wiringInFlight(joining(undefined), AT_REST)).toBe(false);
  });

  it("is in flight while the reservation itself is", () => {
    expect(wiringInFlight(wiring(), { ...AT_REST, reservationInFlightSince: NOW })).toBe(true);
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
    expect(wiringInFlight(wiring(overrides), { ...AT_REST, latestForkVersion: latest })).toBe(
      expected,
    );
  });
});

describe("pollWhileInFlight (issue #1331)", () => {
  // The data is the in-flight start itself (null at rest); the interval reads
  // the real clock, so each case dates its work from Date.now().
  const interval = pollWhileInFlight((since: number | null) => since);

  it("polls every 4 seconds while the last answer is in flight", () => {
    expect(STATUS_POLL_INTERVAL_MS).toBe(4_000);
    expect(interval({ state: { status: "success", data: Date.now() } })).toBe(STATUS_POLL_INTERVAL_MS);
  });

  it("polls every 30 seconds once the work has been in flight past the threshold", () => {
    const old = Date.now() - STATUS_POLL_STALE_THRESHOLD_MS - 60_000;
    expect(interval({ state: { status: "success", data: old } })).toBe(STATUS_POLL_SLOW_INTERVAL_MS);
  });

  it("does not poll once the answer is at rest", () => {
    expect(interval({ state: { status: "success", data: null } })).toBe(false);
  });

  it("does not poll before the first answer", () => {
    expect(interval({ state: { status: "pending", data: undefined } })).toBe(false);
  });

  it("does not poll in the error state, even over an earlier answer in flight", () => {
    expect(interval({ state: { status: "error", data: Date.now() } })).toBe(false);
  });
});

describe("pollUntilKnown (AI-PLAN-25)", () => {
  const SECOND = 1_000;
  /** The wait after reads that ended `read` and `failed` seconds ago (null: never), of work in flight for `since` seconds. */
  const wait = (since: number | null, read: number | null, failed: number | null) => {
    const ago = (seconds: number | null) => (seconds === null ? 0 : Date.now() - seconds * SECOND);
    const interval = pollUntilKnown<string>(() => (since === null ? null : ago(since)));
    return interval({ state: { data: read === null ? undefined : "read", dataUpdatedAt: ago(read), errorUpdatedAt: ago(failed) } });
  };

  it.each([
    ["nothing is in flight", null, 1, null, false],
    ["nothing is in flight and the last read failed", null, 9, 1, false],
    ["the last read was answered", 10, 1, null, 4],
    ["an earlier read failed and the last was answered", 30, 1, 5, 4],
    ["nothing was read yet", 1, null, null, 4],
    ["the first read failed at once", 1, 2, 0, 4],
    ["reads have failed for 10 seconds", 60, 11, 1, 10],
    ["reads have failed since the write was lost, long after the last answer", 12, 900, 2, 10],
    ["reads have failed for minutes", 600, 300, 1, 30],
    ["the work is old", 16 * 60, 1, null, 30],
    ["the start is the service's clock, ahead of this one", -600, 11, 1, 10],
  ] as [string, number | null, number | null, number | null, number | false][])("%s", (_what, since, read, failed, seconds) => {
    const waited = wait(since, read, failed);
    if (seconds === false) expect(waited).toBe(false);
    else expect(Math.round((waited as number) / SECOND)).toBe(seconds);
  });

  it("a start that is not known counts as recent, and does not stop the reading", () => {
    const interval = pollUntilKnown<string>(() => NaN);
    expect(interval({ state: { data: "x", dataUpdatedAt: 5, errorUpdatedAt: 0 } })).toBe(STATUS_POLL_INTERVAL_MS);
    expect(interval({ state: { data: "x", dataUpdatedAt: 1_000, errorUpdatedAt: 11_000 } })).toBe(10_000);
  });

  it("the last read failed only when no answer came after the failure", () => {
    expect([lastReadFailed({ dataUpdatedAt: 1, errorUpdatedAt: 2 }), lastReadFailed({ dataUpdatedAt: 2, errorUpdatedAt: 1 }), lastReadFailed({ dataUpdatedAt: 0, errorUpdatedAt: 0 })]).toEqual([true, false, false]);
  });
});

// Issue #1331 review: work can stay in flight for hours, so polling slows down
// once it has been in flight past a threshold, dated from the data.
describe("the slow rate for work in flight a long time (issue #1331)", () => {
  const T0 = Date.parse("2026-06-15T11:00:00Z");
  const UPDATED = "2026-06-15T11:30:00Z";

  it("polls every 30 seconds past 15 minutes in flight", () => {
    expect(STATUS_POLL_SLOW_INTERVAL_MS).toBe(30_000);
    expect(STATUS_POLL_STALE_THRESHOLD_MS).toBe(15 * 60 * 1000);
  });

  it.each([
    ["just begun", NOW, STATUS_POLL_INTERVAL_MS],
    ["exactly at the threshold", NOW - STATUS_POLL_STALE_THRESHOLD_MS, STATUS_POLL_INTERVAL_MS],
    ["just past the threshold", NOW - STATUS_POLL_STALE_THRESHOLD_MS - 1, STATUS_POLL_SLOW_INTERVAL_MS],
    ["hours ago", NOW - 5 * 3600 * 1000, STATUS_POLL_SLOW_INTERVAL_MS],
    ["not known (NaN)", Number.NaN, STATUS_POLL_INTERVAL_MS],
    ["in the future (a clock ahead of the browser)", NOW + 60_000, STATUS_POLL_INTERVAL_MS],
  ])("picks the interval for work in flight since %s", (_label, since, expected) => {
    expect(statusPollInterval(since, NOW)).toBe(expected);
  });

  it.each([
    ["PENDING past its start: the start", { ...resv("PENDING", PAST, FUTURE), updated_at: UPDATED }, Date.parse(PAST)],
    ["ACTIVE past its end: the end", { ...resv("ACTIVE", "2026-06-15T10:00:00Z", PAST), updated_at: UPDATED }, Date.parse(PAST)],
    ["PENDING_PROVISION: its latest write", { ...resv("PENDING_PROVISION", "2026-06-15T10:00:00Z"), updated_at: UPDATED }, Date.parse(UPDATED)],
    ["PENDING_PROVISION without updated_at: the start", resv("PENDING_PROVISION", "2026-06-15T10:00:00Z"), Date.parse("2026-06-15T10:00:00Z")],
    ["an unknown status: its latest write", { ...resv("PROVISIONING_INSTANCES"), updated_at: UPDATED }, Date.parse(UPDATED)],
    ["PENDING before its start: none", { ...resv("PENDING", FUTURE, FUTURE), updated_at: UPDATED }, null],
    ["ACTIVE before its end: none", { ...resv("ACTIVE", PAST, FUTURE), updated_at: UPDATED }, null],
    ["COMPLETED: none", { ...resv("COMPLETED", PAST, PAST), updated_at: UPDATED }, null],
  ])("dates a reservation in flight for %s", (_label, reservation, expected) => {
    expect(reservationInFlightSince(reservation, NOW)).toBe(expected);
  });

  it("takes the most recent start of several, null for none, and NaN over any number", () => {
    expect(newestInFlightSince([])).toBeNull();
    expect(newestInFlightSince([null, null])).toBeNull();
    expect(newestInFlightSince([T0, null, NOW, T0 + 1])).toBe(NOW);
    expect(newestInFlightSince([NOW, Number.NaN, T0])).toBeNaN();
  });

  it("remembers when it first saw something in flight, until it is at rest or the key changes", () => {
    const clock = new FirstSeenInFlight();
    expect(clock.since("r-1", true, T0)).toBe(T0);
    expect(clock.since("r-1", true, T0 + 60_000)).toBe(T0);
    expect(clock.since("r-2", true, T0 + 120_000)).toBe(T0 + 120_000);
    expect(clock.since("r-2", false, T0 + 180_000)).toBeNull();
    expect(clock.since("r-2", true, T0 + 240_000)).toBe(T0 + 240_000);
  });

  it("dates the Wiring tab's work from the most recent of its sources", () => {
    const pending = wiring({ last_applied_fork_version: 2 });
    const context = { ...AT_REST, latestForkVersion: 3, latestForkVersionSavedAt: T0 };
    // A pending apply dates from the newest version's save.
    expect(wiringInFlightSince(pending, context, null)).toBe(T0);
    // A save time that is not known counts as recent.
    expect(wiringInFlightSince(pending, { ...context, latestForkVersionSavedAt: null }, null)).toBeNaN();
    // Rows first seen in flight later than the save win.
    expect(wiringInFlightSince(pending, context, T0 + 5)).toBe(T0 + 5);
    // So does the reservation's own transition.
    expect(wiringInFlightSince(pending, { ...context, reservationInFlightSince: NOW }, T0 + 5)).toBe(NOW);
    // Nothing in flight: null.
    expect(wiringInFlightSince(wiring({ last_applied_fork_version: 3 }), context, null)).toBeNull();
  });
});

// RES-FORK-21: a wiring refusal the server retries keeps the open reservation
// refreshing, dated from its refused_at, so its notice goes once it clears.
describe("a wiring refusal in flight", () => {
  const REFUSED_AT = "2026-06-15T11:00:00Z";
  function refused(retrying: unknown, overrides: Record<string, unknown> = {}) {
    return {
      ...resv("ACTIVE", PAST, FUTURE),
      wiring_refusal: {
        reason: "port_claimed",
        retrying,
        ports: [],
        other_ports: 1,
        refused_at: REFUSED_AT,
        ...overrides,
      } as never,
    };
  }

  it("is in flight from refused_at while the server retries", () => {
    expect(wiringRefusalRetryingSince(refused(true))).toBe(Date.parse(REFUSED_AT));
    expect(reservationDetailInFlightSince(refused(true), NOW)).toBe(Date.parse(REFUSED_AT));
  });

  it("is at rest when the server does not retry, or says so in no boolean", () => {
    expect(wiringRefusalRetryingSince(refused(false))).toBeNull();
    expect(wiringRefusalRetryingSince(refused("true"))).toBeNull();
    expect(reservationDetailInFlightSince(refused(false), NOW)).toBeNull();
  });

  it("is at rest with no refusal, and for a reservation that is not ACTIVE", () => {
    expect(reservationDetailInFlightSince({ ...resv("ACTIVE", PAST, FUTURE), wiring_refusal: null }, NOW)).toBeNull();
    expect(reservationDetailInFlightSince(resv("ACTIVE", PAST, FUTURE), NOW)).toBeNull();
    expect(wiringRefusalRetryingSince({ ...refused(true), status: "COMPLETED" })).toBeNull();
  });

  it("counts a refused_at that does not parse as recent", () => {
    expect(wiringRefusalRetryingSince(refused(true, { refused_at: "soon" }))).toBeNaN();
  });

  it("takes the newer of the refusal and the reservation's own transition", () => {
    // An ACTIVE reservation past its end is in flight from its end.
    const ended = { ...refused(true), end_time: "2026-06-15T11:30:00Z" };
    expect(reservationDetailInFlightSince(ended, NOW)).toBe(Date.parse("2026-06-15T11:30:00Z"));
  });

  it("slows to the slow rate once the refusal is older than the threshold", () => {
    const since = wiringRefusalRetryingSince(refused(true))!;
    expect(statusPollInterval(since, since + 1000)).toBe(STATUS_POLL_INTERVAL_MS);
    expect(statusPollInterval(since, since + STATUS_POLL_STALE_THRESHOLD_MS + 1)).toBe(
      STATUS_POLL_SLOW_INTERVAL_MS,
    );
  });
});
