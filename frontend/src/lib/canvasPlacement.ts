import type { Node, XYPosition } from "@xyflow/react";
import { canvasPosition } from "@/lib/canvasValues";

// Issue #1323: where a node added without a pointer (the equipment browser's
// "Add to canvas" button) lands. A drop puts the node where the pointer is; a
// button has no pointer, so the node goes to the middle of what the user is
// looking at, and repeated adds must not pile up invisibly on that one spot.

export interface CanvasSize {
  width: number;
  height: number;
}

// The size a node is assumed to have before React Flow has measured it: about
// a device node's rendered box (min-w-[140px] plus padding and a three-line
// body). Used both to centre a new node on the viewport centre and as the
// footprint of any existing node that carries no measured size yet.
export const NOMINAL_NODE_SIZE: CanvasSize = { width: 160, height: 110 };

// Clear space kept between a placed node and its neighbours.
export const PLACEMENT_GAP = 24;

// How many rings of slots around the centre are searched before giving up.
// Ring r holds 8r slots, so 8 rings is 288 slots: far more nodes than fit in
// one viewport.
export const PLACEMENT_MAX_RINGS = 8;

// A node's box size: measured by React Flow, else set on the node, else the
// nominal size. Shared with canvasConnect's facingHandles.
export function nodeFootprint(node: Node): CanvasSize {
  return {
    width: node.measured?.width ?? node.width ?? NOMINAL_NODE_SIZE.width,
    height: node.measured?.height ?? node.height ?? NOMINAL_NODE_SIZE.height,
  };
}

function overlaps(
  at: XYPosition,
  size: CanvasSize,
  other: XYPosition,
  otherSize: CanvasSize,
): boolean {
  return (
    at.x < other.x + otherSize.width + PLACEMENT_GAP &&
    at.x + size.width + PLACEMENT_GAP > other.x &&
    at.y < other.y + otherSize.height + PLACEMENT_GAP &&
    at.y + size.height + PLACEMENT_GAP > other.y
  );
}

// The slot offsets of ring r (every grid cell whose larger coordinate is r),
// nearest first; ties break on row then column so the order is fixed.
function ringCells(r: number): Array<[number, number]> {
  if (r === 0) return [[0, 0]];
  const cells: Array<[number, number]> = [];
  for (let j = -r; j <= r; j++) {
    for (let i = -r; i <= r; i++) {
      if (Math.max(Math.abs(i), Math.abs(j)) === r) cells.push([i, j]);
    }
  }
  return cells.sort((a, b) => a[0] ** 2 + a[1] ** 2 - (b[0] ** 2 + b[1] ** 2) || a[1] - b[1] || a[0] - b[0]);
}

/**
 * The top-left position for a new node of `size`, centred on `centre` (a flow
 * coordinate, the viewport centre for the Add button), or the nearest free
 * slot of a grid around it when that spot is taken. A slot is free when the
 * new node's box, padded by PLACEMENT_GAP, overlaps no existing node's box.
 * The grid step is the node size plus the gap, so successive adds tile
 * outwards in rings instead of stacking. When every slot within
 * PLACEMENT_MAX_RINGS rings is taken it falls back to the centred position.
 */
export function findFreeCanvasPosition(
  centre: XYPosition,
  nodes: Node[],
  size: CanvasSize = NOMINAL_NODE_SIZE,
): XYPosition {
  const origin = { x: centre.x - size.width / 2, y: centre.y - size.height / 2 };
  const stepX = size.width + PLACEMENT_GAP;
  const stepY = size.height + PLACEMENT_GAP;
  // Issue #1784: a stored position React Flow cannot use is read as React
  // Flow draws it (canvasPosition), never as null or text.
  const boxes = nodes.map((n) => ({ at: canvasPosition(n.position), size: nodeFootprint(n) }));
  for (let r = 0; r <= PLACEMENT_MAX_RINGS; r++) {
    for (const [i, j] of ringCells(r)) {
      const at = { x: origin.x + i * stepX, y: origin.y + j * stepY };
      if (!boxes.some((b) => overlaps(at, size, b.at, b.size))) return at;
    }
  }
  return origin;
}
