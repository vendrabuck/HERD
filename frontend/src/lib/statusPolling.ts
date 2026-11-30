import type { Reservation, WiringStatusResponse } from "@/types/reservation.types";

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
 * The wiring-ledger row statuses at rest. A row exists only once a switch has
 * answered, so ACTIVE, RELEASED, and FAILED are each a recorded outcome. FAILED
 * is counted at rest by decision: the background retry reattempts it once a
 * minute up to an attempt limit the browser cannot see, and the Wiring tab's
 * Retry refreshes the list itself.
 */
export const WIRING_ROW_STATUSES_AT_REST: ReadonlySet<string> = new Set(["ACTIVE", "RELEASED", "FAILED"]);

/** Whether a reservation has a transition in flight at `now` (milliseconds since the epoch). */
export function reservationInFlight(
  reservation: Pick<Reservation, "status" | "start_time" | "end_time">,
  now: number = Date.now(),
): boolean {
  const rest = RESERVATION_STATUSES_AT_REST[reservation.status];
  if (rest === undefined) return true;
  if (rest === "final") return false;
  // A time that does not parse is NaN, and NaN <= now is false: at rest.
  return Date.parse(reservation[rest]) <= now;
}

/** What the Wiring tab knows beside the wiring answer itself. */
export interface WiringPollContext {
  /** The reservation shown has a transition in flight (`reservationInFlight`). */
  reservationInFlight: boolean;
  /**
   * The newest version of the reservation's fork, or null when unknown (no
   * fork read, or one that failed). Execution stamps a version as applied once
   * it has driven it, failed rows included (WIRE-ORDER-10), so a newer fork
   * version than the stamped one is an apply in flight.
   */
  latestForkVersion: number | null;
}

/** Whether a saved fork version is still waiting to be applied to the switches. */
export function wiringApplyPending(
  wiring: Pick<WiringStatusResponse, "frozen" | "last_applied_fork_version">,
  latestForkVersion: number | null,
): boolean {
  if (wiring.frozen || latestForkVersion === null) return false;
  return latestForkVersion > (wiring.last_applied_fork_version ?? 0);
}

/** Whether the Wiring tab has work in flight. */
export function wiringInFlight(wiring: WiringStatusResponse, context: WiringPollContext): boolean {
  if (context.reservationInFlight) return true;
  if (wiring.connections.some((row) => !WIRING_ROW_STATUSES_AT_REST.has(row.status))) return true;
  return wiringApplyPending(wiring, context.latestForkVersion);
}

/**
 * A `refetchInterval` that polls every `STATUS_POLL_INTERVAL_MS` while the
 * last answer says something is in flight, and never otherwise: not before
 * the first answer, not once nothing is in flight, and not while the query is
 * in its error state (a failed fetch, after the client's own retries, does not
 * loop; a later successful fetch, a Retry, or a window refocus, starts it
 * again). Polling also pauses while the tab is hidden, since no caller sets
 * `refetchIntervalInBackground`.
 */
export function pollWhileInFlight<T>(inFlight: (data: T) => boolean) {
  return (query: { state: { status: string; data: T | undefined } }): number | false => {
    if (query.state.status === "error") return false;
    const data = query.state.data;
    if (data === undefined) return false;
    return inFlight(data) ? STATUS_POLL_INTERVAL_MS : false;
  };
}
