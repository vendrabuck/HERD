import { responseStatus } from "@/lib/errors";
import type { ReservationStatus } from "@/types/reservation.types";

/**
 * What the live editor says when a reservation's fork read answers 404 and
 * the reservation is not ACTIVE (issue #2067, RES-FORK-5): only an ACTIVE
 * reservation creates its fork on a read, so one that ended without a fork
 * has no as-built record to open.
 */
export const NO_AS_BUILT_RECORD_TEXT =
  "This reservation has no as-built record: it ended before its topology was set up.";

/** The live editor's state when its fork read has failed (issue #2067). */
export type ForkLoadFailure = "no-as-built" | "failed" | "waiting";

/**
 * Decide what a failed fork read means. A 404 on a reservation the editor has
 * read as not ACTIVE is `no-as-built`; a 404 while the reservation read is
 * still out is `waiting` (the answer decides which it is); any other failure,
 * a 404 on an ACTIVE reservation or one the editor could not read included, is
 * `failed`.
 */
export function forkLoadFailure(
  forkError: unknown,
  reservation: { status: ReservationStatus } | null,
  reservationLoading: boolean,
): ForkLoadFailure {
  if (responseStatus(forkError) !== 404) return "failed";
  if (reservation) return reservation.status === "ACTIVE" ? "failed" : "no-as-built";
  return reservationLoading ? "waiting" : "failed";
}
