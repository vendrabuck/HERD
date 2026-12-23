import type { Reservation } from "@/types/reservation.types";
import { ownerLabel, resolvedDeviceLabel } from "@/lib/nameLabels";
import { isolated } from "@/lib/operatorText";

/**
 * Which devices an admin may add to another user's reservation, as the page
 * marks them (issue #2169, RES-PATCH-16). The server is the judge of every save
 * (RES-PATCH-7, RES-FORK-4) and answers here with the judge's own set, so a
 * device is marked only when that answer is in hand and leaves the device out:
 * while the answer is loading, and when it failed, nothing is marked, and
 * `failed` puts one line above the list. The marks are as of the last read: a
 * device the owner was given since stays marked until the next one.
 */

/** The answer of `GET /reservations/{id}/owner-device-access`, once checked. */
export type OwnerDeviceAnswer =
  | { judged: false }
  | { judged: true; visible: ReadonlySet<string> };

export interface OwnerDeviceAccess {
  /** The owner's name as the reservation holds it; empty or blank reads as "the owner". */
  ownerName: string;
  /** The read ended without a usable answer. */
  failed: boolean;
  /** Whether, by the last answer, the save would refuse adding this device because the owner cannot see it. */
  refuses: (deviceId: string) => boolean;
}

/** Nothing to mark and nothing to say: no answer is wanted. */
export const NO_OWNER_JUDGEMENT: OwnerDeviceAccess = {
  ownerName: "",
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
    failed,
    refuses: (deviceId) =>
      usable !== undefined &&
      usable.judged &&
      !onReservation.has(deviceId) &&
      !usable.visible.has(deviceId),
  };
}

/** Why a device cannot be added, with the owner's name as it is stored: for an accessible name. */
export function ownerCannotSeeLabel(ownerName: string | null | undefined): string {
  return `${ownerLabel(ownerName, true).text} cannot see this device`;
}

/** The same sentence as a string on screen (a toast, a tooltip): the owner's name isolated. */
export function ownerCannotSeeText(ownerName: string | null | undefined): string {
  const { text, named } = ownerLabel(ownerName, true);
  return `${named ? isolated(text) : text} cannot see this device`;
}

/**
 * The toast for the devices of an AI proposal that Modify left out: each by its
 * name, isolated, or the fixed words for a name that is blank or missing.
 */
export function ownerCannotSeeProposedText(
  ownerName: string | null | undefined,
  deviceNames: readonly (string | null | undefined)[],
): string {
  const owner = ownerLabel(ownerName, true);
  const devices = deviceNames.map((name) => {
    const { text, named } = resolvedDeviceLabel(name);
    return named ? isolated(text) : text;
  });
  const what =
    devices.length === 1
      ? "this device, so it was not placed"
      : "these devices, so they were not placed";
  return `${owner.named ? isolated(owner.text) : owner.text} cannot see ${what}: ${devices.join(", ")}`;
}
