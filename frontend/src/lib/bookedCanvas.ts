import { hasDeviceObject, isNetworkElement, splitProposalItems } from "@/lib/canvasNodes";
import { canvasRecord, isRecord } from "@/lib/canvasValues";
import type { CanvasData } from "@/types/topology.types";

/**
 * What a reservation takes from a topology's canvas, read as the server reads it
 * (TOPO-UI-9, issue #2343): cabling's `node_to_device_map`, `classify_element_edge`,
 * `edge_port_constraints`, and `walk_l3_nodes`. Two canvases that agree on it book the
 * same devices, lines, and routes. The cables under a line can still differ between them:
 * path choice takes the lines in canvas order, and a line from its first end
 * (TOPO-PCHOICE-1, TOPO-PCHOICE-4). The reservation gets those of the stored canvas.
 *
 * - The devices: each device id once, whatever node holds it and whatever that node's
 *   `type`, a network element that carries one included (issue #1005). A stored device
 *   still marked as part of an AI proposal counts, because the server counts it.
 * - The lines, each as often as it is drawn: the two ends (a device or a network element
 *   by its own id, not its node's), the port named on each, and the layer, the same
 *   whichever way round the line was drawn. A line marked as proposed is left out, as the
 *   server leaves it out.
 * - The routes of each device, each distinct route once, a blank field read as absent.
 *
 * Everything else is how the drawing looks: where a node stands, a name or label, a
 * network element with no line, a line's id, handles, port ids, and path status, the
 * order of nodes and lines, and the selected layer.
 */
function bookedContent(canvas: Partial<CanvasData> | null | undefined): string {
  const ends = new Map<string, string>();
  const devices = new Set<string>();
  const routes = new Set<string>();
  for (const node of canvas?.nodes ?? []) {
    const data = canvasRecord(node.data);
    const deviceId = hasDeviceObject(data) ? canvasRecord(data.device).id : undefined;
    if (deviceId) {
      const device = `device ${deviceId}`;
      ends.set(node.id, device);
      devices.add(device);
      for (const route of routeKeys(data.l3)) routes.add(JSON.stringify([device, route]));
    }
    // A line on an element ends on the element, also when the element carries a device.
    if (isNetworkElement(node)) ends.set(node.id, `element ${canvasRecord(data.element).id || node.id}`);
  }
  const lines: string[] = [];
  for (const edge of canvas?.edges ?? []) {
    const data = canvasRecord(edge.data);
    if (data.isProposal) continue;
    const drawnEnds = [
      [ends.get(edge.source) ?? `node ${edge.source}`, data.source_port_name || ""],
      [ends.get(edge.target) ?? `node ${edge.target}`, data.target_port_name || ""],
    ].map((end) => JSON.stringify(end));
    lines.push(JSON.stringify([drawnEnds.sort(), data.layer || ""]));
  }
  return JSON.stringify([[...devices].sort(), lines.sort(), [...routes].sort()]);
}

// Cabling refuses the booking of a `data.l3` that is not exactly an object with a list
// under `routes`, and of a route that is not an object, so each is compared whole.
function routeKeys(l3: unknown): string[] {
  if (l3 === undefined || l3 === null) return [];
  const { routes, ...other } = canvasRecord(l3);
  if (!Array.isArray(routes) || Object.keys(other).length > 0) return [`malformed ${JSON.stringify(l3)}`];
  return routes.map((route: unknown) =>
    isRecord(route)
      ? JSON.stringify(
          Object.entries(route)
            .filter(([, value]) => value !== null && value !== undefined && value !== "")
            .sort(([a], [b]) => (a < b ? -1 : 1)),
        )
      : `malformed ${JSON.stringify(route)}`,
  );
}

/**
 * Whether a reservation made from `shown` would hold something else than one made from
 * `stored`. THE test behind the question Reserve Topology asks: one comparison of what a
 * booking takes, never a list of kinds of edit, so a new kind of edit is covered by it.
 * The unsaved-changes guard asks something else, whether Save would store anything
 * (`canvasHasUnsavedEdits`, lib/forkDiff.ts).
 */
export function bookingDiffers(
  stored: Partial<CanvasData> | null | undefined,
  shown: Partial<CanvasData> | null | undefined,
): boolean {
  return bookedContent(stored) !== bookedContent(shown);
}

/**
 * Whether a person who only reads the topology again can reserve it as it is saved, as far
 * as the canvas tells: it holds a device, and the form would send every device the server
 * counts. The load leaves out an item still marked as proposed (`splitProposalItems`), and
 * the form never sends the device a network element carries (`canvasDeviceIds`), so a
 * canvas with such a device needs a save first.
 */
export function isReservableAsSaved(stored: Partial<CanvasData> | null | undefined): boolean {
  const { nodes, edges } = splitProposalItems(stored);
  const sent = nodes.map((node) =>
    isNetworkElement(node) ? ({ ...node, data: { ...node.data, device: undefined } } as typeof node) : node,
  );
  return sent.some((node) => canvasRecord(canvasRecord(node.data).device).id) && !bookingDiffers(stored, { nodes: sent, edges });
}
