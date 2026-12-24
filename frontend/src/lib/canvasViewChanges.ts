import { NodeChangeset, type Node, type NodeChange } from "@xyflow/react";

/**
 * What a read-only canvas takes of the changes React Flow reports: which nodes are
 * selected, their measured sizes, and whether one is being dragged, none of which a save
 * sends. Not where a drag goes: turning `nodesDraggable` off stops no drag that has
 * already begun, and its moves would be edits of a canvas that takes none.
 */
export function viewChangesOnly<N extends Node>(changes: NodeChangeset<N>): NodeChangeset<N> {
  const kept: NodeChange<N>[] = [];
  for (const change of changes) {
    if (change.type === "select" || change.type === "dimensions") kept.push(change);
    else if (change.type === "position") {
      kept.push({ id: change.id, type: "position", dragging: change.dragging });
    }
  }
  return new NodeChangeset<N>(kept);
}
