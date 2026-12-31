import { hasFields, isListOf, isString } from "@/lib/errors";
import type { Reservation, WiringRefusalPort } from "@/types/reservation.types";

/**
 * A reservation whose wiring cabling refused to set up when it started: it is
 * ACTIVE but unwired. The server answers `wiring_refusal` as null, or an
 * object with the reason, whether it retries, the held ports, and when it
 * refused; an older server leaves the field out. Every field rendered is
 * checked here (issue #1406): an object of any other shape still says wiring
 * was refused, without the details, and a reason this build does not know
 * reads as "other".
 */

const KNOWN_REASONS = ["port_claimed", "device_not_in_reservation", "topology_gone", "other"] as const;

export type WiringRefusalReason = (typeof KNOWN_REASONS)[number];

/** The details of a refusal whose every rendered field has its type. */
export interface WiringRefusalDetails {
  reason: WiringRefusalReason;
  ports: WiringRefusalPort[];
  /** Held ports on equipment in between, never named. */
  otherPorts: number;
}

/** A refusal to show. */
export interface ShownWiringRefusal {
  /** True only when the answer says, as a boolean, that the server retries. */
  retrying: boolean;
  /** When it was refused, in milliseconds since the epoch; NaN when not known. */
  refusedAt: number;
  /** Null when the answer is not of the shape this build reads. */
  details: WiringRefusalDetails | null;
}

/** At most this many held ports are named; the rest are counted. */
export const WIRING_REFUSAL_PORT_LIST_LIMIT = 5;

const isPort = (value: unknown) => hasFields(value, { device_id: isString, port: isString });
const isCount = (value: unknown) => Number.isSafeInteger(value) && (value as number) >= 0;

function ownField(record: object, key: string): unknown {
  return Object.prototype.hasOwnProperty.call(record, key)
    ? (record as Record<string, unknown>)[key]
    : undefined;
}

function knownReason(reason: string): WiringRefusalReason {
  return KNOWN_REASONS.find((known) => known === reason) ?? "other";
}

/**
 * The refusal a `wiring_refusal` value says, or null for none: null, a
 * missing field, and anything that is not a plain object say none.
 */
export function readWiringRefusal(value: unknown): ShownWiringRefusal | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const refusedAt = ownField(value, "refused_at");
  const shown: ShownWiringRefusal = {
    retrying: ownField(value, "retrying") === true,
    refusedAt: typeof refusedAt === "string" ? Date.parse(refusedAt) : Number.NaN,
    details: null,
  };
  const wellFormed = hasFields(value, {
    reason: isString,
    retrying: (retrying) => typeof retrying === "boolean",
    ports: (ports) => isListOf(ports, isPort),
    other_ports: isCount,
  });
  if (!wellFormed) return shown;
  const record = value as { reason: string; ports: WiringRefusalPort[]; other_ports: number };
  shown.details = {
    reason: knownReason(record.reason),
    ports: record.ports.map((p) => ({ device_id: p.device_id, port: p.port })),
    otherPorts: record.other_ports,
  };
  return shown;
}

/**
 * The refusal to show for a reservation, or null: only an ACTIVE reservation
 * can be unwired by one (an ended one's wiring is released anyway).
 */
export function shownWiringRefusal(
  reservation: Pick<Reservation, "status" | "wiring_refusal">,
): ShownWiringRefusal | null {
  if (reservation.status !== "ACTIVE") return null;
  return readWiringRefusal(reservation.wiring_refusal);
}

/** "a", "a and b", "a, b, and c". */
function joinList(items: string[]): string {
  if (items.length <= 2) return items.join(" and ");
  return `${items.slice(0, -1).join(", ")}, and ${items[items.length - 1]}`;
}

/**
 * The sentence naming the reservation's own held ports, or null when none is
 * listed. Each port's device is the text `deviceText` gives for its id: the
 * Wiring tab passes the shared name source's label (issue #2141), so a device
 * with no name to show reads as words, never as its id.
 */
export function heldPortsSentence(
  ports: WiringRefusalPort[],
  deviceText: (deviceId: string) => string,
): string | null {
  if (ports.length === 0) return null;
  const named = ports
    .slice(0, WIRING_REFUSAL_PORT_LIST_LIMIT)
    .map((p) => `${p.port} on ${deviceText(p.device_id)}`);
  const rest = ports.length - named.length;
  if (rest > 0) named.push(`${rest} more`);
  return ports.length === 1
    ? `Port ${named[0]} is in use by another active booking.`
    : `Ports ${joinList(named)} are in use by other active bookings.`;
}

/**
 * The sentence counting held ports the answer does not name, or null for
 * none. They are on equipment in between, past the server's bound, or on a
 * device since removed, so the sentence says none of where; after a sentence
 * naming ports it says "other".
 */
export function otherPortsSentence(otherPorts: number, afterNamed: boolean): string | null {
  if (otherPorts <= 0) return null;
  const other = afterNamed ? " other" : "";
  return otherPorts === 1
    ? `1${other} port this wiring needs is in use by another active booking.`
    : `${otherPorts}${other} ports this wiring needs are in use by other active bookings.`;
}

/** The sentences saying why wiring was refused. */
export function refusalCauseSentences(
  details: WiringRefusalDetails,
  deviceText: (deviceId: string) => string,
): string[] {
  if (details.reason === "device_not_in_reservation") {
    return ["The topology uses a device that is not in this reservation."];
  }
  if (details.reason === "topology_gone") {
    return ["The topology this reservation was booked from was deleted."];
  }
  if (details.reason === "other") {
    return ["The topology could not be wired as drawn."];
  }
  const sentences = [
    heldPortsSentence(details.ports, deviceText),
    otherPortsSentence(details.otherPorts, details.ports.length > 0),
  ].filter((s): s is string => s !== null);
  return sentences.length > 0
    ? sentences
    : ["A port this wiring needs is in use by another active booking."];
}

/**
 * What a refusal the server retries says next: that HERD keeps trying, what
 * happens once the held ports are free, and that the owner has nothing to do
 * (issue #2135). No promise of when. "Starts setting it up" because the
 * wiring is built after the refusal clears, and a row of it can still fail.
 */
export const WIRING_RETRYING_SENTENCES = [
  "HERD keeps trying in the background.",
  "When the ports this wiring needs are free, HERD starts setting it up by itself and this notice goes away.",
  "You have nothing to do.",
] as const;

/**
 * What happens next. While the server retries it says so. Otherwise the
 * Wiring tab reads the fork once each time it opens, which asks cabling to
 * create it from the reservation's current devices (a create that succeeds
 * clears the refusal, and the sweep's wiring heal then wires it): so a missing
 * device added with Edit Resources is recovered by opening the tab again. So is a
 * corrected topology, for a reservation that stored no version of it (one that
 * was scheduled, or named no revision). One that stored a version asks for the
 * drawing it booked, which no save changes, so there the notice stays and only a
 * new booking helps (RES-TOPO-9). The answer does not say which it is, so the
 * sentences name both, the one that keeps the reservation first. A deleted
 * topology leaves only a new booking.
 */
export function refusalNextSentences(refusal: ShownWiringRefusal): string[] {
  if (refusal.retrying) return [...WIRING_RETRYING_SENTENCES];
  const reason = refusal.details?.reason;
  const recovery =
    reason === "device_not_in_reservation"
      ? [
          "To fix it, add the missing device with Edit Resources, then open this reservation's Wiring tab again.",
          "Or release this reservation and book again with every device the topology uses.",
        ]
      : reason === "other"
        ? [
            "To fix it, correct the topology and save it, then open this reservation's Wiring tab again.",
            "If this notice stays, release this reservation and book again.",
          ]
        : reason === "topology_gone"
          ? ["Release this reservation and book again from another topology."]
          : ["To try again, release this reservation and book again."];
  return ["HERD does not keep trying by itself.", ...recovery];
}

export const WIRING_REFUSED_TEXT = "Wiring was not set up.";
export const WIRING_REFUSED_SHORT_TEXT = "Wiring was not set up for this reservation.";
export const EDIT_TOPOLOGY_REFUSED_TEXT = "Edit topology opens once wiring is set up.";
