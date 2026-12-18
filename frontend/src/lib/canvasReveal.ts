import type { Viewport, XYPosition } from "@xyflow/react";
import type { CanvasSize } from "@/lib/canvasPlacement";

// The newcomer walk (2026-12-17): after the equipment browser's + placed a
// second device, the canvas stayed zoomed on the first and the new node landed
// off screen, so the add looked like it had failed. After an add without a
// pointer, the canvas shows the new node.

export type RevealAfterAdd =
  // Fit the view to every node: the user has not zoomed or panned on purpose.
  | { kind: "fit" }
  // Centre the view on the new node at the current zoom: the user chose the
  // view, and the node is not wholly inside it.
  | { kind: "centre"; at: XYPosition }
  // Leave the view: the user chose it, and the node is wholly inside it.
  | { kind: "none" };

/**
 * How the canvas shows a node just added at `position` (its top-left, flow
 * coordinates) with box `size`. `viewport` is React Flow's (x, y, zoom),
 * `canvas` the visible canvas box in screen pixels, and `viewChosen` whether
 * the user has zoomed or panned on purpose since the editor opened; a fit, by
 * the editor or the Fit View button, is not a choice. Until the user chooses,
 * every add fits the view to the whole drawing; after that the zoom is the
 * user's and is never changed, and the view only pans, and only when the new
 * node is not wholly visible.
 */
export function revealAfterAdd(
  position: XYPosition,
  size: CanvasSize,
  viewport: Viewport,
  canvas: CanvasSize,
  viewChosen: boolean,
): RevealAfterAdd {
  if (!viewChosen) return { kind: "fit" };
  const left = -viewport.x / viewport.zoom;
  const top = -viewport.y / viewport.zoom;
  const right = left + canvas.width / viewport.zoom;
  const bottom = top + canvas.height / viewport.zoom;
  const inside =
    position.x >= left &&
    position.y >= top &&
    position.x + size.width <= right &&
    position.y + size.height <= bottom;
  if (inside) return { kind: "none" };
  return {
    kind: "centre",
    at: { x: position.x + size.width / 2, y: position.y + size.height / 2 },
  };
}
