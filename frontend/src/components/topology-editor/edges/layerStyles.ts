import type { EdgeLayerType } from "@/types/topology.types";

export interface LayerStyle {
  stroke: string;
  strokeDasharray?: string;
  label: string;
  // The color of the layer's TEXT on a canvas line (the layer badge, issue
  // #1323): the Tailwind 700 tone of the stroke's hue, since the stroke tones
  // themselves are 2.3:1 to 3.7:1 on white and small text needs 4.5:1 (WCAG
  // 1.4.3). The badge always takes this, never the line's status color, so
  // the layer stays readable from the badge.
  labelText: string;
}

// L1 gray dashed, L2 blue solid, L3 green dashed. Single source of truth for
// the layer encoding shared by LayerEdge (canvas), the wiring dialog's own
// lines and per-line layer pills, and the port-column connection dots.
export const LAYER_STYLES: Record<EdgeLayerType, LayerStyle> = {
  L1: { stroke: "#9ca3af", strokeDasharray: "6 3", label: "L1", labelText: "#374151" },
  L2: { stroke: "#3b82f6", label: "L2", labelText: "#1d4ed8" },
  L3: { stroke: "#22c55e", strokeDasharray: "3 3", label: "L3", labelText: "#15803d" },
};

// Segmented-control fill classes for the active layer, matching
// ConnectionModal's original LAYER_COLORS.
export const LAYER_SEGMENT_CLASSES: Record<EdgeLayerType, string> = {
  L1: "bg-gray-500 text-white",
  L2: "bg-blue-500 text-white",
  L3: "bg-green-500 text-white",
};

// Ordered layer options, derived from LAYER_STYLES so a new layer only needs
// adding there. Shared by every L1/L2/L3 segmented control in the editor
// (WiringDialog, QuickConnectPopover, TopologyEditorPage's toolbar).
export const LAYER_OPTIONS = Object.keys(LAYER_STYLES) as EdgeLayerType[];
