import { isAdminRole } from "@/lib/roles";
import { canCancelAs, canReleaseAs } from "@/lib/reservationStatus";
import type { Reservation } from "@/types/reservation.types";
import {
  REFUSES_WITH_4XX_OR_503,
  bulkAnswerLostSentence,
  type RemovalOutcomeRule,
} from "@/lib/removalOutcome";

/**
 * Pure logic behind the Reservations page's multi-select Cancel and Release
 * (issue #843). The page fans out over the per-id endpoints, so everything a
 * test needs to pin lives here: who is eligible, why the rest are not, how a
 * settled fan-out changes the selection, and the sentences shown to the user.
 */

type Caller = { id: string; role?: string | null } | null | undefined;

export type BulkAction = "cancel" | "release";

// finished: the reservation already ended (COMPLETED, CANCELLED, FAILED).
// not_active: Release only, a live reservation that is not ACTIVE yet.
// not_yours: the caller does not own it.
// sent: a Cancel or Release for it was already sent and the list has not been
// read since (it is locked, useReservationLocks, issue #1799).
export type SkipReason = "sent" | "finished" | "not_active" | "not_yours";

export interface SkippedReservation {
  reservation: Reservation;
  reason: SkipReason;
}

export interface SelectionPartition {
  eligible: Reservation[];
  skipped: SkippedReservation[];
}

const FINISHED_STATUSES = ["COMPLETED", "CANCELLED", "FAILED"];

function skipReason(action: BulkAction, reservation: Reservation, user: Caller) {
  const allowed =
    action === "cancel"
      ? canCancelAs(reservation, user)
      : canReleaseAs(reservation, user);
  if (allowed) return null;
  // The caller rule first: a row the caller may not touch is "not yours"
  // whatever its status, so the reason never hints at another user's
  // reservation state. Cancel is open to the owner or an admin, Release to the
  // owner alone (see canCancelAs and canReleaseAs).
  const mayAct =
    !!user && (user.id === reservation.user_id || (action === "cancel" && isAdminRole(user.role)));
  if (!mayAct) return "not_yours" as const;
  return FINISHED_STATUSES.includes(reservation.status)
    ? ("finished" as const)
    : ("not_active" as const);
}

/**
 * Split a selection into the rows the action will run on and the rows it will
 * not, with a reason per skipped row. Per row, never per batch, and through the
 * same gates the single-row buttons use. A locked row (`isLocked`: an action
 * for it is already out, or the list has not been read since it succeeded) is
 * skipped as `sent`, so the confirmation counts only what will be sent.
 */
export function partitionSelection(
  action: BulkAction,
  selected: readonly Reservation[],
  user: Caller,
  isLocked: (id: string) => boolean = () => false,
): SelectionPartition {
  const eligible: Reservation[] = [];
  const skipped: SkippedReservation[] = [];
  for (const reservation of selected) {
    const reason = isLocked(reservation.id) ? ("sent" as const) : skipReason(action, reservation, user);
    if (reason === null) eligible.push(reservation);
    else skipped.push({ reservation, reason });
  }
  return { eligible, skipped };
}

const REASON_ORDER: SkipReason[] = ["sent", "finished", "not_active", "not_yours"];
const REASON_TEXT: Record<SkipReason, string> = {
  sent: "already sent",
  finished: "already finished",
  not_active: "not active",
  not_yours: "not yours",
};

/** "1 already finished, 2 not yours": counts per reason, fixed order. */
export function describeSkipped(skipped: readonly SkippedReservation[]): string {
  return REASON_ORDER.map((reason) => ({
    reason,
    n: skipped.filter((s) => s.reason === reason).length,
  }))
    .filter(({ n }) => n > 0)
    .map(({ reason, n }) => `${n} ${REASON_TEXT[reason]}`)
    .join(", ");
}

function plural(n: number): string {
  return `${n} reservation${n === 1 ? "" : "s"}`;
}

const VERB: Record<BulkAction, { present: string; past: string }> = {
  cancel: { present: "Cancel", past: "Cancelled" },
  release: { present: "Release", past: "Released" },
};

export function confirmTitle(action: BulkAction): string {
  return action === "cancel" ? "Cancel Reservations" : "Release Reservations";
}

export function confirmLabel(action: BulkAction, partition: SelectionPartition): string {
  return `${VERB[action].present} ${plural(partition.eligible.length)}`;
}

export function keepLabel(action: BulkAction): string {
  return action === "cancel" ? "Keep reservations" : "Do not release";
}

const CONSEQUENCE: Record<BulkAction, string> = {
  cancel: "This releases their devices and cannot be undone.",
  release: "This ends them early and frees their devices.",
};

/**
 * The confirmation text: how many will be acted on, how many will not and why.
 * Never called with nothing eligible (the action is disabled then).
 */
export function confirmDescription(action: BulkAction, partition: SelectionPartition): string {
  const verb = VERB[action].present;
  const { eligible, skipped } = partition;
  const total = eligible.length + skipped.length;
  if (skipped.length === 0) {
    return `${verb} ${plural(eligible.length)}? ${CONSEQUENCE[action]}`;
  }
  const skippedText = `${skipped.length} will be skipped: ${describeSkipped(skipped)}.`;
  return `${verb} ${eligible.length} of the ${total} selected reservations? ${CONSEQUENCE[action]} ${skippedText}`;
}

/** Why an action is disabled when no selected row is eligible. */
export function noneEligibleMessage(
  action: BulkAction,
  skipped: readonly SkippedReservation[],
): string {
  const past = VERB[action].past.toLowerCase();
  return `None of the selected reservations can be ${past}: ${describeSkipped(skipped)}.`;
}

export interface BulkOutcome {
  /** Ids still selected: refusals, plus every id whose outcome is unknown. */
  remaining: Set<string>;
  succeeded: number;
  /**
   * Refused ids: the route's rule says nothing changed (a 4xx or a 503 for
   * every bulk route here). reason is the server's text, null when it sent none.
   */
  failures: { id: string; reason: string | null }[];
  /**
   * Ids whose own request got no usable answer (no answer, an unreadable one,
   * a 500, a gateway 502 or 504), or that got no result at all: each may have
   * been acted on, so none is counted as done or as refused (issue #1782).
   */
  unanswered: string[];
}

/**
 * Fold a Promise.allSettled result over `ids` (same order) into the selection.
 * A fulfilled row leaves the selection. A rejected row stays: a refusal
 * (`mayHaveActed` false, the shared rule by default) with the server's
 * reason, any other failure as unanswered. An id with no result is KEPT and
 * counted as unanswered, never assumed done (the applyBulkResult rule in
 * bulkStaging.ts).
 */
export function applySettled(
  selection: ReadonlySet<string>,
  ids: readonly string[],
  results: readonly PromiseSettledResult<unknown>[],
  reasonOf: (err: unknown) => string | null,
  mayHaveActed: RemovalOutcomeRule = REFUSES_WITH_4XX_OR_503,
): BulkOutcome {
  const remaining = new Set(selection);
  const failures: BulkOutcome["failures"] = [];
  const unanswered: string[] = [];
  let succeeded = 0;
  ids.forEach((id, i) => {
    const result = results[i];
    if (result && result.status === "fulfilled") {
      remaining.delete(id);
      succeeded += 1;
    } else if (result && !mayHaveActed(result.reason)) {
      failures.push({ id, reason: reasonOf(result.reason) });
    } else {
      unanswered.push(id);
    }
  });
  return { remaining, succeeded, failures, unanswered };
}

/** The one reason every failure shares, or null when they differ or are unknown. */
export function sharedReason(failures: BulkOutcome["failures"]): string | null {
  if (failures.length === 0) return null;
  const first = failures[0].reason;
  if (first === null || first === "") return null;
  return failures.every((f) => f.reason === first) ? first : null;
}

/**
 * The summary of a bulk removal, shared by the Reservations, Topologies, and
 * Inventory pages: "Cancelled 3 reservations" when every row was done;
 * "Cancelled 2, failed 1: reason" when a row was refused (the reason only
 * when every refusal shares it), then `refusedNote` as its own sentence when
 * the caller gives one (the Inventory page's "2 still cabled: remove their
 * cables first"); and, when a row got no usable answer, the
 * `bulkAnswerLostSentence` after it, alone when nothing was done or refused.
 * `counted` gives the counted noun ("1 reservation", "2 reservations").
 */
export function summarizeBulk(
  outcome: BulkOutcome,
  past: string,
  counted: (n: number) => string,
  refusedNote?: string,
): string {
  const refused = outcome.failures.length;
  const lost = outcome.unanswered.length;
  let lead = "";
  if (refused > 0) {
    lead = `${past} ${outcome.succeeded}, failed ${refused}`;
    const reason = sharedReason(outcome.failures);
    if (reason) lead += `: ${reason}`;
    if (refusedNote) lead += `. ${refusedNote}`;
  } else if (outcome.succeeded > 0 || lost === 0) {
    lead = `${past} ${counted(outcome.succeeded)}`;
  }
  if (lost === 0) return lead;
  const sentence = bulkAnswerLostSentence(counted(lost), lost !== 1, past.toLowerCase());
  return lead ? `${lead}. ${sentence}` : sentence;
}

/** The toast sentence: "Cancelled 2, failed 1: reason" or "Cancelled 3 reservations" (`summarizeBulk`). */
export function summarizeOutcome(action: BulkAction, outcome: BulkOutcome): string {
  return summarizeBulk(outcome, VERB[action].past, plural);
}
