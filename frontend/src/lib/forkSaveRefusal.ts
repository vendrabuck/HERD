import {
  forkConflictDetail,
  forkDeviceNotMemberDetail,
  forkL3ConfigUnavailableDetail,
  forkL3IntentInvalidDetail,
  forkL3IntentMalformedDetail,
  forkVersionChangedDetail,
  forkWriteMayBeStored,
} from "@/api/reservations";
import { errorDetail } from "@/lib/errors";
import type {
  ForkConflictDetail,
  ForkDeviceNotMemberDetail,
  ForkL3ConfigUnavailableDetail,
  ForkL3IntentInvalidDetail,
  ForkL3IntentMalformedDetail,
  ForkVersionChangedDetail,
} from "@/types/reservation.types";

/** What a failed fork save came to, and what its answer says of it. */
export interface ForkSaveRefusalDetails {
  /** The wiring was committed again since this canvas was made (TOPO-ORDER-4). */
  "newer version": ForkVersionChangedDetail;
  /** Another reservation holds a port the canvas needs (ADR 0006 Decision 4). */
  "port claimed": ForkConflictDetail;
  /** The canvas draws a device the reservation does not hold (issue #701). */
  "device not booked": ForkDeviceNotMemberDetail;
  /** Routes that cannot work (ADR 0014). */
  "routes refused": ForkL3IntentInvalidDetail;
  /** Routing intent the server could not read, which the Routing panel should never send. */
  "routes unreadable": ForkL3IntentMalformedDetail;
  /** The routes could not be checked, so nothing was stored. */
  "routes unchecked": ForkL3ConfigUnavailableDetail;
  /** No answer says what became of the save: it may be stored, now or in a moment (TOPO-UIFORK-19). */
  "may be stored": true;
  /** Any other refusal, as the sentence to show. */
  refused: string;
}

export type ForkSaveRefusalKind = keyof ForkSaveRefusalDetails;

export type ForkSaveRefusal<K extends ForkSaveRefusalKind = ForkSaveRefusalKind> = {
  [P in K]: { kind: P; detail: ForkSaveRefusalDetails[P] };
}[K];

const reads =
  <K extends ForkSaveRefusalKind>(kind: K, detailOf: (err: unknown) => ForkSaveRefusalDetails[K] | null) =>
  (err: unknown): ForkSaveRefusal | null => {
    const detail = detailOf(err);
    return detail === null ? null : ({ kind, detail } as ForkSaveRefusal);
  };

// The first that reads the answer names the refusal. "may be stored" comes after the ones
// it would take in: a 503 that says the routes were not checked stored nothing.
const KINDS = [
  reads("newer version", forkVersionChangedDetail),
  reads("port claimed", forkConflictDetail),
  reads("device not booked", forkDeviceNotMemberDetail),
  reads("routes refused", forkL3IntentInvalidDetail),
  reads("routes unreadable", forkL3IntentMalformedDetail),
  reads("routes unchecked", forkL3ConfigUnavailableDetail),
  reads("may be stored", (err) => forkWriteMayBeStored(err) || null),
];

/** THE judgment of a failed fork save: which of the kinds above it is. */
export function forkSaveRefusal(err: unknown): ForkSaveRefusal {
  for (const read of KINDS) {
    const refusal = read(err);
    if (refusal) return refusal;
  }
  return {
    kind: "refused",
    detail: errorDetail(err, "Failed to save the reservation fork"),
  };
}
