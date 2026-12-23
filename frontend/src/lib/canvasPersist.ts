import type { Edge, Node } from "@xyflow/react";
import { isDynamicPlaceholder, persistableCanvasNodes, splitProposalItems } from "@/lib/canvasNodes";
import { stripServerEdgeProblem } from "@/lib/edgeProblems";
import type { CanvasData, CanvasNodeData, LayerEdgeData } from "@/types/topology.types";

// The editor's persist path and the load's view-state drop, moved out of
// TopologyEditorPage.tsx (issue #1655) so they are unit-testable without
// mounting the page.

// React Flow writes its own view state onto the nodes it manages as a
// controlled component: `selected` on a click or a box select, `dragging`
// during and after a drag, `measured` once it has measured a rendered node,
// `width` and `height` when a dimensions change carries `setAttributes`, and
// `resizing` during a resize. None of it is application data. Saved, it made a
// node selected at Save open selected on the next load, and a Save that changed
// only a selection or a measured size counted as a canvas change on the server,
// which appended a version (issue #1655).
export const NODE_VIEW_FIELDS = ["selected", "dragging", "resizing", "measured", "width", "height"] as const;

export function stripTransientNodeFields(node: Node<CanvasNodeData>): Node<CanvasNodeData> {
  if (!NODE_VIEW_FIELDS.some((key) => key in node)) return node;
  const {
    selected: _selected,
    dragging: _dragging,
    resizing: _resizing,
    measured: _measured,
    width: _width,
    height: _height,
    ...rest
  } = node;
  return rest;
}

// React Flow annotates edges it manages as a controlled component with its
// own transient fields (selected, animated, style, zIndex); none of these
// are application data HERD ever intentionally sets (LayerEdge computes its
// own styling from `data`, never from `edge.style`). Persisting them is a
// real bug, not a cosmetic one (issue #517 review item 1): a bundle that
// picked up `selected: true` via a click has no way for React Flow to ever
// ask for it to be cleared again (see groupEdgesForRender's doc comment), so
// without this strip a save could bake a stale `selected: true` into
// canvas_data and a later reload would render that edge pre-selected.
// Issue #1066: `data.serverInvalidReason` is render-only too (the editor
// overlays it on React Flow's copies, never the store); stripping it here as
// well means no path can carry it into canvas_data.
export const EDGE_VIEW_FIELDS = ["selected", "animated", "style", "zIndex"] as const;

export function stripTransientEdgeFields(edge: Edge<LayerEdgeData>): Edge<LayerEdgeData> {
  const { selected: _selected, animated: _animated, style: _style, zIndex: _zIndex, ...rest } = edge;
  return stripServerEdgeProblem(rest);
}

// `isPreview` is what a version preview draws with (`previewCanvasOf`), and it is only
// ever on screen: a stored item carrying it would open as a ghost with its lines
// unchecked, and nothing would clear it. So the persist path and the load both drop it
// (issue #2228). The list comes back as given when no item carries the mark.
function withoutPreviewMark<T extends { data?: unknown }>(items: T[]): T[] {
  const isMarked = ({ data }: T) => typeof data === "object" && data !== null && "isPreview" in data;
  if (!items.some(isMarked)) return items;
  return items.map((item) => {
    if (!isMarked(item)) return item;
    const { isPreview: _isPreview, ...data } = item.data as { isPreview?: unknown };
    return { ...item, data };
  });
}

// The canvas as a save would send it: the items of an AI proposal under review
// and the lines touching them left out (nobody has accepted them,
// `splitProposalItems`, issue #2228), dynamic placeholders and the lines
// touching them left out (they are a reserve-time planning aid, never
// persisted), React Flow's view fields dropped from every node, a preview's mark
// dropped from every node and line, and every device node narrowed to what a
// device node needs. `edges` must already be stripped with `stripTransientEdgeFields`: the page strips them in a memo
// keyed on the edges alone (issue #517 review round 3 item 12.6), so a node
// change does not strip every line again.
export function persistableCanvasOf(
  canvasNodes: Node<CanvasNodeData>[],
  canvasEdges: Edge<LayerEdgeData>[],
  selectedEdgeLayer: CanvasData["selectedEdgeLayer"],
): CanvasData {
  const { nodes, edges } = splitProposalItems({ nodes: canvasNodes, edges: canvasEdges });
  const placeholderIds = new Set(nodes.filter(isDynamicPlaceholder).map((n) => n.id));
  const keptNodes = placeholderIds.size === 0 ? nodes : nodes.filter((n) => !placeholderIds.has(n.id));
  return {
    // Hardening: reduce every device node's `data.device` to what a device
    // node actually needs (persistableCanvasNodes/persistableDevice in
    // lib/canvasNodes.ts) before it is ever sent to the server. The
    // runtime store keeps the full Device for display; only what gets
    // persisted here is narrowed.
    nodes: persistableCanvasNodes(withoutPreviewMark(keptNodes.map(stripTransientNodeFields))),
    edges: withoutPreviewMark(
      placeholderIds.size === 0
        ? edges
        : edges.filter((e) => !placeholderIds.has(e.source) && !placeholderIds.has(e.target)),
    ),
    selectedEdgeLayer,
  };
}

// A stored version as a preview shows it: every node and line marked `isPreview`, so
// it draws as a ghost. Not `isProposal`: that mark means the AI proposal under review
// and nothing else, so nothing that acts on a proposal's items (a save's filter,
// Modify, Reject) can take a previewed version for one (issue #2228). Applied to the
// loaded canvas, since the load drops a stored mark (`withoutViewState`).
export function previewCanvasOf(canvas: CanvasData): CanvasData {
  return {
    ...canvas,
    nodes: canvas.nodes.map((n) => ({ ...n, data: { ...n.data, isPreview: true } })),
    edges: canvas.edges.map((e) => ({ ...e, data: { ...(e.data ?? { layer: "L1" }), isPreview: true } })),
  };
}

// A stored canvas without React Flow's view state on its nodes and lines (issue
// #1655): a row saved before the persist path dropped it can still hold a
// `selected: true`, which would open the node or line selected. A stored preview mark
// goes too: it is view state of the same kind. Applied by the load
// (`hydrateAndLoadCanvas`), never by the store's `loadCanvas`, so Exit preview still
// puts back the selection it preserved.
export function withoutViewState(canvas: CanvasData): CanvasData {
  return {
    ...canvas,
    nodes: withoutPreviewMark((canvas.nodes ?? []).map(stripTransientNodeFields)),
    edges: withoutPreviewMark((canvas.edges ?? []).map(stripTransientEdgeFields)),
  };
}
