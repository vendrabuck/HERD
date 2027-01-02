import toast from "react-hot-toast";
import {
  loadFailureDetail,
  responseDetail,
  responseStatus,
  type DeviceNameLookup,
} from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { deviceText } from "@/lib/reservationRefusal";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { namedRefusalText } from "@/lib/windowConflictToast";

/** A Commit that would leave the reservation with no device, refused before anything is
 * sent: the PATCH that follows the save refuses an empty device set (RES-PATCH-6). */
export const NO_DEVICE_COMMIT_TEXT =
  "A reservation needs at least one device. Keep one on the canvas, or end the reservation instead";

/** A Commit pressed while the browser reports no network: nothing was sent. */
export const OFFLINE_COMMIT_TEXT =
  "Nothing was committed, because the browser is offline. Your canvas is unchanged. Commit again once you are back online.";
export const OFFLINE_COMMIT_TOAST_ID = "offline-commit";

/** A Commit whose fork save got no answer that says what became of it (TOPO-UIFORK-19). */
export const COMMIT_MAY_BE_STORED_TEXT =
  "No usable answer came back, so this Commit may still be stored. Your canvas is unchanged. Commit again to make sure it is stored.";
export const COMMIT_MAY_BE_STORED_TOAST_ID = "commit-may-be-stored";

/** A Commit whose reservation could not be read, or not read again: nothing was sent. */
export const RESERVATION_UNREAD_COMMIT_TEXT =
  "Could not load this reservation, so nothing was committed; reload the page to try again";
/** A Commit that cannot tell a device taken off the canvas from one it never held, since
 * the version the draft names, which may not be the last one, could not be read: nothing
 * was sent (TOPO-UIFORK-17). */
export const COMMITTED_CANVAS_UNREAD_TEXT =
  "Could not read the saved version your draft was edited from, so nothing was committed. Commit again to retry.";
/** A Commit that cannot tell whether a device taken off the canvas is a dynamic instance,
 * which no Commit takes off, since inventory did not answer: nothing is sent. */
export const DEVICES_UNREAD_COMMIT_TEXT =
  "Could not read the devices you took off the canvas, so nothing was committed. Commit again to retry.";

/** The last line of an add refused for a line of the last committed canvas (RES-PATCH-8). */
export const COMMIT_WITHOUT_NEW_DEVICES_TEXT =
  "The last committed canvas has this line. Commit without the new devices first, then add them.";

export const COMMIT_AGAIN_TEXT = "Commit again to retry.";
/** The last line of the same refusal in Edit Resources, whose way out is a live edit. */
export const TAKE_LINE_OFF_IN_LIVE_EDIT_TEXT =
  "To take the line off, press Edit topology on the reservation, delete it, and commit. Then change the devices here.";

export const TAKE_REFUSED_OFF_TEXT =
  "Take each refused device off the canvas, or ask an admin for access to it, then commit.";
/** After a 403, whose sentence does not say which device it is about: one that stays on
 * the reservation, drawn on the canvas or not. */
export const ASK_FOR_ACCESS_TEXT =
  "One of the reservation's devices is no longer visible to you, or to the reservation's owner. Ask an admin for access to it and commit again before you leave this page, or ask the admin to make the change.";
export const RELOAD_RESERVATION_TEXT = "Reload the page to see the reservation as it is now.";

const TOAST_ID = "device-set-after-save";

/** How many devices the toast names before "and N more". */
export const STILL_BOOKED_SHOWN = 10;

// Reservations' sentence for a PATCH another edit of the same reservation beat to the
// row (RES-PATCH-15), the one 409 a second try can pass: the others say the reservation
// has ended or a device is booked. Changed there, the text only loses its retry line.
const CHANGED_BY_ANOTHER_EDIT =
  "Reservation was changed by another edit during the update; nothing was changed";

/**
 * Whether the reservation is known to be as it was: an answer refused the PATCH. Without
 * an answer the client could read, or with a 500 or a gateway's 502 or 504, the devices
 * may already be off.
 */
export function knownUnchanged(status: number | null): boolean {
  return status !== null && (status < 500 || status === 503);
}

/** Whether sending the same device set again can succeed with nothing else changed. */
function retryCanSucceed(err: unknown): boolean {
  const status = responseStatus(err);
  if (status === null || status >= 500 || status === 408 || status === 429) return true;
  return status === 409 && responseDetail(err) === CHANGED_BY_ANOTHER_EDIT;
}

function nextStep(err: unknown): string {
  if (retryCanSucceed(err)) return COMMIT_AGAIN_TEXT;
  const status = responseStatus(err);
  const data = (err as { response?: { data?: unknown } }).response?.data;
  const notFound = !!data && typeof data === "object" && "missing_device_ids" in data;
  if (status === 403) return ASK_FOR_ACCESS_TEXT;
  return notFound ? TAKE_REFUSED_OFF_TEXT : RELOAD_RESERVATION_TEXT;
}

/**
 * The toast of a live-edit Commit whose canvas was stored and whose device set was not
 * (TOPO-UIFORK-2, issue #2240): what stands, with the devices taken off the canvas that
 * the reservation still holds; why, in the refusal's own names or the server's
 * sentence; and what to do. "Commit again" is said only where a second try can succeed.
 * Where the devices may already be off (`knownUnchanged`), the text does not say they
 * are still on.
 */
export function deviceSetAfterSaveText(
  err: unknown,
  removedIds: readonly string[],
  nameOf: DeviceNameLookup,
): string {
  const count = removedIds.length;
  const devices = count === 1 ? "1 device" : `${count} devices`;
  const unchanged = knownUnchanged(responseStatus(err));
  const stands = unchanged
    ? `Canvas saved, but ${devices} ${count === 1 ? "is" : "are"} still on the reservation: `
    : `Canvas saved, but taking ${devices} off the reservation was not confirmed: `;
  const names = removedIds.slice(0, STILL_BOOKED_SHOWN).map((id) => deviceText(id, nameOf));
  if (count > STILL_BOOKED_SHOWN) names.push(`and ${count - STILL_BOOKED_SHOWN} more`);
  const reason = namedRefusalText(err, nameOf) ?? loadFailureDetail(err);
  return [
    `${stands}${names.join(", ")}.`,
    /[.!?]$/.test(reason) ? reason : `${reason}.`,
    nextStep(err),
  ].join(" ");
}

/** Shows it until it is dismissed: the state it tells of stays. One id, so a second
 * refused Commit replaces the message instead of stacking another. */
export function toastDeviceSetAfterSave(
  err: unknown,
  removedIds: readonly string[],
  nameOf: DeviceNameLookup,
): void {
  toastErrorUntilDismissed(deviceSetAfterSaveText(err, removedIds, nameOf), {
    id: TOAST_ID,
    className: BREAK_ANYWHERE_CLASS,
  });
}

/** Takes the message down: the next Commit says how it went. */
export function dismissDeviceSetAfterSave(): void {
  toast.dismiss(TOAST_ID);
}
