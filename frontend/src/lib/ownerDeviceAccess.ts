import type { Reservation } from "@/types/reservation.types";
import { isolated } from "@/lib/operatorText";

/**
 * Which devices an admin may add to another user's reservation, as the page
 * marks them (issue #2169, RES-PATCH-16). The server is the judge of every save
 * (RES-PATCH-7, RES-FORK-4) and answers here with the judge's own set, so a
 * device is marked only when that answer is in hand and leaves the device out:
 * while the answer is loading, and when it failed, nothing is marked and
 * `unchecked` puts one line above the list instead. The page is never stricter
 * than the save.
 */

/** The answer of `GET /reservations/{id}/owner-device-access`, once checked. */
export type OwnerDeviceAnswer =
  | { judged: false }
  | { judged: true; visible: ReadonlySet<string> };

export interface OwnerDeviceAccess {
  /** The owner's name as the reservation holds it; empty or blank reads as "the owner". */
  ownerName: string;
  /** An answer is wanted and not in hand: loading, or failed. */
  unchecked: boolean;
  /** The read ended without a usable answer. */
  failed: boolean;
  /** Whether the save would refuse adding this device because the owner cannot see it. */
  refuses: (deviceId: string) => boolean;
}

/** Nothing to mark and nothing to say: no answer is wanted. */
export const NO_OWNER_JUDGEMENT: OwnerDeviceAccess = {
  ownerName: "",
  unchecked: false,
  failed: false,
  refuses: () => false,
};

/**
 * The marks for `reservation`, from the answer (undefined while there is none).
 * A device already on the reservation is never marked, whatever its owner sees
 * now: the save judges only added devices.
 */
export function ownerDeviceAccess(
  reservation: Pick<Reservation, "owner_name" | "device_ids">,
  answer: OwnerDeviceAnswer | undefined,
  failed: boolean,
): OwnerDeviceAccess {
  const onReservation = new Set(reservation.device_ids);
  // A failed read drops an earlier answer: it may no longer hold.
  const usable = failed ? undefined : answer;
  return {
    ownerName: reservation.owner_name,
    unchecked: usable === undefined,
    failed,
    refuses: (deviceId) =>
      usable !== undefined &&
      usable.judged &&
      !onReservation.has(deviceId) &&
      !usable.visible.has(deviceId),
  };
}

/** The owner's name when it has one to show; the caller writes "the owner" otherwise. */
export function shownOwnerName(ownerName: string | null | undefined): string | null {
  return ownerName?.trim() ? ownerName : null;
}

/** Why a device cannot be added, with the owner's name as it is stored: for an accessible name. */
export function ownerCannotSeeLabel(ownerName: string | null | undefined): string {
  return `${shownOwnerName(ownerName) ?? "The owner"} cannot see this device`;
}

/** The same sentence as a string on screen (a toast, a tooltip): the owner's name isolated. */
export function ownerCannotSeeText(ownerName: string | null | undefined): string {
  const name = shownOwnerName(ownerName);
  return ownerCannotSeeLabel(name === null ? null : isolated(name));
}
