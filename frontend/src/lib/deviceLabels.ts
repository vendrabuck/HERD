import { UNKNOWN_DEVICE_LABEL, UNNAMED_DEVICE_LABEL } from "@/lib/canvasValues";

/**
 * The fixed text a reservation screen shows in place of a device the viewer
 * may not see (issue #763 for a redacted path hop, issue #2075 for a
 * reservation's device the batch read did not return).
 */
export const HIDDEN_DEVICE_LABEL = "Hidden device";

/**
 * The words a reservation screen shows where a device's name belongs while the
 * read that names it is still out (issue #2141). Never the device's id.
 */
export const LOADING_NAME_LABEL = "Loading name";

/**
 * What the shared name source (`useDeviceNames`, issue #2141) knows of one
 * device: its name; that a read naming it is still out; that a read returned
 * the device with a name that is empty or only white space; that the batch
 * read, which applies the caller's visibility, answered without it; or that no
 * name could be had (the reads failed, or the id was not asked for).
 */
export type DeviceNameState =
  | { kind: "named"; name: string }
  | { kind: "pending" }
  | { kind: "unnamed" }
  | { kind: "withheld" }
  | { kind: "failed" };

/** A device's label on a reservation screen: the text, and whether it is the device's name. */
export interface DeviceLabel {
  text: string;
  named: boolean;
}

/**
 * How a reservation screen names a device (issues #2075 and #2141): its name
 * when a read has it; `Loading name` while a read naming it is out; `Unnamed
 * device` for a device a read returned with a name that is empty or only white
 * space; for a non-admin, `Hidden device` once the batch read answered without
 * it (a device they may not see, or one that no longer exists: the batch cannot
 * tell them apart); for an admin, whose reads hold every device that exists,
 * `Unknown device` then, as after a failed read. In those last cases the name
 * the reservation kept (`keptName`, issue #2150, RES-VIEW-10) stands in for the
 * words when there is one: the server answers it only for a reservation that
 * has ended, to its owner and admins. No part of the id is ever the text.
 */
export function reservationDeviceLabel(
  state: DeviceNameState,
  isAdmin: boolean,
  keptName?: string,
): DeviceLabel {
  const kept = usableName(keptName);
  if (kept !== undefined && (state.kind === "withheld" || state.kind === "failed")) {
    return { text: kept, named: true };
  }
  switch (state.kind) {
    case "named":
      return { text: state.name, named: true };
    case "pending":
      return { text: LOADING_NAME_LABEL, named: false };
    case "unnamed":
      return { text: UNNAMED_DEVICE_LABEL, named: false };
    case "withheld":
      return { text: isAdmin ? UNKNOWN_DEVICE_LABEL : HIDDEN_DEVICE_LABEL, named: false };
    case "failed":
      return { text: UNKNOWN_DEVICE_LABEL, named: false };
  }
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
export function usableName(name: string | null | undefined): string | undefined {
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

/**
 * A failed wiring row's reason as a person reads it (issue #2152): the pinned
 * reasons name the row's switch by its id (`L2 switch <id> not found`), which
 * the row's heading already names, so the id is left out.
 */
export function wiringErrorText(lastError: string, switchId: string): string {
  return lastError.split(` ${switchId}`).join("");
}
