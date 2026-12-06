/**
 * Reads of stored canvas values for drawing (issue #1784).
 *
 * A stored canvas can hold any JSON value where the editor expects an object
 * or a text: cabling's check accepts null or an absent key at every part it
 * names, and does not judge the parts it does not name (a placeholder's
 * template fields, a line's `members`, an element's `attrs`), and a canvas
 * imported, saved through the API, or written before a check existed may hold
 * anything. A node or line component, or a page helper that names a node,
 * reads such a part through these two, so no stored value fails the render.
 */

/**
 * `value` itself when it is an object that is not an array, otherwise an empty
 * object: a `data`, `data.element`, or `data.device` that is null, absent, a
 * string, a number, a boolean, or an array reads as holding nothing.
 */
export function canvasRecord(value: unknown): Readonly<Record<string, unknown>> {
  return typeof value === "object" && value !== null && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

/**
 * Stored text as React can draw it: a string as itself, a finite number or a
 * boolean as its text, and anything else (null, absent, an object, an array,
 * a number that is not finite) as `fallback`.
 */
export function canvasText(value: unknown, fallback: string): string {
  if (typeof value === "string") return value;
  if ((typeof value === "number" && Number.isFinite(value)) || typeof value === "boolean") return String(value);
  return fallback;
}

/** The name a device node shows when its stored device holds no name to draw. */
export const UNNAMED_DEVICE_LABEL = "Unnamed device";

/** The name a network element shows when its stored element holds no label to draw. */
export const UNNAMED_ELEMENT_LABEL = "Unnamed element";

/** The name a dynamic placeholder shows when it holds no template name to draw. */
export const UNKNOWN_TEMPLATE_LABEL = "Unknown template";
