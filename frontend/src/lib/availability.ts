import type { AvailabilityRequest, DeviceAvailability, Reservation } from "@/types/reservation.types";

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
 * Null when no such device is left, a stored time cannot be read, or the
 * window is empty (the end, read to the millisecond, not after its start), so
 * nothing is asked.
 *
 * Each bound the reservation supplies is sent as the server stored it, never
 * through a `Date` (issue #1970): a stored time can carry microseconds, which
 * a `Date` drops, and a start sent a fraction of a millisecond early would
 * meet a booking that ends exactly at it. The start is the stored one while
 * it is not before `now` to the millisecond (so it is not before `now` at
 * all), and `now` otherwise.
 */
export function editDevicesAvailabilityRequest(
  reservation: Pick<Reservation, "id" | "device_ids" | "start_time" | "end_time">,
  askIds: Iterable<string>,
  now: Date,
): AvailabilityRequest | null {
  const held = new Set(reservation.device_ids);
  const ids = [...new Set(askIds)].filter((id) => !held.has(id)).sort();
  const storedStart = Date.parse(reservation.start_time);
  if (Number.isNaN(storedStart)) return null;
  const fromStoredStart = storedStart >= now.getTime();
  const start = fromStoredStart ? storedStart : now.getTime();
  if (ids.length === 0 || !(Date.parse(reservation.end_time) > start)) return null;
  return {
    device_ids: ids,
    start_time: fromStoredStart ? reservation.start_time : now.toISOString(),
    end_time: reservation.end_time,
    exclude_reservation_id: reservation.id,
  };
}

/** The longest delay `setTimeout` keeps; a longer one fires at once. */
export const MAX_TIMER_DELAY_MS = 2 ** 31 - 1;

/**
 * When an Edit devices dialog must read the clock again (issue #1970): one
 * millisecond past the earliest `free_at` of a busy answer that is still
 * ahead of `now` and before the reservation's end, or null when there is
 * none. From a busy device's `free_at` to the window's end no holding window
 * exists (RES-AVAIL-2), so once the clock passes it the window that starts at
 * the new `now` finds the device free; the millisecond covers a `free_at` with
 * microseconds, which a `Date` reads a fraction early. A `free_at` at or after
 * the end (a lower bound included, which is always past the end) is never
 * passed inside the window, so it is not followed.
 */
export function nextAvailabilityRecheck(
  answers: readonly DeviceAvailability[],
  now: Date,
  endTime: string,
): number | null {
  const end = Date.parse(endTime);
  let next: number | null = null;
  for (const answer of answers) {
    if (answer.free || answer.free_at === null) continue;
    const freeAt = Date.parse(answer.free_at);
    if (!(freeAt < end)) continue;
    const at = freeAt + 1;
    if (at > now.getTime() && (next === null || at < next)) next = at;
  }
  return next;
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
    // The stored end as the server stored it, microseconds included (#1970).
    start_time: reservation.end_time,
    end_time: newEnd.toISOString(),
    exclude_reservation_id: reservation.id,
  };
}
