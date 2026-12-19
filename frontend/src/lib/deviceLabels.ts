/**
 * The fixed text a reservation screen shows in place of a device the viewer
 * may not see (issue #763 for a redacted path hop, issue #2075 for a
 * reservation's device the batch read did not return).
 */
export const HIDDEN_DEVICE_LABEL = "Hidden device";

/**
 * How the reservation dialog names one of the reservation's devices
 * (issue #2075): its name when the names map or the batch read has it; for a
 * non-admin, `Hidden device` once the batch read has answered without it (the
 * batch applies the caller's visibility, so the device is one the caller may
 * not see, or no longer exists); otherwise the first 8 characters of its id,
 * while the batch read is out, when it failed, or for an admin, whose listing
 * already holds every device that exists.
 */
export function reservationDeviceLabel(
  id: string,
  names: ReadonlyMap<string, string>,
  answeredWithout: ReadonlySet<string>,
  isAdmin: boolean,
): string {
  const name = names.get(id);
  if (name) return name;
  if (!isAdmin && answeredWithout.has(id)) return HIDDEN_DEVICE_LABEL;
  return id.slice(0, 8);
}

/**
 * The fixed text the Wiring tab heads a row with when the switch's name cannot
 * be had (issue #2139): the server could not read it, or the switch is gone
 * from inventory. Never the switch's id.
 */
export const SWITCH_NAME_UNAVAILABLE_LABEL = "Switch name unavailable";

/** A wiring row's heading: the text, and whether it is the switch's name. */
export interface WiringSwitchLabel {
  text: string;
  named: boolean;
}

/**
 * A name that is empty or only white space is no name: it would head the row
 * with nothing. Any other name is returned exactly as given.
 */
function usableName(name: string | null | undefined): string | undefined {
  return name && name.trim() ? name : undefined;
}

/**
 * How the Wiring tab names the switch a row is on (issue #2139, WIRE-STATUS-13):
 * the `switch_name` the server put on the row; when that is null, absent, or
 * only white space, the name from the viewer's device-name map (an admin's holds
 * every device; a non-admin's holds no switch); otherwise `Switch name
 * unavailable`. A name is shown as given, never trimmed. An id, or part of one,
 * is never the text.
 */
export function wiringSwitchLabel(
  switchName: string | null | undefined,
  switchId: string,
  names: ReadonlyMap<string, string> | undefined,
): WiringSwitchLabel {
  const name = usableName(switchName) ?? usableName(names?.get(switchId));
  return name ? { text: name, named: true } : { text: SWITCH_NAME_UNAVAILABLE_LABEL, named: false };
}
