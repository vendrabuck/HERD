import toast from "react-hot-toast";
import {
  errorDetail,
  responseStatus,
  windowConflictDetail,
  windowConflictErrorText,
  type DeviceNameLookup,
} from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import {
  refusedByNameText,
  refusesLinesOfTheReservation,
  topologyKeepsDeviceText,
} from "@/lib/reservationRefusal";
import { REFUSES_WITH_4XX_OR_503, answerLostText } from "@/lib/removalOutcome";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";

/**
 * The text of a reservation PATCH refusal that names things, or null for any other
 * failure. A window-conflict 409 names each refused device and when it is free again
 * (`windowConflictErrorText`), a device `nameOf` cannot name in words (issue #2140). A
 * refusal that answers device ids beside its sentence (a device not found, a line that
 * cannot be wired) is written with names (`refusedByNameText`, issue #2152), and so is
 * the topology's refusal to let a device go (`topologyKeepsDeviceText`, issue #2240).
 * Names are isolated: the toast that shows the text takes BREAK_ANYWHERE_CLASS.
 */
export function namedRefusalText(err: unknown, nameOf: DeviceNameLookup): string | null {
  if (windowConflictDetail(err)) return windowConflictErrorText(err, "", nameOf);
  return refusedByNameText(err, "Update refused", nameOf) ?? topologyKeepsDeviceText(err, nameOf);
}

/** The first line for an edit no service could carry out: what became of it, and what next. */
export const NOTHING_CHANGED_TEXT = "The reservation was not changed. Try again in a minute.";

/**
 * The error toast for a failed reservation create or PATCH (issue #1939): the text of
 * `namedRefusalText`; for every other failure, an older server's plain 409 included, the
 * server's sentence through `errorDetail`, or `fallback`. `liveLineHint` is a last line,
 * the next step, for a refusal that names lines of the reservation's own wiring.
 *
 * A 503 is the server's word that a service it needs did not answer and that the
 * reservation is as it was (`knownUnchanged`, RES-FORK-27), so the toast says so first.
 */
export function toastReservationSaveFailure(
  err: unknown,
  fallback: string,
  nameOf: DeviceNameLookup,
  liveLineHint?: string,
): void {
  const named = namedRefusalText(err, nameOf);
  if (named === null) {
    const text = errorDetail(err, fallback);
    toast.error(responseStatus(err) === 503 ? `${NOTHING_CHANGED_TEXT} Reason: ${text}` : text);
    return;
  }
  const hint = liveLineHint !== undefined && refusesLinesOfTheReservation(err) ? `\n${liveLineHint}` : "";
  toast.error(named + hint, { className: BREAK_ANYWHERE_CLASS });
}

/**
 * A failed change of a reservation in its own dialogs: with no usable answer it may have
 * been made, and any other failure is `toastReservationSaveFailure`'s. The live editor
 * keeps to the latter, since it judges a lost answer of its own requests itself.
 */
export function toastReservationChangeFailure(
  err: unknown,
  fallback: string,
  nameOf: DeviceNameLookup,
  liveLineHint?: string,
): void {
  if (REFUSES_WITH_4XX_OR_503(err)) toastErrorUntilDismissed(CHANGE_ANSWER_LOST_TEXT);
  else toastReservationSaveFailure(err, fallback, nameOf, liveLineHint);
}

const CHANGE_ANSWER_LOST_TEXT = answerLostText("the reservation may have been changed", "it");
