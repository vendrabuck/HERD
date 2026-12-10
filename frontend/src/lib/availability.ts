import type { AvailabilityRequest, Reservation } from "@/types/reservation.types";

// The availability question each reservation dialog asks (issue #1939,
// RES-AVAIL): which devices, over which half-open window, and whose booking
// does not count. Each answers null when there is nothing to ask, so the
// dialog sends no request.

/**
 * The availability question for the dialog's devices over the typed window
 * (issue #1939), or null while there is nothing to ask: the dialog is closed,
 * no device is selected, or either time is missing, unreadable, or the end is
 * not after the start (the create would refuse it before any check).
 */
export function createAvailabilityRequest(
  open: boolean,
  deviceIds: string[],
  startTime: string,
  endTime: string,
): AvailabilityRequest | null {
  if (!open || deviceIds.length === 0 || !startTime || !endTime) return null;
  const start = new Date(startTime);
  const end = new Date(endTime);
  if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime()) || end <= start) return null;
  return { device_ids: deviceIds, start_time: start.toISOString(), end_time: end.toISOString() };
}

/**
 * The availability question for an Edit devices dialog (issue #1939): the
 * devices `askIds` names that the reservation does not already hold, deduped
 * and sorted, over the window a device add is judged in, `[max(now, start),
 * end)` (RES-PATCH-9), with the reservation itself excluded (RES-AVAIL-6).
 * Null when no such device is left or the window is empty (an end already
 * past), so nothing is asked.
 */
export function editDevicesAvailabilityRequest(
  reservation: Pick<Reservation, "id" | "device_ids" | "start_time" | "end_time">,
  askIds: Iterable<string>,
  now: Date,
): AvailabilityRequest | null {
  const held = new Set(reservation.device_ids);
  const ids = [...new Set(askIds)].filter((id) => !held.has(id)).sort();
  const start = new Date(Math.max(now.getTime(), new Date(reservation.start_time).getTime()));
  const end = new Date(reservation.end_time);
  if (ids.length === 0 || !(end.getTime() > start.getTime())) return null;
  return {
    device_ids: ids,
    start_time: start.toISOString(),
    end_time: end.toISOString(),
    exclude_reservation_id: reservation.id,
  };
}

/**
 * The availability question for an end-time edit (issue #1939): the
 * reservation's devices over the added span `[old end, new end)`, the window
 * an extension is judged in (RES-PATCH-4), with the reservation itself
 * excluded. Null when the edited end is not later than the stored one (a
 * shortening or no change asks nothing) or cannot be read.
 */
export function extensionAvailabilityRequest(
  reservation: Pick<Reservation, "id" | "device_ids" | "end_time">,
  endTimeLocal: string,
): AvailabilityRequest | null {
  const newEnd = new Date(endTimeLocal);
  const oldEnd = new Date(reservation.end_time);
  if (Number.isNaN(newEnd.getTime()) || reservation.device_ids.length === 0) return null;
  if (!(newEnd.getTime() > oldEnd.getTime())) return null;
  return {
    device_ids: reservation.device_ids,
    start_time: oldEnd.toISOString(),
    end_time: newEnd.toISOString(),
    exclude_reservation_id: reservation.id,
  };
}
