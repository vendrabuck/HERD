import type { Node } from "@xyflow/react";
import type { CanvasNodeData, DeviceNodeData } from "@/types/topology.types";
import { isDeviceNode, isDynamicPlaceholder, isInstanceNode, isNetworkElement } from "@/lib/canvasNodes";
import {
  UNKNOWN_DEVICE_LABEL,
  UNKNOWN_TEMPLATE_LABEL,
  UNNAMED_DEVICE_LABEL,
  UNNAMED_ELEMENT_LABEL,
  canvasPosition,
  canvasRecord,
  canvasText,
} from "@/lib/canvasValues";
import { nodeFootprint } from "@/lib/canvasPlacement";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";

// Issue #989: the refusal shown when a connection touches a node with no device.
export const DEVICE_LESS_NODE_MESSAGE =
  "This node has no device: remove it or replace it with a device from the browser";

export interface ConnectionRefusal {
  message: string;
  // The react-hot-toast id the refusal is shown under, so a repeated attempt
  // replaces the toast instead of stacking another.
  toastId: string;
  // Set when the message holds a name, which can be long and unbroken.
  className?: string;
}

/**
 * The one sentence for a dynamic instance no line can reach (TOPO-INST-6). It speaks of
 * this one and promises nothing, so it stays true of an instance without ports once
 * another can have some.
 */
function noPortRefusal(instance: Node<CanvasNodeData>): ConnectionRefusal {
  const name = nodeDisplayName(instance);
  return {
    message: `${isolated(name.trim() === "" ? UNNAMED_DEVICE_LABEL : name)} has no network port HERD can connect.`,
    toastId: "dynamic-instance",
    className: BREAK_ANYWHERE_CLASS,
  };
}

/**
 * Why a line between these two canvas nodes is refused, or null when it is
 * allowed. The ONE rule for every way of drawing a line (issue #1323): from a
 * handle (useLineRefusals, which toasts the refusal) and the
 * toolbar's "Connect selected" (which shows it as the button's disabled
 * reason), so the keyboard path can never allow a pair the pointer path
 * refuses, or the reverse. Checked in this order: a dynamic placeholder on
 * either end, a dynamic instance on either end (the source is named when both
 * are), two network elements, a node with no device, and two devices of
 * different topology types. A device and a network element are allowed (the
 * attach dialog, ADR 0012), as are two devices of one topology type (the
 * wiring dialog).
 */
export function connectionRefusal(
  source: Node<CanvasNodeData>,
  target: Node<CanvasNodeData>,
): ConnectionRefusal | null {
  if (isDynamicPlaceholder(source) || isDynamicPlaceholder(target)) {
    return {
      message: "Dynamic placeholders have no ports, so no line can be drawn to one",
      toastId: "dynamic-placeholder",
    };
  }
  const instance = [source, target].find(isInstanceNode);
  if (instance) return noPortRefusal(instance);
  if (isNetworkElement(source) && isNetworkElement(target)) {
    return { message: "Network elements cannot be linked to each other", toastId: "element-to-element" };
  }
  if ([source, target].some((n) => !isNetworkElement(n) && !isDeviceNode(n))) {
    return { message: DEVICE_LESS_NODE_MESSAGE, toastId: "device-less-node" };
  }
  if (isNetworkElement(source) || isNetworkElement(target)) return null;
  const sourceType = (source.data as DeviceNodeData).device.topology_type;
  const targetType = (target.data as DeviceNodeData).device.topology_type;
  if (sourceType !== targetType) {
    return {
      message: `Cannot connect ${sourceType} and ${targetType} devices: topology types must match`,
      toastId: "topology-mismatch",
    };
  }
  return null;
}

export interface ConnectSelectedState {
  // The two selected nodes, in canvas order (the first becomes the line's
  // source), when they can be connected; null otherwise.
  pair: [Node<CanvasNodeData>, Node<CanvasNodeData>] | null;
  // The line shown next to the button: why the action is unavailable, or,
  // when pair is set, which two nodes it will connect.
  note: string;
}

// The canvas adds a node to the selection on a click with the multi-selection
// key held (multiSelectionKey below: Control, or Command on a Mac, where a
// Control click is a right click); a Shift click does not add one, so the two
// hints name the key.
export const CONNECT_SELECTED_NONE =
  "Click a device, then Ctrl-click (Cmd-click on a Mac) a second device to connect them";
export const CONNECT_SELECTED_ONE = "Ctrl-click (Cmd-click on a Mac) a second device to connect them";
export function connectSelectedTooMany(count: number): string {
  return `${count} selected: select only two to connect`;
}
export function connectSelectedReady(source: string, target: string): string {
  return `Connects ${source} to ${target}`;
}

/**
 * Issue #1323: whether the toolbar's "Connect selected" can open a wiring
 * surface for the current node selection, and if not, why. Exactly two
 * selected nodes are needed, and the pair must pass connectionRefusal (two
 * devices of one topology type, or a device and a network element).
 */
export function connectSelectedState(nodes: Node<CanvasNodeData>[]): ConnectSelectedState {
  const selected = nodes.filter((n) => n.selected);
  if (selected.length === 0) return { pair: null, note: CONNECT_SELECTED_NONE };
  if (selected.length === 1) return { pair: null, note: CONNECT_SELECTED_ONE };
  if (selected.length > 2) return { pair: null, note: connectSelectedTooMany(selected.length) };
  const [source, target] = selected;
  const refusal = connectionRefusal(source, target);
  if (refusal) return { pair: null, note: refusal.message };
  return {
    pair: [source, target],
    note: connectSelectedReady(nodeDisplayName(source), nodeDisplayName(target)),
  };
}

// The handle ids the node components declare. DeviceNode (with or without a
// device) and DynamicPlaceholderNode have one handle on each side, all of
// type "source" (a line between two of them resolves either end among them
// under ConnectionMode.Loose); NetworkElementNode has one handle, of type
// "target", on its top edge.
export const SIDE_HANDLE_IDS = ["top", "right", "bottom", "left"] as const;
export type SideHandleId = (typeof SIDE_HANDLE_IDS)[number];
export const NETWORK_ELEMENT_HANDLE_ID = "element";

export interface FacingHandles {
  sourceHandle: string;
  targetHandle: string;
}

function nodeCentre(node: Node<CanvasNodeData>): { x: number; y: number } {
  const { width, height } = nodeFootprint(node);
  // Issue #1784: a stored position React Flow cannot use is read as React Flow
  // draws it (canvasPosition).
  const at = canvasPosition(node.position);
  return { x: at.x + width / 2, y: at.y + height / 2 };
}

/**
 * Issue #1323: the handles a "Connect selected" line uses, so it runs between
 * the two nodes' facing sides instead of from each node's first handle (with
 * null handles React Flow resolves both ends to `top`, so a line between two
 * stacked nodes loops round the upper one). The centres are compared and the
 * axis with the larger distance wins: horizontally the source uses `right`
 * and the target `left` when the target lies to the right, the reverse when
 * it lies to the left; vertically `bottom` and `top` when the target lies
 * below, the reverse when above. A tie, including two equal centres, takes
 * the vertical axis, and a target at the same height counts as below. A
 * network element has one handle, so its end always takes it, whichever role
 * it plays in the connection (the store later turns a device-to-element line
 * round so the device is the source).
 */
export function facingHandles(source: Node<CanvasNodeData>, target: Node<CanvasNodeData>): FacingHandles {
  const from = nodeCentre(source);
  const to = nodeCentre(target);
  const dx = to.x - from.x;
  const dy = to.y - from.y;
  let towardsTarget: SideHandleId;
  let towardsSource: SideHandleId;
  if (Math.abs(dx) > Math.abs(dy)) {
    towardsTarget = dx > 0 ? "right" : "left";
    towardsSource = dx > 0 ? "left" : "right";
  } else {
    towardsTarget = dy >= 0 ? "bottom" : "top";
    towardsSource = dy >= 0 ? "top" : "bottom";
  }
  return {
    sourceHandle: isNetworkElement(source) ? NETWORK_ELEMENT_HANDLE_ID : towardsTarget,
    targetHandle: isNetworkElement(target) ? NETWORK_ELEMENT_HANDLE_ID : towardsSource,
  };
}

// The name a node shows on the canvas: its device's name, its element's
// label, or its placeholder's template name. Issue #1784: read as the node
// components read them (canvasRecord, canvasText), so a node whose `data`,
// `element`, or name is null or absent, or of a type cabling refuses, is named
// as the canvas draws it.
export function nodeDisplayName(node: Node<CanvasNodeData>): string {
  const data = canvasRecord(node.data);
  if (isDeviceNode(node)) return canvasText(canvasRecord(data.device).name, UNNAMED_DEVICE_LABEL);
  if (isDynamicPlaceholder(node)) return canvasText(data.templateName, UNKNOWN_TEMPLATE_LABEL);
  if (isNetworkElement(node)) return canvasText(canvasRecord(data.element).label, UNNAMED_ELEMENT_LABEL);
  return UNKNOWN_DEVICE_LABEL;
}

/**
 * Issue #1323: the accessible name React Flow puts on a node's focusable
 * wrapper (`ariaLabel`), so a keyboard or screen reader user knows which node
 * has focus. React Flow gives the wrapper role "group", whose name never comes
 * from its content.
 */
export function nodeAccessibleName(node: Node<CanvasNodeData>): string {
  const name = nodeDisplayName(node);
  if (isDeviceNode(node)) return `Device ${name}`;
  if (isDynamicPlaceholder(node)) return `Dynamic placeholder ${name}`;
  if (isNetworkElement(node)) return `Network element ${name}`;
  return name;
}

// React Flow's own multi-selection key: Meta on macOS, Control elsewhere
// (`multiSelectionKeyCode`'s default, chosen by the same user agent test). The
// editor passes this value explicitly so the key it describes to the user and
// the key React Flow listens for cannot drift apart.
export function multiSelectionKey(
  userAgent: string = typeof navigator === "undefined" ? "" : navigator.userAgent,
): "Meta" | "Control" {
  return userAgent.includes("Mac") ? "Meta" : "Control";
}

/**
 * The keyboard help React Flow attaches to every focusable node through
 * aria-describedby (its `ariaLabelConfig`), extended with how to select a
 * second node, which "Connect selected" needs. The multi-selection key plus
 * Enter toggles: on a node already selected it takes the node out (React
 * Flow's handleNodeClick).
 */
export function nodeKeyboardHelp(key: "Meta" | "Control"): string {
  const keyName = key === "Meta" ? "Command" : "Control";
  return (
    "Press Enter or Space to select this node. " +
    `Hold ${keyName} and press Enter to add it to the selection, or to take it out. ` +
    "Arrow keys move a selected node. Press Delete to remove it and Escape to cancel."
  );
}

/**
 * The node help on a read-only canvas (an archived fork, a history preview or
 * diff). The editor turns off selecting, dragging, and deleting there, so
 * Enter, the arrow keys, and Delete do nothing, and the help promises none of
 * them.
 */
export const NODE_KEYBOARD_HELP_READ_ONLY =
  "This canvas is read-only: its nodes cannot be selected, moved, or removed.";
