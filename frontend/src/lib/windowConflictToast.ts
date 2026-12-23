import toast from "react-hot-toast";
import {
  errorDetail,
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

/**
 * The error toast for a failed reservation create or PATCH (issue #1939): the text of
 * `namedRefusalText`; for every other failure, an older server's plain 409 included, the
 * server's sentence through `errorDetail`, or `fallback`. `liveLineHint` is a last line,
 * the next step, for a refusal that names lines of the reservation's own wiring.
 */
export function toastReservationSaveFailure(
  err: unknown,
  fallback: string,
  nameOf: DeviceNameLookup,
  liveLineHint?: string,
): void {
  const named = namedRefusalText(err, nameOf);
  if (named === null) {
    toast.error(errorDetail(err, fallback));
    return;
  }
  const hint = liveLineHint !== undefined && refusesLinesOfTheReservation(err) ? `\n${liveLineHint}` : "";
  toast.error(named + hint, { className: BREAK_ANYWHERE_CLASS });
}
