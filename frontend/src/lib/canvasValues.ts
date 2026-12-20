import type { XYPosition } from "@xyflow/react";

/**
 * Reads of stored canvas values for drawing (issue #1784).
 *
 * Cabling's check (TOPO-SHAPE-1) refuses, on write and on read, a canvas whose
 * named parts have the wrong type: a node's `data`, `data.device`, or
 * `data.element` that is not an object, and a label, device field, element
 * field, or line field it names that is not a string. So what reaches the
 * editor from cabling at those parts is an object, a string, null, or nothing;
 * the parts it does not name (a placeholder's template fields, a line's
 * `members`, `status`, `pathHopCount`, and `serverInvalidReason`, an
 * element's `attrs`, `isProposal`) can hold any JSON value. A node or line
 * component, or a page helper that names a node, reads such a part through
 * these, so null, an absent key, or any value at an unnamed part draws with a
 * fallback. The fallbacks for a wrong type at a named part are a second line
 * behind that check: no canvas the editor loads from cabling holds one.
 */

/** True for an object that is not an array (null is not an object here). */
export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** True for a number that is not NaN or an infinity. */
export function isFiniteNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

/**
 * `value` itself when it is an object that is not an array, otherwise an empty
 * object: a `data`, `data.element`, or `data.device` that is null, absent, a
 * string, a number, a boolean, or an array reads as holding nothing.
 */
export function canvasRecord(value: unknown): Readonly<Record<string, unknown>> {
  return isRecord(value) ? value : {};
}

/**
 * Stored text as React can draw it: a string as itself, a finite number or a
 * boolean as its text, and anything else (null, absent, an object, an array,
 * a number that is not finite) as `fallback`.
 */
export function canvasText(value: unknown, fallback: string): string {
  if (typeof value === "string") return value;
  if (isFiniteNumber(value) || typeof value === "boolean") return String(value);
  return fallback;
}

/** The name a device node shows when its stored device holds no name to draw. */
export const UNNAMED_DEVICE_LABEL = "Unnamed device";

/**
 * The words that stand where a device's name belongs when no name for it can
 * be had: a canvas node with no device, or a device id the text's name source
 * does not hold (issue #2140). An id never stands in a name's place.
 */
export const UNKNOWN_DEVICE_LABEL = "Unknown device";

/** The name a network element shows when its stored element holds no label to draw. */
export const UNNAMED_ELEMENT_LABEL = "Unnamed element";

/** The name a dynamic placeholder shows when it holds no template name to draw. */
export const UNKNOWN_TEMPLATE_LABEL = "Unknown template";

/**
 * A stored node position as React Flow can place it: `value` itself when it
 * is an object, not a list, whose `x` and `y` are finite numbers, otherwise
 * `{ x: 0, y: 0 }`. Cabling does not judge a node's `position`, and React Flow
 * fails its render on one that is null or holds anything else.
 */
export function canvasPosition(value: unknown): XYPosition {
  const at = canvasRecord(value);
  return isFiniteNumber(at.x) && isFiniteNumber(at.y) ? (value as XYPosition) : { x: 0, y: 0 };
}
