import type { EdgeLayerType, LayerEdgeData } from "@/types/topology.types";
import { LAYER_STYLES } from "./layerStyles";
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import { ownValue } from "@/lib/ownValue";
import { canvasText } from "@/lib/canvasValues";

export const INVALID_STROKE = "#ef4444";
const VALID_PATH_STROKE = "#22c55e";

// Issue #1323: the colors of the TEXT a canvas line's labels render, kept
// apart from the stroke colors above. The strokes are the Tailwind 500 tones
// (2.3:1 to 3.8:1 on white), which fail the 4.5:1 that small text needs (WCAG
// 1.4.3); every label text takes a 700 or darker tone instead, and the stroke
// stays on the line itself. EDGE_LABEL_TEXT_COLORS below lists every one, and
// the contrast test checks each against EDGE_LABEL_BACKGROUND.
export const EDGE_LABEL_BACKGROUND = "#ffffff";
export const EDGE_STATUS_TEXT = { valid: "#15803d", invalid: "#b91c1c" } as const;
// A fork version diff overlay (issue #622) colors the line and its status
// label "added" or "removed".
export const EDGE_DIFF_STROKE = { added: "#16a34a", removed: "#dc2626" } as const;
export const EDGE_DIFF_TEXT = { added: "#15803d", removed: "#b91c1c" } as const;
// The port-pair label carries no state, so it is neutral gray-700.
export const EDGE_PORT_LABEL_TEXT = "#374151";
// The bundle's count badge when no member is invalid (gray-900).
export const EDGE_NEUTRAL_TEXT = "#111827";

export const EDGE_LABEL_TEXT_COLORS: readonly string[] = [
  ...Object.values(LAYER_STYLES).map((s) => s.labelText),
  ...Object.values(EDGE_STATUS_TEXT),
  ...Object.values(EDGE_DIFF_TEXT),
  EDGE_PORT_LABEL_TEXT,
  EDGE_NEUTRAL_TEXT,
];

export interface EdgeStrokeInfo {
  stroke: string;
  // True when the edge fails validation (an uncabled port or an unreachable
  // device pair); the sole trigger for the shared red override.
  isInvalid: boolean;
  // Matches the inline label LayerEdge renders under the layer badge: null
  // when there is nothing to say yet (pathValid unresolved).
  statusLabel: string | null;
  // The status label's text color (issue #1323), null exactly when
  // statusLabel is null.
  statusTextColor: string | null;
  // Hover text for the status label (issue #1066), set only when the reason
  // came from the server's check of the draft rather than the client's own.
  statusTitle?: string;
}

/**
 * Single source of truth for "is this edge valid, and what color/label does
 * that mean" (issue #517 review item 4b): LayerEdge, BundledEdge (which must
 * flip red the moment ANY bundled member is invalid, never silently hiding
 * the signal behind an averaged/neutral color), and the wiring dialog's
 * review rows all resolve status through this function instead of
 * duplicating the portsCabled/pathValid precedence.
 *
 * `data` is optional (review item 3): a topology loaded from an external or
 * legacy canvas_data can carry an edge with no `data` key at all despite the
 * app's own Edge<LayerEdgeData> typing assuming otherwise (@xyflow/react's
 * own EdgeBase types `data` as genuinely optional). Missing data defaults to
 * layer L2 exactly like LayerEdge's own `data?.layer ?? "L2"`, never throws.
 */
export function resolveEdgeStroke(data: LayerEdgeData | undefined): EdgeStrokeInfo {
  const layer: EdgeLayerType = data?.layer ?? "L2";
  const baseStroke = (ownValue(LAYER_STYLES, layer) ?? LAYER_STYLES.L2).stroke;

  if (data?.portsCabled === false) {
    return {
      stroke: INVALID_STROKE,
      isInvalid: true,
      statusLabel: "uncabled port",
      statusTextColor: EDGE_STATUS_TEXT.invalid,
    };
  }
  // Issue #1066: the fork canvas PUT's own verdict on this line. It ranks
  // above pathValid because a reachable device pair says nothing about the
  // chosen ports: a line on two cabled but unjoined ports passes pathfind
  // and is still one the save will not wire.
  // Issue #1784: the page writes this as text; a stored canvas can carry the
  // key with any value, and only text is drawn.
  if (typeof data?.serverInvalidReason === "string" && data.serverInvalidReason) {
    const text = invalidEdgeReasonText(data.serverInvalidReason);
    return {
      stroke: INVALID_STROKE,
      isInvalid: true,
      statusLabel: text,
      statusTextColor: EDGE_STATUS_TEXT.invalid,
      statusTitle: `The last draft check reported this line: ${text}. Committing does not wire it.`,
    };
  }
  if (data?.pathValid === true) {
    return {
      stroke: VALID_PATH_STROKE,
      isInvalid: false,
      // Issue #1784: a stored hop count that is not text or a number shows as 0.
      statusLabel: `${canvasText(data?.pathHopCount, "0")} hops`,
      statusTextColor: EDGE_STATUS_TEXT.valid,
    };
  }
  if (data?.pathValid === false) {
    return {
      stroke: INVALID_STROKE,
      isInvalid: true,
      statusLabel: "no path",
      statusTextColor: EDGE_STATUS_TEXT.invalid,
    };
  }
  return { stroke: baseStroke, isInvalid: false, statusLabel: null, statusTextColor: null };
}

export interface LayerEdgeLabel {
  // The line's stroke: the status (or diff) color, else the layer's.
  stroke: string;
  layerLabel: string;
  // Always the layer's own text color, whatever the status (issue #1323).
  layerTextColor: string;
  portTextColor: string;
  statusLabel: string | null;
  statusTextColor: string | null;
  statusTitle?: string;
}

/**
 * What LayerEdge paints for a line: the stroke and every label's text and
 * color. A fork version diff overlay (issue #622) takes over the stroke and
 * the status label: path validity is not meaningful for a historical
 * snapshot, and green or red says "changed" more directly there than the
 * layer's usual color would. The layer badge keeps the layer's color in every
 * case (issue #1323).
 */
export function resolveLayerEdgeLabel(data: LayerEdgeData | undefined): LayerEdgeLabel {
  const layer: EdgeLayerType = data?.layer ?? "L2";
  const layerStyle = ownValue(LAYER_STYLES, layer) ?? LAYER_STYLES.L2;
  const path = resolveEdgeStroke(data);
  const diffStatus = data?.diffStatus;
  const base = {
    layerLabel: layerStyle.label,
    layerTextColor: layerStyle.labelText,
    portTextColor: EDGE_PORT_LABEL_TEXT,
  };
  if (diffStatus === "added" || diffStatus === "removed") {
    return {
      ...base,
      stroke: EDGE_DIFF_STROKE[diffStatus],
      statusLabel: diffStatus,
      statusTextColor: EDGE_DIFF_TEXT[diffStatus],
    };
  }
  return {
    ...base,
    stroke: path.stroke,
    statusLabel: path.statusLabel,
    statusTextColor: path.statusTextColor,
    statusTitle: path.statusTitle,
  };
}
