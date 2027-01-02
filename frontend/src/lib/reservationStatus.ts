import { isAdminRole } from "@/lib/roles";
import type { Reservation, ReservationStatus } from "@/types/reservation.types";

/**
 * Single source of truth for which reservation statuses the UI offers Cancel
 * and Release on. These must match the backend's own gate exactly: never
 * stricter, never looser (issue #841).
 *
 * Cancel: `cancel_reservation` (services/reservations/app/services/
 * reservation_service.py) no-ops on COMPLETED, CANCELLED, and FAILED
 * (returning the reservation unchanged) and otherwise transitions to
 * CANCELLED, so the backend accepts cancel on every non-terminal
 * status: PENDING, PENDING_PROVISION, ACTIVE. COMPLETED/CANCELLED/FAILED are
 * deliberately excluded here even though the backend tolerates them
 * idempotently (204 with no state change): there is nothing left to cancel
 * on a reservation that already ended.
 *
 * Release: `release_reservation` (same file) no-ops unless status is
 * ACTIVE, so only ACTIVE reservations may be released.
 */
export function canCancel(status: ReservationStatus): boolean {
  return status === "PENDING" || status === "PENDING_PROVISION" || status === "ACTIVE";
}

export function canRelease(status: ReservationStatus): boolean {
  return status === "ACTIVE";
}

/**
 * Whether the reservation holds its devices, the two statuses a dynamic instance
 * lives in. It mirrors `list_devices_held_by_user` (services/reservations/app/
 * routers/reservations.py), the read through which inventory shows the holder an
 * instance (INV-VIS-9): once the reservation ends, the instance is destroyed.
 */
export function holdsItsInstances(status: ReservationStatus): boolean {
  return status === "PENDING_PROVISION" || status === "ACTIVE";
}

/**
 * Whether the admin "Classify now" action can get a 200 or a 503 from
 * `POST /reservations/admin/purpose-review/{id}/classify` (issue #822). It
 * mirrors `trigger_purpose_classify` in services/reservations/app/routers/
 * purpose_review.py, which 409s `not_eligible` while
 * `purpose_classify_requested_at` is null and 409s `already_suggested` once
 * `purpose_suggestion` is set (a dismissed or accepted suggestion stays set,
 * so it also refuses). `purpose_classify_requested_at` is stamped at every
 * transition into COMPLETED, CANCELLED, or FAILED and by the admin backfill,
 * and the API does not expose it, so terminal status is the closest client
 * signal. The one gap is a reservation that went terminal before the stamp
 * existed and was never backfilled: the button shows and the backend answers
 * 409 `not_eligible`, which the caller handles. A confirmed
 * `purpose_category` changes nothing on the backend, so it is not read here.
 * The admin-role check stays with the caller (`isAdminRole`).
 */
export function canClassifyPurpose(
  reservation: Pick<Reservation, "status" | "purpose_suggestion">,
): boolean {
  const terminal =
    reservation.status === "COMPLETED" ||
    reservation.status === "CANCELLED" ||
    reservation.status === "FAILED";
  return terminal && !reservation.purpose_suggestion;
}

/**
 * Who may cancel or release, in one place (issue #843): the detail modal, the
 * per-row buttons on the Reservations page, and the bulk Cancel and Release all
 * ask here, and each rule matches the backend exactly, never stricter and never
 * looser. Both combine the status gate above with the backend's caller rule,
 * `actsOnReservationAs` below:
 *
 * Cancel: `cancel_reservation_by_id` (services/reservations/app/routers/
 * reservations.py) lets the owner OR an admin cancel any reservation (issue #340).
 *
 * Release: `release_reservation_early` (same file) lets the owner OR an admin
 * release any ACTIVE reservation (issue #2164); anyone else gets a 404.
 */
type Caller = { id: string; role?: string | null } | null | undefined;

/**
 * The ONE caller rule for changing a reservation (issue #2164): its owner, or an
 * admin or superadmin whoever owns it. It matches the backend's one loader,
 * `get_reservation_owned_or_admin` (services/reservations/app/services/
 * reservation_service.py), which the edit, release, cancel, fork, wiring, and
 * activity routes all load through; the purpose category PATCH applies the same
 * rule (`set_purpose_category`). Every "may this caller change or open this
 * reservation's edit surfaces" question on the page asks here and adds its own
 * status gate; nothing else compares `user.id` with `reservation.user_id` for an
 * edit. The long-running declaration (`canDeclareLongRunningAs`) and the AI
 * Assistant tab are the holder's own and stay owner only (RES-LONGRUN-1, AI-UI-8).
 */
export function actsOnReservationAs(
  reservation: Pick<Reservation, "user_id">,
  user: Caller,
): boolean {
  if (!user) return false;
  return user.id === reservation.user_id || isAdminRole(user.role);
}

export function canCancelAs(
  reservation: Pick<Reservation, "status" | "user_id">,
  user: Caller,
): boolean {
  return canCancel(reservation.status) && actsOnReservationAs(reservation, user);
}

export function canReleaseAs(
  reservation: Pick<Reservation, "status" | "user_id">,
  user: Caller,
): boolean {
  return canRelease(reservation.status) && actsOnReservationAs(reservation, user);
}

/**
 * Whether the caller may edit the reservation's devices, end time, and purpose
 * text (Edit Resources and the Schedule tab's Edit), matching `PATCH /{id}`
 * (`update_reservation`): the caller rule above, and only while it is PENDING or
 * ACTIVE (any other status is a 400), RES-PATCH-1 and RES-PATCH-2.
 */
export function canEditAs(
  reservation: Pick<Reservation, "status" | "user_id">,
  user: Caller,
): boolean {
  return (
    (reservation.status === "PENDING" || reservation.status === "ACTIVE") &&
    actsOnReservationAs(reservation, user)
  );
}

/**
 * Whether the devices this caller adds to the reservation are judged for its owner
 * (RES-PATCH-7, RES-FORK-4), so the page asks which ones the owner can see (issue
 * #2169): the caller may edit it (`canEditAs`) and does not own it, which leaves an
 * admin or superadmin. An owner who is an admin too is the server's to say.
 */
export function addsForAnotherOwnerAs(
  reservation: Pick<Reservation, "status" | "user_id">,
  user: Caller,
): boolean {
  return canEditAs(reservation, user) && user?.id !== reservation.user_id;
}

/**
 * Whether the dialog offers Edit topology, the live-edit editor on the
 * reservation's fork: the caller rule above, an ACTIVE reservation (the fork
 * routes that write answer 409 otherwise, RES-FORK-6), and something its fork draws.
 */
export function canEditForkAs(
  reservation: Pick<Reservation, "status" | "user_id" | "topology_id" | "dynamic_requests">,
  user: Caller,
): boolean {
  return (
    reservation.status === "ACTIVE" &&
    forkDrawsSomething(reservation) &&
    actsOnReservationAs(reservation, user)
  );
}

/**
 * Whether the reservation's fork has a drawing of its own to open (RES-FORK-19): the
 * topology it was booked from, or the instances its dynamic requests made, which the fork
 * draws also with no topology (RES-FORK-1).
 */
function forkDrawsSomething(
  reservation: Pick<Reservation, "topology_id" | "dynamic_requests">,
): boolean {
  return !!reservation.topology_id || (reservation.dynamic_requests?.length ?? 0) > 0;
}

/**
 * The address of the editor on a reservation's fork. The topology in it gives the editor
 * the name it shows; a reservation that names none has the address without one.
 */
export function forkEditorPath(reservation: Pick<Reservation, "id" | "topology_id">): string {
  return `/topology/${reservation.topology_id ?? "reservation"}?reservationId=${reservation.id}`;
}

/**
 * Whether the dialog offers View as-built, the same editor read only on the
 * frozen fork of an ended reservation (COMPLETED, CANCELLED, or FAILED) that had a
 * topology or dynamic requests. The fork read answers the owner or an admin (RES-FORK-4).
 */
export function canViewAsBuiltAs(
  reservation: Pick<Reservation, "status" | "user_id" | "topology_id" | "dynamic_requests">,
  user: Caller,
): boolean {
  const ended =
    reservation.status === "COMPLETED" ||
    reservation.status === "CANCELLED" ||
    reservation.status === "FAILED";
  return ended && forkDrawsSomething(reservation) && actsOnReservationAs(reservation, user);
}

/**
 * How the page reads one reservation by id for this caller (issue #2164), so an
 * admin's edit starts from the stored row as the owner's does. `GET
 * /reservations/{id}` answers only the owner, every role included (RES-VIEW-1,
 * RES-VIEW-2), and other services rely on that as an ownership check, so it is
 * not widened. `"owner"`: the by-id read alone. `"admin"`: the by-id read, and on
 * its 404 the admin lookup (`GET /reservations/?all=true` with the exact `id`
 * filter, `fetchAnyReservation` in `@/api/reservations`), which answers an admin
 * whoever owns the reservation; the topology editor, which knows only the id,
 * reads this way. `"admin-lookup"`: the admin lookup alone, for an admin or
 * superadmin whose `reservation` is known to be another user's (the detail
 * dialog), so no by-id read is sent that would answer 404. `null`: no read, since
 * none would answer this caller (signed out, or a regular user whose
 * `reservation` is known to be another user's).
 */
export type ReservationReadMode = "owner" | "admin" | "admin-lookup";

/**
 * The live-edit editor's red line, and its refused Commit's toast, when its read
 * of the reservation answers 404: only a regular user who does not own it gets
 * that, since an admin reads through the admin lookup (TOPO-UIFORK-11).
 */
export const NOT_OWNER_COMMIT_TEXT =
  "Only the reservation's owner or an admin can commit from this editor";

export function reservationReadAs(
  user: Caller,
  reservation?: Pick<Reservation, "user_id">,
): ReservationReadMode | null {
  if (!user) return null;
  if (isAdminRole(user.role)) {
    // Known to be another user's: straight to the admin lookup. Their own, or
    // not known (the editor): the by-id read first.
    return reservation && reservation.user_id !== user.id ? "admin-lookup" : "admin";
  }
  // A regular user's read answers only their own reservation: when the row is
  // known to be someone else's, nothing is asked. The editor, which knows only
  // the id, asks and shows the 404 it gets (TOPO-UIFORK-11).
  if (reservation && reservation.user_id !== user.id) return null;
  return "owner";
}

/**
 * Who may declare or clear a reservation's long-running test (issue #1943,
 * RES-LONGRUN-1, RES-LONGRUN-2), matching the backend exactly:
 * `declare_reservation_long_running` and `clear_reservation_long_running`
 * (services/reservations/app/routers/reservations.py) write only the caller's
 * own row (anyone else, an admin included, gets a 404), and only while it is
 * PENDING or ACTIVE (`LONG_RUNNING_STATUSES`; any other status is a 409).
 */
export function canDeclareLongRunningAs(
  reservation: Pick<Reservation, "status" | "user_id">,
  user: Caller,
): boolean {
  return (
    !!user &&
    user.id === reservation.user_id &&
    (reservation.status === "PENDING" || reservation.status === "ACTIVE")
  );
}
