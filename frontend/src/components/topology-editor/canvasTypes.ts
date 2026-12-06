import { DeviceNode } from "./nodes/DeviceNode";
import { DynamicPlaceholderNode } from "./nodes/DynamicPlaceholderNode";
import { NetworkElementNode } from "./nodes/NetworkElementNode";
import { LayerEdge } from "./edges/LayerEdge";
import { BundledEdge } from "./edges/BundledEdge";

// The topology editor's React Flow node and edge components by type, kept in
// this module (not the page) so a test can draw a canvas with exactly the
// tables the editor hands React Flow (issue #1784). Module constants, so
// React Flow sees the same object on every render.
export const CANVAS_NODE_TYPES = {
  deviceNode: DeviceNode,
  dynamicPlaceholderNode: DynamicPlaceholderNode,
  networkElementNode: NetworkElementNode,
};
export const CANVAS_EDGE_TYPES = { layerEdge: LayerEdge, bundledEdge: BundledEdge };
