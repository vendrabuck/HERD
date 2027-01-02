import type { Edge, Node } from "@xyflow/react";
import { nodeDisplayName } from "@/lib/canvasConnect";
import { isolated } from "@/lib/operatorText";
import type { CanvasNodeData } from "@/types/topology.types";

// One sentence each: what stays, and the one way to give it up.
const HOW_TO_GIVE_UP = "Edit Resources on the reservation";

export function instancesStayText(nodes: Node<CanvasNodeData>[]): string {
  return nodes.length === 1
    ? `${isolated(nodeDisplayName(nodes[0]))} stays on the canvas: this reservation made it, and only ${HOW_TO_GIVE_UP} gives it up.`
    : `${nodes.length} dynamic instances stay on the canvas: this reservation made them, and only ${HOW_TO_GIVE_UP} gives them up.`;
}

export const CLEAR_CANVAS_TEXT = "This will remove all devices and connections from the canvas.";

export function clearCanvasText(staying: number): string {
  if (staying === 0) return CLEAR_CANVAS_TEXT;
  const what = staying === 1 ? "1 dynamic instance stays" : `${staying} dynamic instances stay`;
  const them = staying === 1 ? "it" : "them";
  return `This will remove all other devices and all connections from the canvas. ${what}: only ${HOW_TO_GIVE_UP} gives ${them} up.`;
}

/**
 * What a press of Delete may take off the canvas: the selection without the nodes that
 * `stays` names, and without the lines that would have gone only because of them.
 */
export function withoutStaying<N extends Node, E extends Edge>(
  { nodes, edges }: { nodes: N[]; edges: E[] },
  stays: (node: N) => boolean,
): { nodes: N[]; edges: E[]; staying: N[] } {
  const staying = nodes.filter(stays);
  if (staying.length === 0) return { nodes, edges, staying };
  const going = nodes.filter((n) => !staying.includes(n));
  const gone = new Set(going.map((n) => n.id));
  return {
    nodes: going,
    edges: edges.filter((e) => e.selected || gone.has(e.source) || gone.has(e.target)),
    staying,
  };
}
