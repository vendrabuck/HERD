import { mayHaveBeenCreated } from "@/api/oneTimeSecret";
import {
  errorDetail,
  hasFields,
  isListOf,
  isString,
  isStringList,
  responseStatus,
  structuredDetail,
} from "@/lib/errors";
import { isolated } from "@/lib/operatorText";
import type { Connection, ConnectionSharing } from "@/types/connection.types";

/**
 * The words of the Connections page's sharing change (ADR 0019 phase 1,
 * BB-SHARE-3; cabling's rules are TOPO-SHARE-3 to TOPO-SHARE-13). Every
 * refusal cabling gives is turned into a sentence that names devices, ports,
 * and reservations by what the admin knows them as, and says what to do next.
 * No text here carries an HTTP status or an id where a name is known; an id
 * is shortened to its first 8 characters only when no name could be read.
 */

/** Looks up a device's name; the page's own lookup, which falls back to a short id. */
export type NameOf = (id: string) => string;

/** At most this many reservations or wiring rows are named; the rest are counted. */
export const SHARING_LIST_LIMIT = 5;

/** The most cables a chain may hold (cabling's SHARING_CHAIN_MAX_CABLES). */
export const SHARING_CHAIN_MAX_CABLES = 100;

/** What sharing means, said on the confirmation to share. */
export const SHARE_MEANING =
  "Any number of reservations may use this chain at once. HERD stops changing the VLANs of its ports.";

/** What making a chain exclusive again means, said on its confirmation. */
export const EXCLUSIVE_MEANING =
  "Only one reservation at a time may use this chain again. Its ports stop showing as backbone in the wiring dialog.";

export const CHAIN_CHANGED_TEXT =
  "The chain changed since it was shown. It has been read again: check it and confirm again.";

export const CHANGE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the change may have been made. Check the list before trying again.";

export const CANNOT_CHECK_FALLBACK =
  "HERD could not check the chain just now; nothing was changed. Try again.";

export const CONNECTION_GONE_TEXT =
  "This connection no longer exists. The list has been read again.";

export const SHARED_CHAIN_DELETE_TEXT =
  "This cable is part of a shared chain of more than one cable. Make the chain exclusive first, then delete the cable.";

export const DELETE_SHARING_CHANGED_TEXT =
  "The cable's sharing changed while it was being deleted, so nothing was deleted. Check the list and try again.";

export const JOINS_SHARED_CHAIN_TEXT =
  "This cable would join a shared chain through a device with no driver. Make that chain exclusive first, then create the cable.";

/** One wiring row execution has not released (TOPO-SHARE-4). */
export interface HeldPort {
  device_id: string;
  port: string;
  layer: string;
  reservation_id: string;
}

/** The refusals a sharing change or a chain read can carry, read from the answer. */
export type SharingRefusal =
  | { kind: "too_long" }
  | { kind: "layer1"; deviceIds: string[] }
  | { kind: "not_switch_to_switch"; deviceIds: string[] }
  | { kind: "ports_wired"; held: HeldPort[] }
  | { kind: "ports_claimed"; reservationIds: string[] }
  | { kind: "in_use"; reservationIds: string[] }
  | { kind: "chain_changed" };

const isHeld = (value: unknown) =>
  hasFields(value, {
    device_id: isString,
    port: isString,
    layer: isString,
    reservation_id: isString,
  });

/**
 * The refusal a 422 body names (the `refusal` of a chain read, or the detail
 * of a refused change), or null for any other shape.
 */
export function readShareabilityRefusal(body: unknown): SharingRefusal | null {
  if (!body || typeof body !== "object" || Array.isArray(body)) return null;
  const record = body as Record<string, unknown>;
  if (record.error === "sharing_chain_too_long") return { kind: "too_long" };
  const ids = isStringList(record.device_ids) ? (record.device_ids as string[]) : [];
  if (record.error === "sharing_layer1_channel") return { kind: "layer1", deviceIds: ids };
  if (record.error === "sharing_not_switch_to_switch") {
    return { kind: "not_switch_to_switch", deviceIds: ids };
  }
  return null;
}

/** The structured refusal of a failed sharing change, or null when it carries none. */
export function readSharingRefusal(err: unknown): SharingRefusal | null {
  const status = responseStatus(err);
  if (status === 422) {
    const body = structuredDetail<Record<string, unknown>>(err, 422, () => true);
    return readShareabilityRefusal(body);
  }
  if (status !== 409) return null;
  const detail = structuredDetail<Record<string, unknown>>(err, 409, () => true);
  if (!detail) return null;
  switch (detail.error) {
    case "sharing_ports_wired":
      return {
        kind: "ports_wired",
        held: isListOf(detail.held, isHeld) ? (detail.held as HeldPort[]) : [],
      };
    case "sharing_ports_claimed":
      return {
        kind: "ports_claimed",
        reservationIds: isStringList(detail.reservation_ids)
          ? (detail.reservation_ids as string[])
          : [],
      };
    case "shared_link_in_use":
      return {
        kind: "in_use",
        reservationIds: isStringList(detail.reservation_ids)
          ? (detail.reservation_ids as string[])
          : [],
      };
    case "sharing_chain_differs":
    case "sharing_chain_changed":
      return { kind: "chain_changed" };
    default:
      return null;
  }
}

/** "a, b, and c", or the first SHARING_LIST_LIMIT and "and N more". */
export function listText(items: string[]): string {
  const shown = items.slice(0, SHARING_LIST_LIMIT);
  const rest = items.length - shown.length;
  if (rest > 0) return shown.join(", ") + ", and " + rest + " more";
  if (shown.length <= 1) return shown.join("");
  if (shown.length === 2) return shown[0] + " and " + shown[1];
  return shown.slice(0, -1).join(", ") + ", and " + shown[shown.length - 1];
}

function devicesText(ids: string[], nameOf: NameOf): string {
  return listText(ids.map((id) => isolated(nameOf(id))));
}

function reservationsText(ids: string[], reservationOf: NameOf): string {
  return listText(ids.map((id) => reservationOf(id)));
}

/**
 * The sentence for one refusal. `reservationOf` names a reservation (see
 * `reservationLabel`).
 */
export function sharingRefusalText(
  refusal: SharingRefusal,
  nameOf: NameOf,
  reservationOf: NameOf,
): string {
  switch (refusal.kind) {
    case "too_long":
      return `This chain holds more than ${SHARING_CHAIN_MAX_CABLES} cables, so its sharing cannot be changed.`;
    case "layer1":
      return (
        "This chain cannot be shared: it ends at the Layer 1 switch " +
        devicesText(refusal.deviceIds, nameOf) +
        ", and a Layer 1 channel is never shared."
      );
    case "not_switch_to_switch":
      return (
        "This chain cannot be shared. Only a chain of cables between two different Layer 2 " +
        "switches, through devices with no driver such as patch panels, can be shared; this one ends at " +
        devicesText(refusal.deviceIds, nameOf) +
        "."
      );
    case "ports_wired": {
      if (refusal.held.length === 0) {
        return "A reservation's wiring on a port of this chain is not released yet. Share the chain once that wiring is released.";
      }
      const rows = refusal.held.map(
        (h) =>
          `${isolated(nameOf(h.device_id))} ${isolated(h.port)} (${h.layer}) for ${reservationOf(h.reservation_id)}`,
      );
      return (
        "Wiring on this chain is not released yet: " +
        listText(rows) +
        ". Share the chain once that wiring is released."
      );
    }
    case "ports_claimed":
      return (
        "Active reservations wire a port of this chain: " +
        reservationsText(refusal.reservationIds, reservationOf) +
        ". Share the chain once they end."
      );
    case "in_use":
      return (
        "More than one active reservation uses this shared chain: " +
        reservationsText(refusal.reservationIds, reservationOf) +
        ". Make it exclusive once at most one of them uses it."
      );
    case "chain_changed":
      return CHAIN_CHANGED_TEXT;
  }
}

/**
 * The reservation ids a refusal shows by name, for the lookup that names them:
 * only those of the first SHARING_LIST_LIMIT reservations or wiring rows, the
 * ones `listText` shows; the rest are only counted, so they are never read.
 */
export function refusalReservationIds(refusal: SharingRefusal | null): string[] {
  if (!refusal) return [];
  if (refusal.kind === "ports_claimed" || refusal.kind === "in_use") {
    return refusal.reservationIds.slice(0, SHARING_LIST_LIMIT);
  }
  if (refusal.kind === "ports_wired") {
    return [...new Set(refusal.held.slice(0, SHARING_LIST_LIMIT).map((h) => h.reservation_id))];
  }
  return [];
}

/**
 * The text of a failed sharing change. A structured refusal gets its
 * sentence; a 404 says the connection is gone; a 503 is the server's own
 * sentence (cabling's say nothing was changed and to retry) or
 * CANNOT_CHECK_FALLBACK; a failure that may have taken effect (no answer, an
 * unreadable one, a 500, a 502, a 504) says so; anything else is the server's
 * text or the fallback.
 */
export function sharingChangeErrorText(
  err: unknown,
  nameOf: NameOf,
  reservationOf: NameOf,
): string {
  const refusal = readSharingRefusal(err);
  if (refusal) return sharingRefusalText(refusal, nameOf, reservationOf);
  const status = responseStatus(err);
  if (status === 404) return CONNECTION_GONE_TEXT;
  if (status === 503) return errorDetail(err, CANNOT_CHECK_FALLBACK);
  if (mayHaveBeenCreated(err)) return CHANGE_ANSWER_LOST_TEXT;
  return errorDetail(err, "The change was refused; nothing was changed.");
}

/** The text of a failed chain read: gone, or the server's sentence, or the fallback. */
export function chainReadErrorText(err: unknown): string {
  if (responseStatus(err) === 404) return CONNECTION_GONE_TEXT;
  return errorDetail(err, "HERD could not read the chain just now. Try again.");
}

/** The refusal text of a connection delete (TOPO-SHARE-13), else the server's text or the fallback. */
export function deleteConnectionRefusalText(err: unknown): string {
  if (structuredDetail(err, 409, (d) => d.error === "shared_chain_delete")) {
    return SHARED_CHAIN_DELETE_TEXT;
  }
  if (structuredDetail(err, 409, (d) => d.error === "sharing_chain_changed")) {
    return DELETE_SHARING_CHANGED_TEXT;
  }
  return errorDetail(err, "Failed to delete connection");
}

/** The text of a refused single create (TOPO-SHARE-12), else the server's text or the fallback. */
export function createConnectionErrorText(err: unknown): string {
  if (structuredDetail(err, 409, (d) => d.error === "sharing_chain_joined")) {
    return JOINS_SHARED_CHAIN_TEXT;
  }
  if (structuredDetail(err, 409, (d) => d.error === "sharing_chain_changed")) {
    return "The cabling at this cable's ends changed while it was being created, so nothing was created. Try again.";
  }
  return errorDetail(err, "Failed to create connection");
}

/** The first characters of a reservation's id, as the Reservations list shows it. */
function shortReservationId(id: string): string {
  return id.slice(0, 8);
}

/**
 * A reservation as an admin knows it: its purpose and its owner, either one
 * alone when the other is blank, and its short id when both are blank or it
 * could not be read.
 */
export function reservationLabel(
  reservation: { purpose: string | null; owner_name: string } | undefined,
  id: string,
): string {
  const shortId = "reservation " + shortReservationId(id);
  if (!reservation) return shortId;
  const owner = reservation.owner_name?.trim();
  const purpose = reservation.purpose?.trim();
  if (purpose && owner) return `${isolated(purpose)} (${isolated(owner)})`;
  if (purpose) return isolated(purpose);
  if (owner) return `a reservation of ${isolated(owner)}`;
  return shortId;
}

/** What a reader is told of a reservation they may not see. */
export const HIDDEN_RESERVATION_TEXT = "another user's reservation";

/** One reservation in a refusal's answer; one the reader may not see has only its status. */
export interface RefusedByReservation {
  id?: unknown;
  purpose?: unknown;
  owner_name?: unknown;
}

/** The purpose and owner a refusal sent for a reservation, each blank unless it is text. */
export function sentReservationName(reservation: RefusedByReservation): {
  purpose: string;
  owner_name: string;
} {
  const text = (value: unknown) => (typeof value === "string" ? value.trim() : "");
  return { purpose: text(reservation.purpose), owner_name: text(reservation.owner_name) };
}

/**
 * A reservation a refused restore lists (issue #2153): `reservationLabel` where
 * the server sent its purpose or its owner, with the short id after it for an
 * admin, so two bookings of the same purpose and owner can be told apart. With
 * neither, an admin reads the short id alone, and anyone else, or anyone for an
 * entry with no id, `HIDDEN_RESERVATION_TEXT`.
 */
export function refusedByReservationLabel(reservation: RefusedByReservation, isAdmin: boolean): string {
  const name = sentReservationName(reservation);
  const named = Boolean(name.purpose || name.owner_name);
  const id = typeof reservation.id === "string" ? reservation.id : "";
  if (!named && !(isAdmin && id)) return HIDDEN_RESERVATION_TEXT;
  const label = reservationLabel(name, id);
  return named && isAdmin && id ? `${label} ${shortReservationId(id)}` : label;
}

/** One cable of a chain, oriented along the walk: from one device and port to the next. */
export interface ChainStep {
  id: string;
  fromDevice: string;
  fromPort: string;
  toDevice: string;
  toPort: string;
}

/**
 * The chain's cables in walking order, for the confirmation: from the first
 * end device, each next cable is the one with the smallest id that touches
 * the device reached, and a cable a walk does not reach (a branch at a panel)
 * follows in id order. Each cable appears once. A chain of one cable is shown
 * as the cable's own A to B, the way its row on the page shows it.
 */
export function orderChain(cables: Connection[], endDeviceIds: string[]): ChainStep[] {
  if (cables.length === 1) {
    const [cable] = cables;
    return [
      {
        id: cable.id,
        fromDevice: cable.device_a_id,
        fromPort: cable.port_a,
        toDevice: cable.device_b_id,
        toPort: cable.port_b,
      },
    ];
  }
  const left = [...cables].sort((a, b) => (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const steps: ChainStep[] = [];
  let at: string | undefined = endDeviceIds[0] ?? left[0]?.device_a_id;
  while (left.length > 0) {
    let index = left.findIndex((c) => c.device_a_id === at || c.device_b_id === at);
    if (index < 0) index = 0;
    const cable = left.splice(index, 1)[0];
    const forward = cable.device_a_id === at || cable.device_b_id !== at;
    steps.push(
      forward
        ? {
            id: cable.id,
            fromDevice: cable.device_a_id,
            fromPort: cable.port_a,
            toDevice: cable.device_b_id,
            toPort: cable.port_b,
          }
        : {
            id: cable.id,
            fromDevice: cable.device_b_id,
            fromPort: cable.port_b,
            toDevice: cable.device_a_id,
            toPort: cable.port_a,
          },
    );
    at = steps[steps.length - 1].toDevice;
  }
  return steps;
}

/** The label of the row action that changes a cable's chain to the other value. */
export function sharingActionLabel(sharing: ConnectionSharing | undefined): string {
  return sharing === "shared" ? "Make exclusive" : "Share";
}
