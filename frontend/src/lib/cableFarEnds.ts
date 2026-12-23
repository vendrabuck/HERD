import { reservationDeviceLabel } from "@/lib/deviceLabels";
import { resolvedDeviceLabel, type NameLabel } from "@/lib/nameLabels";
import type { ListedConnection } from "@/types/connection.types";

/** The device and port at the other end of one of a device's cables. */
export interface CableFarEnd {
  connectionId: string;
  deviceId: string;
  portName: string;
  label: NameLabel;
  /** The viewer may read that device, so its page opens for them. */
  readable: boolean;
}

/**
 * A far end with no name that the viewer may not read is hidden from them, in
 * the words a hidden device has elsewhere (cabling names it only from a device
 * under test the viewer may read, TOPO-CONN-15). With no name and readable, the
 * name could not be read.
 */
const farEndLabel = (name: string | null, readable: boolean): NameLabel =>
  name === null && readable === false
    ? reservationDeviceLabel({ kind: "withheld" }, false)
    : resolvedDeviceLabel(name);

/**
 * The far ends of a device's cables by the device's own port name, for every
 * table that says what a port is connected to (issue #2154). The name and
 * whether the viewer may read the device come with the cable (TOPO-CONN-15), so
 * nothing else is asked. A port with two cables keeps both, and a cable between
 * two ports of the device shows on both.
 */
export function cableFarEndsByPort(
  connections: readonly ListedConnection[] | undefined,
  deviceId: string,
): Map<string, CableFarEnd[]> {
  const byPort = new Map<string, CableFarEnd[]>();
  const add = (port: string, end: CableFarEnd) => byPort.set(port, [...(byPort.get(port) ?? []), end]);
  for (const c of connections ?? []) {
    if (c.device_a_id === deviceId) {
      add(c.port_a, {
        connectionId: c.id,
        deviceId: c.device_b_id,
        portName: c.port_b,
        label: farEndLabel(c.device_b_name, c.device_b_visible),
        readable: c.device_b_visible,
      });
    }
    if (c.device_b_id === deviceId) {
      add(c.port_b, {
        connectionId: c.id,
        deviceId: c.device_a_id,
        portName: c.port_a,
        label: farEndLabel(c.device_a_name, c.device_a_visible),
        readable: c.device_a_visible,
      });
    }
  }
  return byPort;
}
