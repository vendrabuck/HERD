import {
  LOADING_NAME_LABEL,
  reservationDeviceLabel,
  usableName,
  type DeviceLabel,
} from "@/lib/deviceLabels";
import { isolated } from "@/lib/operatorText";
import {
  TOPOLOGY_NAME_UNAVAILABLE,
  topologyNameText,
  type TopologyNamesRead,
} from "@/lib/topologyNames";
import {
  UNKNOWN_DEVICE_LABEL,
  UNKNOWN_TEMPLATE_LABEL,
  UNNAMED_DEVICE_LABEL,
} from "@/lib/canvasValues";

// Issue #2152: the fixed words the admin pages, and any other screen that
// looks an id up in a list, show where a name cannot be had. One helper per
// kind of thing; no part of an id is ever the text (`Deleted secret <8
// characters>` is words with a reference beside them). A screen draws the
// result with `NameOrWords`, which keeps the id in the words' tooltip.
// Devices keep their own words in `deviceLabels.ts`, topologies in
// `topologyNames.ts`.

/** A group (user group or device group) the list no longer holds. */
export const DELETED_GROUP_LABEL = "Deleted group";
/** A group whose list could not be read, so whether it exists is not known. */
export const UNKNOWN_GROUP_LABEL = "Unknown group";
export const UNKNOWN_USER_LABEL = "Unknown user";
/** The account behind an API token. */
export const UNKNOWN_ACCOUNT_LABEL = "Unknown account";
/** A secret whose list could not be read; one the list no longer holds is `deletedSecretText`. */
export const UNKNOWN_SECRET_LABEL = "Unknown secret";
/**
 * Where a report groups devices by template (issue #2229): the devices inventory
 * no longer has, whose template went with them; a device inventory answers with
 * no template; and one whose template's name is blank.
 */
export const DELETED_DEVICES_LABEL = "Deleted devices";
export const NO_TEMPLATE_LABEL = "No template";
export const UNNAMED_TEMPLATE_LABEL = "Unnamed template";
/** What a viewer who is not an admin reads for a template the list does not give them. */
export const HIDDEN_TEMPLATE_LABEL = "Hidden template";
/** Any of the things above that a read returned with a blank name. */
export const UNNAMED_LABEL = "Unnamed";
export const UNKNOWN_RESERVATION_LABEL = "Unknown reservation";
/** A reservation with neither a purpose nor an owner's name. */
export const UNNAMED_RESERVATION_LABEL = "Unnamed reservation";

/** A reservation's owner whose name is blank, where a sentence starts with them. */
export const NAMELESS_OWNER_LABEL = "The owner";

/** The text that stands for a thing, and whether it is the thing's name. */
export type NameLabel = DeviceLabel;

/** What a page knows of the name behind an id it looks up. */
export type NameState =
  | { kind: "named"; name: string }
  | { kind: "unnamed" }
  | { kind: "pending" }
  | { kind: "missing" }
  | { kind: "failed" };

/** The part of a list query the helpers read. */
export interface ListRead<T> {
  data?: readonly T[];
  isError: boolean;
}

/**
 * What a whole list says of one id: its name; that the list is still out; that
 * the list arrived without it; or that the list could not be read (it failed,
 * or arrived in a shape that is not a list). A list that already arrived wins
 * over a later failed refetch, as `loadState` decides for a page.
 */
export function listedName<T extends { id: string }>(
  id: string,
  list: ListRead<T>,
  nameOf: (entry: T) => string | null | undefined,
): NameState {
  if (list.data === undefined) return { kind: list.isError ? "failed" : "pending" };
  if (!Array.isArray(list.data)) return { kind: "failed" };
  const entry = (list.data as readonly T[]).find((e) => e.id === id);
  if (!entry) return { kind: "missing" };
  const name = usableName(nameOf(entry));
  return name === undefined ? { kind: "unnamed" } : { kind: "named", name };
}

function label(state: NameState, words: { missing: string; failed: string; unnamed?: string }): NameLabel {
  switch (state.kind) {
    case "named":
      return { text: state.name, named: true };
    case "unnamed":
      return { text: words.unnamed ?? UNNAMED_LABEL, named: false };
    case "pending":
      return { text: LOADING_NAME_LABEL, named: false };
    case "missing":
      return { text: words.missing, named: false };
    case "failed":
      return { text: words.failed, named: false };
  }
}

/** A user group or a device group, from the list of all of them. */
export function groupLabel(id: string, groups: ListRead<{ id: string; name: string }>): NameLabel {
  return label(listedName(id, groups, (g) => g.name), {
    missing: DELETED_GROUP_LABEL,
    failed: UNKNOWN_GROUP_LABEL,
  });
}

/**
 * A user group the server named itself: inventory answers a null name only for
 * a group auth's whole list no longer holds, and fails the read when it could
 * not read that list.
 */
export function resolvedGroupLabel(name: string | null | undefined): NameLabel {
  return label(resolvedName(name), { missing: DELETED_GROUP_LABEL, failed: UNKNOWN_GROUP_LABEL });
}

/**
 * A device the server named itself: a null name is a device inventory no longer
 * has or, on a cable (TOPO-CONN-15), one whose name could not be read.
 */
export function resolvedDeviceLabel(name: string | null | undefined): NameLabel {
  return label(resolvedName(name), {
    missing: UNKNOWN_DEVICE_LABEL,
    failed: UNKNOWN_DEVICE_LABEL,
    unnamed: UNNAMED_DEVICE_LABEL,
  });
}

/** The state of a name the server resolved: null (or absent) means there is no such thing now. */
function resolvedName(name: string | null | undefined): NameState {
  if (name === null || name === undefined) return { kind: "missing" };
  return usableName(name) === undefined ? { kind: "unnamed" } : { kind: "named", name };
}

type Users = ListRead<{ id: string; username: string }>;

export function userLabel(id: string, users: Users): NameLabel {
  return label(listedName(id, users, (u) => u.username), {
    missing: UNKNOWN_USER_LABEL,
    failed: UNKNOWN_USER_LABEL,
  });
}

/**
 * A reservation's owner inside a sentence, from the name the reservation holds
 * (issue #2169): the name, or the fixed words, in lower case unless the
 * sentence starts with them. The sentence places it (a `<bdi>` in JSX,
 * `isolated` in a string), not `NameOrWords`, whose tooltip carries an id.
 */
export function ownerLabel(ownerName: string | null | undefined, startsSentence: boolean): NameLabel {
  const name = usableName(ownerName);
  if (name !== undefined) return { text: name, named: true };
  const words = startsSentence ? NAMELESS_OWNER_LABEL : NAMELESS_OWNER_LABEL.toLowerCase();
  return { text: words, named: false };
}

/** The account an API token acts as. */
export function accountLabel(id: string, users: Users): NameLabel {
  return label(listedName(id, users, (u) => u.username), {
    missing: UNKNOWN_ACCOUNT_LABEL,
    failed: UNKNOWN_ACCOUNT_LABEL,
  });
}

/** A secret the list no longer holds (issue #456): the words, with the short id as a reference. */
export function deletedSecretText(id: string): string {
  return `Deleted secret ${id.slice(0, 8)}`;
}

export function secretLabel(id: string, secrets: ListRead<{ id: string; name: string }>): NameLabel {
  return label(listedName(id, secrets, (s) => s.name), {
    missing: deletedSecretText(id),
    failed: UNKNOWN_SECRET_LABEL,
  });
}

/**
 * A template. An admin's list holds every template, so one it lacks is
 * unknown; anyone else cannot tell a deleted template from one they may not
 * see, and reads `Hidden template` for both.
 */
export function templateLabel(
  id: string,
  templates: ListRead<{ id: string; name: string }>,
  isAdmin: boolean,
): NameLabel {
  return label(listedName(id, templates, (t) => t.name), {
    missing: isAdmin ? UNKNOWN_TEMPLATE_LABEL : HIDDEN_TEMPLATE_LABEL,
    failed: UNKNOWN_TEMPLATE_LABEL,
  });
}

/**
 * The template of a device in an answer that holds every device that exists
 * (an admin's batch read): `device` is undefined for one the answer left out.
 * Call it only with an answer: a read that is out or failed is not a label.
 */
export function deviceTemplateLabel(
  device: { template_name: string | null } | undefined,
): NameLabel {
  if (!device) return { text: DELETED_DEVICES_LABEL, named: false };
  if (device.template_name === null) return { text: NO_TEMPLATE_LABEL, named: false };
  const name = usableName(device.template_name);
  return name === undefined
    ? { text: UNNAMED_TEMPLATE_LABEL, named: false }
    : { text: name, named: true };
}

/** A reservation's purpose and owner, either one alone when the other is blank; null when both are. */
export function reservationNameText(reservation: {
  purpose: string | null;
  owner_name: string;
}): string | null {
  const owner = reservation.owner_name?.trim();
  const purpose = reservation.purpose?.trim();
  if (purpose && owner) return `${isolated(purpose)} (${isolated(owner)})`;
  if (purpose) return isolated(purpose);
  if (owner) return `a reservation of ${isolated(owner)}`;
  return null;
}

/**
 * A reservation an admin looked up by id: its purpose and owner
 * (`reservationNameText`); words when it has neither, when no reservation has
 * the id, and when the read failed.
 */
export function adminReservationLabel(
  id: string,
  read: {
    data?: ReadonlyMap<string, { purpose: string | null; owner_name: string }>;
    isError: boolean;
  },
): NameLabel {
  const words = {
    missing: UNKNOWN_RESERVATION_LABEL,
    failed: UNKNOWN_RESERVATION_LABEL,
    unnamed: UNNAMED_RESERVATION_LABEL,
  };
  if (read.data === undefined) return label({ kind: read.isError ? "failed" : "pending" }, words);
  const reservation = read.data.get(id);
  if (!reservation) return label({ kind: "missing" }, words);
  const name = reservationNameText(reservation);
  return label(name === null ? { kind: "unnamed" } : { kind: "named", name }, words);
}

/** A topology looked up by id, in the words the Reservations list uses (`topologyNameText`). */
export function topologyLabel(id: string, read: TopologyNamesRead): NameLabel {
  const text = topologyNameText(id, read);
  if (text === null) return { text: TOPOLOGY_NAME_UNAVAILABLE, named: false };
  return "name" in text ? { text: text.name, named: true } : { text: text.words, named: false };
}

/**
 * A device on an admin page that holds the listing of every device
 * (`useAllDeviceNames`): the words of `reservationDeviceLabel` for an admin.
 */
export function listedDeviceLabel(
  id: string,
  names: { data?: ReadonlyMap<string, string>; isError: boolean },
): NameLabel {
  if (names.data === undefined) {
    return reservationDeviceLabel({ kind: names.isError ? "failed" : "pending" }, true);
  }
  if (!names.data.has(id)) return reservationDeviceLabel({ kind: "withheld" }, true);
  const name = usableName(names.data.get(id));
  return reservationDeviceLabel(name === undefined ? { kind: "unnamed" } : { kind: "named", name }, true);
}
