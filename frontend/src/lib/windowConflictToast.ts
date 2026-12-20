import toast from "react-hot-toast";
import {
  errorDetail,
  windowConflictDetail,
  windowConflictErrorText,
  type DeviceNameLookup,
} from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";

/**
 * The error toast for a failed reservation create or PATCH (issue #1939). A
 * window-conflict 409 names each refused device and when it is free again
 * (`windowConflictErrorText`), its device names isolated, a device `nameOf`
 * cannot name in words (issue #2140), and the toast taking BREAK_ANYWHERE_CLASS; every other failure, an older server's plain 409
 * included, is the server's sentence through `errorDetail`, or `fallback`.
 */
export function toastReservationSaveFailure(
  err: unknown,
  fallback: string,
  nameOf: DeviceNameLookup,
): void {
  if (windowConflictDetail(err)) {
    toast.error(windowConflictErrorText(err, fallback, nameOf), {
      className: BREAK_ANYWHERE_CLASS,
    });
  } else {
    toast.error(errorDetail(err, fallback));
  }
}
