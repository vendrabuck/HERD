import { hydrateCanvasNodes } from "@/api/inventory";
import { splitProposalItems } from "@/lib/canvasNodes";
import { withoutViewState } from "@/lib/canvasPersist";
import type { CanvasData } from "@/types/topology.types";

/**
 * Hydrate a canvas's node device data fresh from inventory, then hand it to
 * loadCanvas: factored out of TopologyEditorPage's own canvas-load effect
 * (issue #622 review) so every canvas the fork-history preview/diff/restore
 * flow loads goes through the identical path, not a raw loadCanvas. A thin
 * persisted/fetched node (`{ device: { id } }` with no name or
 * topology_type, e.g. straight off a fork version snapshot) would otherwise
 * render with stale or missing device data.
 *
 * Mirrors the page's own `hydrateCanvasNodes(canvas).then(loadCanvas).catch(()
 * => loadCanvas(canvas))` chain exactly: hydrateCanvasNodes itself never
 * throws for a per-device fetch failure (it falls back to the node's
 * existing data internally), so the catch here is belt-and-braces for a
 * rejection above that, kept only so this helper stays provably equivalent
 * to the load path it replaces.
 *
 * Every stored canvas the editor puts on screen comes through here (the
 * initial load, the live-edit fork load, a plain version preview and restore,
 * and the fork history's preview, diff, and restore; issue #1653), so each one
 * gets the same normalization. Both branches also drop React Flow's view state
 * (`withoutViewState`, issue #1655), so a row saved with a node selected does
 * not open it selected. Exit preview loads the canvas it preserved without
 * this wrapper and keeps the selection it had.
 *
 * Items marked as an AI proposal's are left out first (`splitProposalItems`, issue
 * #2228), so inventory is not asked for their devices: a row stored before saves left
 * them out can hold some, nobody accepted them, and no stored canvas opens with an item
 * tagged PROPOSED and no bar to decide on it. A reservation's canvas is loaded with
 * `heldDeviceIds`, its device set, and a marked device in it opens as an ordinary one. A
 * caller that opens the canvas for editing says what was left out (lib/leftOutProposal.ts).
 */
export async function hydrateAndLoadCanvas(
  stored: CanvasData,
  loadCanvas: (data: CanvasData) => void,
  heldDeviceIds?: readonly string[],
): Promise<void> {
  const { nodes, edges } = splitProposalItems(stored, heldDeviceIds);
  const canvas: CanvasData = { ...stored, nodes, edges };
  try {
    const hydrated = await hydrateCanvasNodes(canvas);
    loadCanvas(withoutViewState(hydrated));
  } catch {
    loadCanvas(withoutViewState(canvas));
  }
}
