import { DeviceNode } from "./nodes/DeviceNode";
import { DynamicPlaceholderNode } from "./nodes/DynamicPlaceholderNode";
import { NetworkElementNode } from "./nodes/NetworkElementNode";
import { LayerEdge } from "./edges/LayerEdge";
import { BundledEdge } from "./edges/BundledEdge";
import {
  REACT_FLOW_EDGE_TYPES,
  REACT_FLOW_NODE_TYPES,
  withDrawableEdgeFields,
  withDrawableLabel,
  withDrawableNodeFields,
  withDrawableType,
} from "@/lib/canvasRenderTypes";

// The topology editor's React Flow node and edge components by type, kept in
// this module (not the page) so a test can draw a canvas with exactly the
// tables and the nodes and lines the editor hands React Flow (issue #1784).
// Module constants, so React Flow sees the same object on every render.
export const CANVAS_NODE_TYPES = {
  deviceNode: DeviceNode,
  dynamicPlaceholderNode: DynamicPlaceholderNode,
  networkElementNode: NetworkElementNode,
};
export const CANVAS_EDGE_TYPES = { layerEdge: LayerEdge, bundledEdge: BundledEdge };

/**
 * A stored node as the editor hands it to React Flow: its type through
 * `withDrawableType`, its `data.label` through `withDrawableLabel`, and its
 * top-level fields through `withDrawableNodeFields`. An ordinary node comes
 * back as the same object.
 */
export function drawableNode<T extends { type?: unknown; data?: unknown }>(node: T): T {
  return withDrawableNodeFields(withDrawableLabel(withDrawableType(node, CANVAS_NODE_TYPES, REACT_FLOW_NODE_TYPES)));
}

/**
 * A stored line as the editor hands it to React Flow: its type through
 * `withDrawableType` and its top-level fields through `withDrawableEdgeFields`.
 * An ordinary line comes back as the same object.
 */
export function drawableEdge<T extends { type?: unknown }>(edge: T): T {
  return withDrawableEdgeFields(withDrawableType(edge, CANVAS_EDGE_TYPES, REACT_FLOW_EDGE_TYPES));
}
