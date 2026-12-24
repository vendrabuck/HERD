import { structuredDetail } from "@/lib/errors";
import type { ForkWriteOrder } from "@/types/reservation.types";
import type { CanvasData } from "@/types/topology.types";

// What the editor writes onto a line by itself after every load, never from a
// user's edit: the page's pathfind effect stores each line's fresh path answer
// (`updateEdgePathStatuses` in the topology store). A line's other data is set
// when the line is drawn or edited.
const EDGE_COMPUTED_FIELDS = ["pathValid", "pathHopCount"] as const;

function edgeContentData(data: unknown): unknown {
  if (typeof data !== "object" || data === null || Array.isArray(data)) return data;
  if (!EDGE_COMPUTED_FIELDS.some((key) => key in data)) return data;
  const { pathValid: _pathValid, pathHopCount: _pathHopCount, ...rest } = data as Record<string, unknown>;
  return rest;
}

// A content-only signature of the canvas: the fields that define the wiring,
// stripped of React Flow's transient per-render churn (selection, drag flags,
// measured dimensions) and of the path answer the editor stores on each line
// after loading (EDGE_COMPUTED_FIELDS). Two canvases with the same signature are
// the same draft, so selection, hover, and the pathfind answer that lands after
// live edit opens never trigger a draft PUT: opening live edit writes nothing.
// A PUT sent for a real edit still carries the canvas whole, path answers
// included.
export function canvasSignature(canvas: CanvasData): string {
  const nodes = (canvas.nodes ?? []).map((n) => ({
    id: n.id,
    type: n.type,
    position: n.position,
    data: n.data,
  }));
  const edges = (canvas.edges ?? []).map((e) => ({
    id: e.id,
    source: e.source,
    target: e.target,
    sourceHandle: e.sourceHandle ?? null,
    targetHandle: e.targetHandle ?? null,
    type: e.type,
    data: edgeContentData(e.data),
  }));
  return JSON.stringify({ nodes, edges, selectedEdgeLayer: canvas.selectedEdgeLayer });
}

// One id for as long as the page is loaded. It lives in memory alone, so a reload and a
// duplicated tab each get their own. A browser that offers no `randomUUID` (a page not
// served over HTTPS) names no session, and its writes are stored as they arrive.
const SESSION_ID: string | undefined = self.crypto?.randomUUID?.();

// The last canvas sent for each reservation's fork, and its number. Kept here and not in
// the editor: the numbers must go on when the editor is left and opened again.
const lastSent = new Map<string, { number: number; signature: string | null }>();

/**
 * The order of a write that is about to be sent. The number goes up when `canvas` is not
 * the one last sent, so the draft of a canvas and the Commit of it carry the same number
 * and the server takes both, whichever comes first. A restore passes null: what it stores
 * is always newer than every canvas sent before it, and older than every one sent after.
 */
export function nextForkWriteOrder(
  reservationId: string,
  canvas: CanvasData | null,
): ForkWriteOrder | undefined {
  if (SESSION_ID === undefined) return undefined;
  const signature = canvas === null ? null : canvasSignature(canvas);
  const last = lastSent.get(reservationId);
  const same = last !== undefined && signature !== null && signature === last.signature;
  const number = same ? last.number : (last?.number ?? 0) + 1;
  lastSent.set(reservationId, { number, signature });
  return { session_id: SESSION_ID, number };
}

/**
 * The 409 of a canvas older than the newest one this page load has stored for the fork
 * (TOPO-ORDER-1).
 */
export function isForkCanvasSuperseded(err: unknown): boolean {
  return structuredDetail(err, 409, (d) => d.error === "fork_canvas_superseded") !== null;
}
