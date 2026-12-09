import { useMemo, useState } from "react";
import { X } from "lucide-react";
import { BaseEdge, EdgeLabelRenderer, getBezierPath, type EdgeProps, type Edge } from "@xyflow/react";
import { useTopologyStore } from "@/stores/topologyStore";
import type { BundledEdgeData } from "./groupEdgesForRender";
import {
  resolveEdgeStroke,
  INVALID_STROKE,
  EDGE_LABEL_BACKGROUND,
  EDGE_NEUTRAL_TEXT,
  EDGE_PORT_LABEL_TEXT,
  EDGE_STATUS_TEXT,
} from "./edgeStatus";
import { LAYER_STYLES } from "./layerStyles";
import { ownValue } from "@/lib/ownValue";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { canvasRecord, canvasText } from "@/lib/canvasValues";

const NEUTRAL_STROKE = "#4b5563";

/**
 * Render-only rendering of two or more edges sharing a device pair (the
 * store still holds every underlying edge as its own object; see
 * groupEdgesForRender). One thick line plus a count badge that expands into
 * the full list.
 *
 * Status derivation (issue #517 review item 4b): the bundle must never mask
 * an invalid member behind a flat neutral color. If ANY member is invalid
 * (an uncabled port or an unreachable path, the same precedence LayerEdge
 * uses via resolveEdgeStroke), the whole bundle renders red; the expanded
 * list also shows each member's own status label so the signal survives
 * being folded into one visual line. A member the server's draft check
 * reported (issue #1066, `serverInvalidReason`) counts as invalid the same
 * way, through resolveEdgeStroke.
 */
export function BundledEdge({
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
}: EdgeProps<Edge<BundledEdgeData>>) {
  const [expanded, setExpanded] = useState(false);
  const removeEdge = useTopologyStore((s) => s.removeEdge);
  // Issue #1784: groupEdgesForRender builds `members` for a bundle it makes,
  // but a stored line typed bundledEdge reaches here with its own stored
  // `data`: `members` that is not a list draws as no members, and a member
  // that is not an object as one with no id and no data.
  const stored = canvasRecord(data);
  const storedMembers = stored.members;
  const members = useMemo(
    () =>
      (Array.isArray(storedMembers) ? (storedMembers as unknown[]) : []).map((m) => {
        const member = canvasRecord(m);
        return { id: member.id, data: member.data as BundledEdgeData["members"][number]["data"] };
      }),
    [storedMembers],
  );
  // Memoized (issue #517 review item 10c): recomputing every member's
  // stroke on every render (e.g. purely from the expand/collapse toggle,
  // which does not change `data` at all) is wasted work.
  const memberStrokes = useMemo(() => members.map((m) => resolveEdgeStroke(m.data)), [members]);
  const anyInvalid = useMemo(() => memberStrokes.some((s) => s.isInvalid), [memberStrokes]);
  const bundleStroke = anyInvalid ? INVALID_STROKE : NEUTRAL_STROKE;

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
      <BaseEdge path={edgePath} style={{ stroke: bundleStroke, strokeWidth: 3 }} />
      <EdgeLabelRenderer>
        <div
          style={{
            position: "absolute",
            transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
            pointerEvents: "all",
          }}
          className="nodrag nopan"
        >
          <button
            type="button"
            onClick={() => setExpanded((v) => !v)}
            className="text-xs font-medium px-1.5 py-0.5 rounded whitespace-nowrap"
            style={{
              border: `1px solid ${bundleStroke}`,
              // Issue #1323: text takes the 700 tone; the 500 stroke is 3.8:1.
              color: anyInvalid ? EDGE_STATUS_TEXT.invalid : EDGE_NEUTRAL_TEXT,
              backgroundColor: EDGE_LABEL_BACKGROUND,
            }}
          >
            <span className="font-bold">{members.length}</span> connections
          </button>
          {expanded && (
            <div
              className="mt-1 w-56 max-h-48 overflow-y-auto border border-gray-200 rounded-md shadow-xl"
              style={{ backgroundColor: EDGE_LABEL_BACKGROUND }}
            >
              {members.map((member, idx) => {
                const status = memberStrokes[idx];
                const memberData = canvasRecord(member.data);
                const layer = canvasText(memberData.layer, "L2");
                // Issue #1323: the layer pill keeps the layer's own color;
                // the member's status shows in its status line below.
                const layerText = (ownValue(LAYER_STYLES, layer) ?? LAYER_STYLES.L2).labelText;
                const sourceName = canvasText(memberData.source_port_name, "?");
                const targetName = canvasText(memberData.target_port_name, "?");
                return (
                  <div
                    // Issue #1784: the index keeps the key unique when a
                    // member has no id or two share one.
                    key={`${idx}:${typeof member.id === "string" ? member.id : ""}`}
                    className="flex flex-col gap-0.5 px-2 py-1 border-b border-gray-100 last:border-b-0 text-xs"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono truncate" style={{ color: EDGE_PORT_LABEL_TEXT }}>
                        {/* Each port's name sits in its own <bdi> (issue #1854). */}
                        <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(sourceName)}</bdi> to{" "}
                        <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(targetName)}</bdi>
                      </span>
                      <span
                        className="text-[11px] font-bold px-1 py-0.5 rounded border shrink-0"
                        style={{
                          color: layerText,
                          borderColor: layerText,
                          backgroundColor: EDGE_LABEL_BACKGROUND,
                        }}
                      >
                        {layer}
                      </span>
                      {/* Per-member delete (review item 2): removes just this
                          one connection from the store; the bundle-level
                          Delete (React Flow's own key handling, expanded via
                          handleEdgesChange) keeps removing every member.
                          Hidden in read-only mode (review round 3 item 3):
                          this button calls the store directly, so it does
                          NOT inherit the ReactFlow component's own
                          elementsSelectable/deleteKeyCode read-only gating
                          the way bundle-level Delete does; an archived
                          fork's as-built canvas must stay non-editable. */}
                      {!stored.isReadOnly && (
                        <button
                          type="button"
                          onClick={() => removeEdge(member.id as string)}
                          aria-label={`Remove ${sourceName} to ${targetName}`}
                          className="p-0.5 rounded text-gray-400 hover:text-red-600 hover:bg-red-50 shrink-0"
                        >
                          <X className="w-3 h-3" />
                        </button>
                      )}
                    </div>
                    {status.statusLabel && (
                      <span
                        className="text-[10px]"
                        style={{
                          color: status.statusTextColor ?? undefined,
                          backgroundColor: EDGE_LABEL_BACKGROUND,
                        }}
                        title={status.statusTitle}
                      >
                        {status.statusLabel}
                      </span>
                    )}
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </EdgeLabelRenderer>
    </>
  );
}
