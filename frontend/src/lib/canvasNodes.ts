import type { Edge, Node } from "@xyflow/react";
import type { Device } from "@/types/device.types";
import type {
  CanvasData,
  CanvasNodeData,
  DeviceNodeData,
  L3RouteIntent,
  LayerEdgeData,
} from "@/types/topology.types";
import {
  UNKNOWN_DEVICE_LABEL,
  UNNAMED_DEVICE_LABEL,
  UNNAMED_ELEMENT_LABEL,
  canvasRecord,
  canvasText,
} from "@/lib/canvasValues";

// Canvas node type predicates, factored out of TopologyEditorPage.tsx (review
// fix) so collectCanvasDeviceIds is importable and unit-testable without
// pulling in the page component, and so react-refresh's
// only-export-components rule stays satisfied for the page file (a page
// module may export only components).

// Placeholder nodes are canvas-local planning artifacts: no inventory device
// id, no cabling, never persisted as devices or wiring.
export const isDynamicPlaceholder = (node: Node<CanvasNodeData>) =>
  node.type === "dynamicPlaceholderNode";

// Network element nodes are the OPPOSITE of placeholders in one crucial way
// (ADR 0012 "Canvas shape"): they DO persist into canvas_data.
export const isNetworkElement = (node: Node<CanvasNodeData>) => node.type === "networkElementNode";

// Positive check for a real device node, i.e. one whose `data` is safe to
// cast to DeviceNodeData and read `.device` from. Prefer this over negating
// isDynamicPlaceholder/isNetworkElement at a `.device` read site: a negated
// pair silently stops being exhaustive if a fourth node type is ever added,
// while this fails closed (review fix: a networkElementNode reaching a
// `.device.id` read via an incomplete negation crashed handleAIProposal).
// The type alone is not enough (issue #989): a stored node can be typed
// deviceNode with no `data.device` at all (the seeded "BROKEN - Half-Wired
// Chain" topology), and reading `.device` off it crashed the editor. Such a
// node is not a device node for any logic; DeviceNode renders it as an unknown
// device and the validator reports its edges as missing_device.
export const isDeviceNode = (node: Node<CanvasNodeData>) =>
  node.type === "deviceNode" && hasDeviceObject(node.data);

// The shape test under both predicates: `data.device` is an object.
export function hasDeviceObject(data: unknown): boolean {
  if (typeof data !== "object" || data === null) return false;
  const device = (data as { device?: unknown }).device;
  return typeof device === "object" && device !== null;
}

// Issue #1653: a device node by its shape alone, whatever its `type`: an object
// under `data.device`, and not a network element. Mirrors cabling's
// `is_device_node` (services/cabling/app/services/canvas_nodes.py). Comparisons
// of a stored canvas with the loaded one read routes through this, because the
// load types every node with a device id `deviceNode` (hydrateCanvasNodes) and a
// stored node may carry no `type` (a save older than the seed fix, a CSV or JSON
// import, a raw PUT), so a reading that keys on the type sees routes appear on
// load. It reads no `.device` field; a read of one still needs `isDeviceNode`.
export const isDeviceShapedNode = (node: Node<CanvasNodeData>) =>
  !isNetworkElement(node) && hasDeviceObject(node.data);

// THE rule for the items of an AI proposal under review (issue #2228): a canvas
// without them, and the nodes left out. A node marked `isProposal` goes, a line so
// marked goes, and so does any line with a proposed node at either end, the ones a
// person drew to it included. What a save sends (`persistableCanvasOf`), what a load
// puts on screen (`hydrateAndLoadCanvas`), what the canvas comparisons read
// (lib/forkDiff.ts), and Reject (the store) all take it from here, so none can keep an
// item another leaves out. A version preview is marked `isPreview`, never `isProposal`,
// so this leaves a preview whole. `nodes` and `edges` come back as they were given when
// nothing is marked.
//
// `heldDeviceIds` is the device set of the reservation whose stored canvas is read. A
// marked device in it is booked, so it comes back as an ordinary one, its mark cleared as
// Modify clears it, with the unmarked lines on it: left out, the next Commit would release
// its wires. A marked line goes even then, because cabling never wired one. `leftOutLines`
// are the marked lines whose two ends stay.
export function splitProposalItems(
  canvas: Partial<CanvasData> | null | undefined,
  heldDeviceIds: readonly string[] = [],
): {
  nodes: Node<CanvasNodeData>[];
  edges: Edge<LayerEdgeData>[];
  leftOut: Node<CanvasNodeData>[];
  leftOutLines: Edge<LayerEdgeData>[];
} {
  const nodes = canvas?.nodes ?? [];
  const edges = canvas?.edges ?? [];
  if (!nodes.some((n) => n.data?.isProposal) && !edges.some((e) => e.data?.isProposal)) {
    return { nodes, edges, leftOut: [], leftOutLines: [] };
  }
  const isHeld = (n: Node<CanvasNodeData>) =>
    isDeviceShapedNode(n) && heldDeviceIds.includes((n.data as DeviceNodeData).device.id);
  const leftOut = nodes.filter((n) => n.data?.isProposal && !isHeld(n));
  const leftOutIds = new Set(leftOut.map((n) => n.id));
  const kept = nodes
    .filter((n) => !leftOutIds.has(n.id))
    .map((n) => (n.data?.isProposal ? { ...n, data: { ...n.data, isProposal: false } } : n));
  const keptIds = new Set(kept.map((n) => n.id));
  return {
    nodes: kept,
    edges: edges.filter(
      (e) => !e.data?.isProposal && !leftOutIds.has(e.source) && !leftOutIds.has(e.target),
    ),
    leftOut,
    leftOutLines: edges.filter(
      (e) => e.data?.isProposal && keptIds.has(e.source) && keptIds.has(e.target),
    ),
  };
}

// Whether a stored canvas holds a device marked as proposed, so that how it opens
// depends on which devices the reservation holds.
export function holdsProposedDevice(canvas: Partial<CanvasData> | null | undefined): boolean {
  return (canvas?.nodes ?? []).some((n) => n.data?.isProposal && isDeviceShapedNode(n));
}

/**
 * A device one of a reservation's dynamic requests made (ADR 0004). Inventory answers the
 * request it came from; a node read from a stored canvas has only the connection type,
 * which no other kind of device has.
 */
export function isInstanceDevice(
  device: Partial<Pick<Device, "request_id" | "connection_type">> | null | undefined,
): boolean {
  return !!device?.request_id || device?.connection_type === "Hypervisor";
}

export function isInstanceNode(node: Node<CanvasNodeData>): boolean {
  return isDeviceNode(node) && isInstanceDevice((node.data as DeviceNodeData).device);
}

// The devices a canvas holds, each id once, in node order.
export function canvasDeviceIds(nodes: Node<CanvasNodeData>[]): string[] {
  return [...new Set(nodes.filter(isDeviceNode).map((n) => (n.data as DeviceNodeData).device.id))];
}

// Pure helper (unit-testable without mounting the page): the set of
// inventory device ids for every real device node already on the canvas,
// excluding AI proposal ghosts. Used by handleAIProposal to skip any
// resolved device the resolver picked that is already on the canvas.
export function collectCanvasDeviceIds(nodes: Node<CanvasNodeData>[]): Set<string> {
  return new Set(
    nodes
      .filter(isDeviceNode)
      .filter((n) => !(n.data as DeviceNodeData).isProposal)
      .map((n) => (n.data as DeviceNodeData).device.id)
  );
}

// The keys of a Device a device node actually needs to render itself, mirroring
// app/services/canvas_nodes.py's DEVICE_NODE_ALLOWED_KEYS on the cabling
// service (kept in sync by review, not by import: this is a browser bundle).
// Hardening: the editor used to persist the WHOLE inventory Device record
// (including `field_data`, which can carry clear-text device credentials)
// onto every device node; this is what a save now actually SENDS. Cabling
// strips again server-side regardless, so this is defense in depth, not the
// only guard. "role" (the topology-template placeholder key) is deliberately
// excluded: the editor never authors a template canvas, only real topology
// and fork canvases, so a real Device is all this ever sees.
const PERSISTABLE_DEVICE_KEYS = [
  "id",
  "name",
  "topology_type",
  "connection_type",
  "status",
  "template_name",
  "template_icon",
] as const satisfies readonly (keyof Device)[];

// Reduce a hydrated Device down to what the editor is allowed to send. The
// runtime canvas store may keep the full Device for display (hydrateCanvasNodes
// refreshes it on load); only the payload a save builds is narrowed.
export function persistableDevice(device: Device): Partial<Device> {
  const out: Record<string, unknown> = {};
  for (const key of PERSISTABLE_DEVICE_KEYS) {
    if (key in device) {
      out[key] = device[key];
    }
  }
  return out as Partial<Device>;
}

// Map every device node's `data.device` through persistableDevice, leaving
// every other node (network elements, dynamic placeholders, anything else)
// untouched. The one place persistableCanvas (TopologyEditorPage.tsx) and any
// other canvas-PUT site reduce a node list before it is sent to the server.
export function persistableCanvasNodes(
  nodes: Node<CanvasNodeData>[],
): Node<CanvasNodeData>[] {
  return nodes.map((node) => {
    if (!isDeviceNode(node)) return node;
    const data = node.data as DeviceNodeData;
    return { ...node, data: { ...data, device: persistableDevice(data.device) as Device } };
  });
}

// The shared fallback for l3RoutesOf below: a SINGLE stable reference, never
// a fresh `[]` literal per call. RoutingPanel reads `l3RoutesOf(node.data)`
// directly into a plain `const routes = ...` (not memoized) and feeds it
// into a `useEffect(..., [routes])` dependency array; a fresh array literal
// on every call is a different reference on every render even when nothing
// about the node's routing intent changed, which fails that dependency
// check on every render and re-fires the effect's setState calls forever (a
// live-hang, reproduced against this exact file: the empty/absent-l3 case,
// the MOST common one, spun every RoutingPanel render into an infinite
// render loop). A frozen module-level constant fixes it at the one place
// every caller shares, rather than pushing a useMemo onto each caller.
const EMPTY_L3_ROUTES = Object.freeze([] as L3RouteIntent[]) as L3RouteIntent[];

// ADR 0014 phase 2 (issue #34) review fix F6: the ONE safe accessor for a
// device node's routing intent. A persisted or externally-written canvas can
// carry a malformed `data.l3` (`{}`, `{"routes": null}`; the server accepts
// and stores these on a plain topology PUT, it only refuses them at fork
// save/create as `l3_intent_malformed`), and every prior direct read
// (`l3?.routes.length`, `l3?.routes ?? []`) threw on that shape, which the
// ErrorBoundary turned into a blanked, unrecoverable editor. Returns the
// shared `EMPTY_L3_ROUTES` for absent, malformed, AND valid-empty `data.l3`
// alike (never a fresh array); use `l3IsMalformed` below to tell a
// genuinely malformed shape apart from the other two when that distinction
// matters (the Routing panel's own repair affordance).
export function l3RoutesOf(data: DeviceNodeData | undefined): L3RouteIntent[] {
  const routes = data?.l3?.routes;
  return Array.isArray(routes) ? routes : EMPTY_L3_ROUTES;
}

// True only when `data.l3` is PRESENT but its `routes` key is not an array
// (the shape the server calls `l3_malformed`). False for both an absent
// `data.l3` (no intent) and a present-but-empty `{routes: []}` (R10: empty
// intent is no intent) alike, so a caller can render a distinct "this is
// broken, fix it" affordance only for the genuinely broken case.
export function l3IsMalformed(data: DeviceNodeData | undefined): boolean {
  if (!data || data.l3 === undefined) return false;
  return !Array.isArray(data.l3.routes);
}

// Shared node display label (review fix F11, issue #34), for the routing
// problems and the version and fork diffs: the node's label, then its device's
// name, or, for a network element, the element's label. A blank one is no
// name. Where there is none the words say so, never the node's id (issue
// #2152): `Unnamed device`, `Unnamed element`, or `Unknown device` for a node
// that is not on the canvas (a stale result naming one no longer there).
//
// Issue #1784: a stored label or device name is text or null (cabling refuses
// any other type); each is taken only as text (canvasText), so the result is
// always a string a component can draw, and one that is not text falls
// through to the next.
export function canvasNodeLabel(node: { data?: unknown } | undefined): string {
  if (node === undefined) return UNKNOWN_DEVICE_LABEL;
  const data = canvasRecord(node.data);
  const element = data.element;
  const isElement = typeof element === "object" && element !== null;
  const names = [
    data.label,
    isElement ? canvasRecord(element).label : canvasRecord(data.device).name,
  ].map((value) => canvasText(value, ""));
  return (
    names.find((name) => name.trim() !== "") ??
    (isElement ? UNNAMED_ELEMENT_LABEL : UNNAMED_DEVICE_LABEL)
  );
}

// ADR 0014 phase 2 (issue #34), E5: true when any device node on the canvas
// carries at least one route. Decides whether a plain topology save's
// proactive `validateTopology` call (and the inventory round trips it makes
// server-side) is worth running at all, mirroring cabling's own
// `l3_intent.canvas_has_l3` gate. Built on `l3RoutesOf` (review fix F6), so
// a malformed `data.l3` counts as no intent here (the Routing panel surfaces
// and repairs that shape directly instead; see `l3IsMalformed`), matching
// the backend's R10 "empty intent is no intent" rule for the valid-empty case.
export function canvasHasL3Intent(nodes: Node<CanvasNodeData>[]): boolean {
  return nodes.some((n) => isDeviceNode(n) && l3RoutesOf(n.data as DeviceNodeData).length > 0);
}
