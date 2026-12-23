import type { ReactNode } from "react";
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  type EdgeProps,
} from "@xyflow/react";
import type { LayerEdge as LayerEdgeType } from "@/types/topology.types";
import { LAYER_STYLES } from "./layerStyles";
import { ownValue } from "@/lib/ownValue";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { EDGE_LABEL_BACKGROUND, resolveLayerEdgeLabel } from "./edgeStatus";

export function LayerEdge({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
}: EdgeProps<LayerEdgeType>) {
  const layer = data?.layer ?? "L2";
  const baseStyle = ownValue(LAYER_STYLES, layer) ?? LAYER_STYLES.L2;
  const isGhost = data?.isProposal === true || data?.isPreview === true;
  const diffStatus = data?.diffStatus;

  // Physical reachability is the only authority; applies at every layer
  // because L2/L3 still ride on the L1 cable graph. resolveLayerEdgeLabel
  // (over resolveEdgeStroke, the single source of truth for this precedence,
  // shared with BundledEdge) gives the stroke, the status label, and the text
  // color of every label, including the diff overlay's takeover (issue #622);
  // passing `data` straight through also covers a data-less edge (review
  // item 3) with no separate null-check needed here. Issue #1323: the stroke
  // colors only the line; the labels take their own darker text tones, and
  // the layer badge keeps the layer's color whatever the status.
  const label = resolveLayerEdgeLabel(data);
  const { stroke, statusLabel, statusTitle } = label;
  // Proposals and a previewed version's lines always render dashed so they are
  // visually distinct from committed edges even when the same L1/L2/L3 style
  // would otherwise apply; a removed-in-diff edge dashes too, since it no
  // longer exists on the compare side.
  const strokeDasharray =
    isGhost || diffStatus === "removed" ? "4 3" : baseStyle.strokeDasharray;
  const edgeOpacity = isGhost ? 0.6 : 1;

  // Issue #1784: a stored port name that is not text is not drawn.
  const sourceName = typeof data?.source_port_name === "string" ? data.source_port_name : undefined;
  const targetName = typeof data?.target_port_name === "string" ? data.target_port_name : undefined;
  // Two names joined by the page's " - " each sit in their own <bdi> (issue #1854).
  let portLabel: ReactNode = null;
  if (sourceName && targetName) {
    portLabel = (
      <>
        <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(sourceName)}</bdi> -{" "}
        <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(targetName)}</bdi>
      </>
    );
  } else if (sourceName) {
    portLabel = sourceName;
  } else if (targetName) {
    portLabel = targetName;
  }

  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    sourcePosition,
    targetX,
    targetY,
    targetPosition,
  });

  return (
    <>
      <BaseEdge
        id={id}
        path={edgePath}
        style={{
          stroke,
          strokeWidth: 3,
          strokeDasharray,
          opacity: edgeOpacity,
        }}
      />
      <EdgeLabelRenderer>
        <div
          style={{
            position: "absolute",
            transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
            pointerEvents: "all",
          }}
          className="nodrag nopan flex flex-col items-center gap-0.5"
        >
          <span
            className="text-xs font-bold px-1 py-0.5 rounded"
            style={{
              color: label.layerTextColor,
              backgroundColor: EDGE_LABEL_BACKGROUND,
              border: `1px solid ${label.layerTextColor}`,
            }}
          >
            {label.layerLabel}
          </span>
          {portLabel && (
            <span
              className="text-xs px-1 py-0.5 rounded whitespace-nowrap"
              style={{
                color: label.portTextColor,
                backgroundColor: EDGE_LABEL_BACKGROUND,
                border: `1px solid ${stroke}`,
              }}
            >
              {portLabel}
            </span>
          )}
          {statusLabel && (
            <span
              className="text-xs px-1 py-0.5 rounded whitespace-nowrap"
              style={{
                color: label.statusTextColor ?? undefined,
                backgroundColor: EDGE_LABEL_BACKGROUND,
                border: `1px solid ${label.statusTextColor ?? stroke}`,
              }}
              title={statusTitle}
            >
              {statusLabel}
            </span>
          )}
        </div>
      </EdgeLabelRenderer>
    </>
  );
}
