import type { Device } from "@/types/device.types";
import type { NetworkElementType } from "@/types/topology.types";

// Issue #1323: what an equipment row's "Add to canvas" button, or a drop,
// asks the canvas to place. One kind per palette section; the editor places
// each through the same rules whichever way it arrived (TopologyEditorPage's
// placeCanvasItem).
export type CanvasAddRequest =
  | { kind: "device"; device: Device }
  | { kind: "dynamicTemplate"; template: { id: string; name: string; icon?: string | null } }
  | { kind: "networkElement"; element_type: NetworkElementType; label: string };

// The accessible name of a row's add button. It starts with "Add to canvas"
// (the button's tooltip) and ends with the row's own name, never
// "Add <name> ...", so a page-wide name match on another "Add ..." button
// (the routing panel's "Add route") cannot also match a device whose name
// starts the same way.
export function addToCanvasLabel(name: string): string {
  return `Add to canvas: ${name}`;
}

// The palette's footer hint when the add buttons are offered.
export const ADD_TO_CANVAS_HINT = "Drag onto the canvas, or press + to add";
