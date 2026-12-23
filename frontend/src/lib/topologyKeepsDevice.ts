import { UNKNOWN_DEVICE_LABEL } from "@/lib/canvasValues";
import { isListOf, isString, structuredDetail, type DeviceNameLookup } from "@/lib/errors";
import { isolated } from "@/lib/operatorText";
import { listed } from "@/lib/reservationRefusal";

/**
 * The toast text of a create (422) refused because the topology's stored canvas draws a
 * device the booking leaves out (`topology_device_not_member`, RES-TOPO-2, issue #2242),
 * or null for any other failure. The server reads the stored canvas, never the one on
 * screen, so in the editor this is a device taken off and not saved, or one another
 * person saved since. A name the lookup answers is operator text and goes through
 * `isolated`; without one the words stand, never an id.
 */
export function topologyKeepsDeviceOnCreateText(
  err: unknown,
  nameOf: DeviceNameLookup,
): string | null {
  const refusal = structuredDetail<{ device_ids: string[] }>(
    err,
    422,
    (d) =>
      d.error === "topology_device_not_member" &&
      isListOf(d.device_ids, isString) &&
      d.device_ids.length > 0,
  );
  if (refusal === null) return null;
  const count = refusal.device_ids.length;
  const one = count === 1;
  const lines = refusal.device_ids.map((id) => {
    const name = nameOf(id);
    return name === undefined ? UNKNOWN_DEVICE_LABEL : isolated(name);
  });
  return `${listed(
    `Reservation refused: the saved topology holds ${one ? "1 device" : `${count} devices`} this booking leaves out`,
    lines,
  )}\nBook ${one ? "it" : "them"} too, or take ${one ? "it" : "them"} off the topology and save it first.`;
}
