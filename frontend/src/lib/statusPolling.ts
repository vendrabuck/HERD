import type { Reservation, WiringStatusResponse } from "@/types/reservation.types";
import { ownValue } from "@/lib/ownValue";
import { shownWiringRefusal } from "@/lib/wiringRefusal";

/**
 * Status polling for a reservation the user is looking at (issue #1331): its
 * status and its wiring rows refresh on their own while work is in flight, and
 * the polling stops once nothing is. "In flight" comes from the state machines
 * in docs/specs/reservations.md section 4 and docs/specs/provisioning-and-wiring.md
 * section 4, through ONE constant per machine that lists the statuses AT REST.
 * A status missing from the constant, a value a later backend adds included,
 * counts as in flight and keeps polling rather than freezing the view.
 */

/** One poll every 4 seconds while something is in flight (the issue asked for 3 to 5). */
export const STATUS_POLL_INTERVAL_MS = 4_000;

/**
 * Work can stay in flight for hours by design: a PENDING reservation past its
 * start whose activation keeps failing until its end, a PENDING_PROVISION one
 * with the provisioning timeout at 0, a fork version execution never stamps.
 * Once the work has been in flight for more than
 * `STATUS_POLL_STALE_THRESHOLD_MS`, measured from a timestamp in the data
 * where there is one (never from when the page opened), the view polls every
 * `STATUS_POLL_SLOW_INTERVAL_MS` instead. The same bound as
 * `STALE_RUNNING_THRESHOLD_MS` in src/api/ldapSync.ts, for the same reason.
 */
export const STATUS_POLL_STALE_THRESHOLD_MS = 15 * 60 * 1000;
export const STATUS_POLL_SLOW_INTERVAL_MS = 30_000;

/**
 * The reservation statuses at rest, each with what ends that rest:
 * - `final`: no transition leaves it (COMPLETED, CANCELLED, FAILED);
 * - `start_time` or `end_time`: it holds still until that instant, when the
 *   expiration sweep owes it a transition (a PENDING row is claimed into
 *   PENDING_PROVISION, or failed, once its start passes; an ACTIVE row is
 *   completed once its end passes), so from that instant it is in flight.
 * PENDING_PROVISION is absent on purpose: provisioning is in flight.
 */
export const RESERVATION_STATUSES_AT_REST: Readonly<Record<string, "final" | "start_time" | "end_time">> = {
  COMPLETED: "final",
  CANCELLED: "final",
  FAILED: "final",
  PENDING: "start_time",
  ACTIVE: "end_time",
};

/**
 * The wiring-ledger row statuses at rest. ACTIVE, RELEASED, and FAILED are each a
 * recorded outcome, but for a FAILED row that is `in_progress`: a VLAN join whose
 * switch has not answered yet (`wiringRowsInFlight`). FAILED is counted at rest by decision: the background retry reattempts it once a
 * minute up to an attempt limit the browser cannot see, and the Wiring tab's
 * Retry refreshes the list itself.
 */
export const WIRING_ROW_STATUSES_AT_REST: ReadonlySet<string> = new Set(["ACTIVE", "RELEASED", "FAILED"]);

/**
 * When a reservation's transition in flight began, in milliseconds since the
 * epoch, or null when it has none at `now`:
 * - PENDING past its start: the start; ACTIVE past its end: the end (the
 *   instant the sweep came to owe it a transition);
 * - PENDING_PROVISION, or a status this build does not know: `updated_at`,
 *   the latest write, which is at or after the moment the row entered that
 *   status (the record carries no closer timestamp), or the start when the
 *   answer has no `updated_at`.
 * A time that does not parse gives NaN, which `statusPollInterval` treats as
 * recent.
 */
export function reservationInFlightSince(
  reservation: Pick<Reservation, "status" | "start_time" | "end_time" | "updated_at">,
  now: number = Date.now(),
): number | null {
  const rest = ownValue(RESERVATION_STATUSES_AT_REST, reservation.status);
  if (rest === undefined) return Date.parse(reservation.updated_at ?? reservation.start_time);
  if (rest === "final") return null;
  // A time that does not parse is NaN, and NaN <= now is false: at rest.
  const boundary = Date.parse(reservation[rest]);
  return boundary <= now ? boundary : null;
}

/** Whether a reservation has a transition in flight at `now` (milliseconds since the epoch). */
export function reservationInFlight(
  reservation: Pick<Reservation, "status" | "start_time" | "end_time" | "updated_at">,
  now: number = Date.now(),
): boolean {
  return reservationInFlightSince(reservation, now) !== null;
}

/**
 * The most recent of several in-flight starts, or null when none is in flight.
 * A view with several things in flight polls fast while any of them is
 * recent. NaN (a start that is not known) wins, so it polls fast too.
 */
export function newestInFlightSince(starts: readonly (number | null)[]): number | null {
  let newest: number | null = null;
  for (const since of starts) {
    if (since === null) continue;
    if (newest === null || Number.isNaN(since) || since > newest) newest = since;
    if (Number.isNaN(newest)) return newest;
  }
  return newest;
}

/**
 * When a wiring refusal the server is retrying began (its `refused_at`, NaN
 * when that does not parse, so recent), or null when the reservation shows
 * none or the server does not retry it. An ACTIVE reservation whose wiring
 * cabling refused for a held port is retried by the sweep, and the refusal
 * clears once the fork is created; until then the open reservation is in
 * flight, so its notice goes and its wiring rows come without a reload.
 */
export function wiringRefusalRetryingSince(
  reservation: Pick<Reservation, "status" | "wiring_refusal">,
): number | null {
  const refusal = shownWiringRefusal(reservation);
  return refusal?.retrying ? refusal.refusedAt : null;
}

/**
 * When the reservation detail's work in flight began, or null when none is:
 * the reservation's own transition (`reservationInFlightSince`) or a wiring
 * refusal the server is retrying (`wiringRefusalRetryingSince`), the newer.
 */
export function reservationDetailInFlightSince(
  reservation: Pick<
    Reservation,
    "status" | "start_time" | "end_time" | "updated_at" | "wiring_refusal"
  >,
  now: number = Date.now(),
): number | null {
  return newestInFlightSince([
    reservationInFlightSince(reservation, now),
    wiringRefusalRetryingSince(reservation),
  ]);
}

/** What the Wiring tab knows beside the wiring answer itself. */
export interface WiringPollContext {
  /**
   * When the reservation shown began its transition in flight
   * (`reservationInFlightSince`), or null when it has none or its status does
   * not refresh.
   */
  reservationInFlightSince: number | null;
  /**
   * The newest version of the reservation's fork, or null when unknown (no
   * fork read, or one that failed). Execution stamps a version as applied once
   * it has driven it, failed rows included (WIRE-ORDER-10), so a newer fork
   * version than the stamped one is an apply in flight.
   */
  latestForkVersion: number | null;
  /** When that newest version was saved (its `created_at`), or null when unknown. */
  latestForkVersionSavedAt: number | null;
}

/** Whether a saved fork version is still waiting to be applied to the switches. */
export function wiringApplyPending(
  wiring: Pick<WiringStatusResponse, "frozen" | "last_applied_fork_version">,
  latestForkVersion: number | null,
): boolean {
  if (wiring.frozen || latestForkVersion === null) return false;
  return latestForkVersion > (wiring.last_applied_fork_version ?? 0);
}

/** Whether a wiring row is `in_progress` or has a status outside `WIRING_ROW_STATUSES_AT_REST`. */
export function wiringRowsInFlight(wiring: Pick<WiringStatusResponse, "connections">): boolean {
  return wiring.connections.some(
    (row) => row.in_progress === true || !WIRING_ROW_STATUSES_AT_REST.has(row.status),
  );
}

/**
 * Remembers when it first saw something in flight, for one key at a time: a
 * row carries no timestamp for the status it is in, so the Wiring tab dates
 * its rows' work from the first answer that showed it. The memory survives
 * any number of answers that are still in flight, and resets on one at rest
 * or on a new key (another reservation).
 */
export class FirstSeenInFlight {
  private seen: { key: string; at: number } | null = null;

  /** When `inFlight` began to hold for `key`, or null when it does not hold. */
  since(key: string, inFlight: boolean, now: number = Date.now()): number | null {
    if (!inFlight) {
      this.seen = null;
      return null;
    }
    if (this.seen?.key !== key) this.seen = { key, at: now };
    return this.seen.at;
  }
}

/**
 * When the Wiring tab's work in flight began, or null when none is.
 * `rowsInFlightSince` is when the rows were first seen in flight (null when
 * they are at rest, `wiringRowsInFlight`); a pending fork apply dates from the
 * newest version's save (NaN, so recent, when that is unknown).
 */
export function wiringInFlightSince(
  wiring: WiringStatusResponse,
  context: WiringPollContext,
  rowsInFlightSince: number | null,
): number | null {
  return newestInFlightSince([
    context.reservationInFlightSince,
    rowsInFlightSince,
    wiringApplyPending(wiring, context.latestForkVersion)
      ? (context.latestForkVersionSavedAt ?? Number.NaN)
      : null,
  ]);
}

/** Whether the Wiring tab has work in flight. */
export function wiringInFlight(wiring: WiringStatusResponse, context: WiringPollContext): boolean {
  return wiringInFlightSince(wiring, context, wiringRowsInFlight(wiring) ? 0 : null) !== null;
}

/**
 * The poll interval for work in flight since `since`: every
 * `STATUS_POLL_INTERVAL_MS`, and every `STATUS_POLL_SLOW_INTERVAL_MS` once
 * more than `STATUS_POLL_STALE_THRESHOLD_MS` has passed. NaN (not known)
 * counts as recent.
 */
export function statusPollInterval(since: number, now: number = Date.now()): number {
  return now - since > STATUS_POLL_STALE_THRESHOLD_MS
    ? STATUS_POLL_SLOW_INTERVAL_MS
    : STATUS_POLL_INTERVAL_MS;
}

/**
 * A `refetchInterval` that polls while the last answer says something is in
 * flight (`inFlightSince` gives when it began, or null at rest), at
 * `statusPollInterval`, and never otherwise: not before the first answer, not
 * once nothing is in flight, and not while the query is in its error state (a
 * failed fetch, after the client's own retries, does not loop; a later
 * successful fetch, a Retry, or a window refocus, starts it again). Polling
 * also pauses while the tab is hidden, since no caller sets
 * `refetchIntervalInBackground`.
 */
export function pollWhileInFlight<T>(inFlightSince: (data: T) => number | null) {
  return (query: { state: { status: string; data: T | undefined } }): number | false => {
    if (query.state.status === "error") return false;
    const data = query.state.data;
    if (data === undefined) return false;
    const since = inFlightSince(data);
    return since === null ? false : statusPollInterval(since);
  };
}

/** The two times of a query's state that say whether its last read failed, and since when. */
export interface ReadTimes {
  dataUpdatedAt: number;
  errorUpdatedAt: number;
}

/** Whether the last attempt to read, that ended, failed. */
export const lastReadFailed = (read: ReadTimes) => read.errorUpdatedAt > read.dataUpdatedAt;

/**
 * A `refetchInterval` for something whose end the page promised to find out, a write whose
 * answer was lost: like `pollWhileInFlight`, but it starts before a first answer and goes on
 * after a read that failed, since what lost the write often loses the reads after it. The
 * wait is then as long as the reads have been failing, so it about doubles each time, up to
 * `STATUS_POLL_SLOW_INTERVAL_MS`. It ends only when `inFlightSince` says that nothing is in
 * flight, or with the page. `inFlightSince` is given `undefined` before a first answer.
 */
export function pollUntilKnown<T>(inFlightSince: (data: T | undefined) => number | null) {
  return (query: { state: ReadTimes & { data: T | undefined } }): number | false => {
    const since = inFlightSince(query.state.data);
    if (since === null) return false;
    const usual = statusPollInterval(since);
    if (!lastReadFailed(query.state)) return usual;
    const { dataUpdatedAt, errorUpdatedAt } = query.state;
    // `since` may be the service's clock, or not known (NaN): it counts only where it can be right.
    const failingFrom = since > dataUpdatedAt && since < errorUpdatedAt ? since : dataUpdatedAt;
    return Math.max(usual, Math.min(errorUpdatedAt - failingFrom, STATUS_POLL_SLOW_INTERVAL_MS));
  };
}
