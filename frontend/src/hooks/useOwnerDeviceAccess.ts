import { useMemo } from "react";
import { useOwnerDeviceAnswer } from "@/api/reservations";
import {
  NO_OWNER_JUDGEMENT,
  ownerDeviceAccess,
  type OwnerDeviceAccess,
} from "@/lib/ownerDeviceAccess";
import { addsForAnotherOwnerAs } from "@/lib/reservationStatus";
import { useAuthStore } from "@/stores/authStore";
import type { Reservation } from "@/types/reservation.types";

/**
 * What Edit Resources and the live-edit palette mark for `reservation` (issue
 * #2169): asked only when the signed-in admin edits another user's reservation
 * (`addsForAnotherOwnerAs`); for anyone else, and while `reservation` is null,
 * nothing is read, marked, or said.
 */
export function useOwnerDeviceAccess(reservation: Reservation | null): OwnerDeviceAccess {
  const user = useAuthStore((s) => s.user);
  const wanted = reservation !== null && addsForAnotherOwnerAs(reservation, user);
  const { data, isError } = useOwnerDeviceAnswer(wanted ? reservation.id : null);
  return useMemo(
    () => (wanted ? ownerDeviceAccess(reservation, data, isError) : NO_OWNER_JUDGEMENT),
    [wanted, reservation, data, isError],
  );
}
