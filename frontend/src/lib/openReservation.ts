import type { Reservation } from "@/types/reservation.types";

/**
 * Opening one reservation's detail dialog on the Reservations page from
 * another page (the topology editor's "Reservation created" toast, Open
 * reservation). The detail is a dialog, not a route (issue #1317), so the
 * reservation rides in the navigation's history state; the page opens it once
 * and then replaces the history entry without it, so a reload or a return to
 * the entry does not open it again. The dialog reads the reservation again by
 * id (issue #1331), so the object only has to be the server's answer.
 */

export const RESERVATIONS_PATH = "/reservations";

/** The navigation state that asks the Reservations page to open `reservation`. */
export function openReservationState(reservation: Reservation): { openReservation: Reservation } {
  return { openReservation: reservation };
}

/**
 * The reservation a navigation's state asks the page to open, or null. Any
 * state that does not hold an object with a string id and a device id list
 * (another page's state, a hand-edited history entry) opens nothing.
 */
export function reservationToOpen(state: unknown): Reservation | null {
  if (typeof state !== "object" || state === null) return null;
  const candidate = (state as { openReservation?: unknown }).openReservation;
  if (typeof candidate !== "object" || candidate === null) return null;
  const { id, device_ids } = candidate as { id?: unknown; device_ids?: unknown };
  if (typeof id !== "string" || id === "" || !Array.isArray(device_ids)) return null;
  return candidate as Reservation;
}

/** The topology editor's toast after a booking, and its action's label. */
export const RESERVATION_CREATED_TEXT = "Reservation created";
export const OPEN_RESERVATION_LABEL = "Open reservation";
/** The toast's fixed id: a later create replaces the earlier toast, never stacks. */
export const RESERVATION_CREATED_TOAST_ID = "reservation-created";
