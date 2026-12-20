import type { Node } from "@xyflow/react";
import type { ForkSkippedConstrainedEdge } from "@/types/reservation.types";
import type { CanvasNodeData } from "@/types/topology.types";
import { ownValue } from "@/lib/ownValue";
import { isolated } from "@/lib/operatorText";
import { isDeviceShapedNode } from "@/lib/canvasNodes";
import {
  UNKNOWN_DEVICE_LABEL,
  UNNAMED_DEVICE_LABEL,
  canvasRecord,
  canvasText,
} from "@/lib/canvasValues";

// Display helpers for the fork save result toast (ForkSaveResultToast).

/**
 * How the toast names one device (issue #2140): `{ name }` for a label the map
 * holds, or `{ words }` when it holds none (`Unknown device`) or an empty one
 * (`Unnamed device`). A device's id is never shown in a name's place. The
 * name is operator text, so the caller isolates it; the words are not.
 */
export type ForkDeviceText = { name: string } | { words: string };

export function forkDeviceText(
  deviceId: string,
  deviceLabels: Record<string, string> = {},
): ForkDeviceText {
  const label = ownValue(deviceLabels, deviceId);
  if (typeof label !== "string") return { words: UNKNOWN_DEVICE_LABEL };
  if (label === "") return { words: UNNAMED_DEVICE_LABEL };
  return { name: label };
}

/** A device as plain text: its name through `isolated`, or the words as they are. */
function deviceText(deviceId: string, deviceLabels: Record<string, string>): string {
  const text = forkDeviceText(deviceId, deviceLabels);
  return "name" in text ? isolated(text.name) : text.words;
}

// One line the save could not wire on its chosen ports, as
// "<device> <port> to <device> <port>" (issue #1007). A device is named as
// `forkDeviceText` says (issue #2140); a side whose port is null or "" reads
// "any port", so neither leaves an empty isolate. A device's label and a
// port's name are operator text, so each goes through `isolated` (issue
// #1854); the words and "any port" are not.
export function skippedEdgeText(
  edge: ForkSkippedConstrainedEdge,
  deviceLabels: Record<string, string> = {},
): string {
  const side = (deviceId: string, port: string | null) => {
    const name = typeof port === "string" && port !== "" ? isolated(port) : "any port";
    return `${deviceText(deviceId, deviceLabels)} ${name}`;
  };
  return `${side(edge.source_device_id, edge.source_port_name)} to ${side(
    edge.target_device_id,
    edge.target_port_name,
  )}`;
}

/**
 * The device labels the fork save toast names lines with (issue #2140): each
 * device of the canvas that was saved, as the canvas draws it
 * (`savedLabels`), and under it each device of the fork as it was stored
 * before the save (`storedNodes`), so a released line whose device the save
 * took off the canvas still reads by the name the user last saw. A stored node
 * counts by its shape (`isDeviceShapedNode`, a stored node may carry no
 * type); its name is taken only as text (`canvasText`), an absent one reading
 * `Unnamed device`. A saved label wins over a stored one. Built with object
 * spreads and `Object.fromEntries`, so an id named like an inherited member is
 * an own key (issue #1772).
 */
export function forkSaveDeviceLabels(
  savedLabels: Record<string, string>,
  storedNodes: readonly Node<CanvasNodeData>[] | null | undefined,
): Record<string, string> {
  const stored = Object.fromEntries(
    (storedNodes ?? []).filter(isDeviceShapedNode).flatMap((node) => {
      const device = canvasRecord(canvasRecord(node.data).device);
      const id = device.id;
      if (typeof id !== "string" || id === "") return [];
      return [[id, canvasText(device.name, UNNAMED_DEVICE_LABEL)]];
    }),
  );
  return { ...stored, ...savedLabels };
}
