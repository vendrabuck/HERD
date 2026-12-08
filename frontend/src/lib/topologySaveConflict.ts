/**
 * What the topology editor says when a Save is refused because the topology
 * changed after its canvas was read (TOPO-UI-37, issue #1813), and what it says
 * after a version Restore that got no usable answer (TOPO-UI-11).
 */

export const TOPOLOGY_CHANGED_TITLE = "Topology changed";

export const TOPOLOGY_CHANGED_TEXT =
  "This topology was saved, restored, renamed, or imported after this canvas was loaded, so Save stored nothing. Reload shows the stored canvas and drops the changes on this screen. Overwrite saves this canvas in place of the stored one.";

export const RELOAD_LABEL = "Reload";
export const OVERWRITE_LABEL = "Overwrite";
export const KEEP_EDITING_LABEL = "Keep editing";

/** A Reload whose read of the topology failed; the dialog stays open. */
export const RELOAD_FAILED_FALLBACK = "Could not read the topology again";

/** After a lost answer, the topology read again does not hold the version's canvas. */
export function restoreNotTakenText(versionNumber: number): string {
  return `Restore of v${versionNumber} did not take effect: the stored canvas is not v${versionNumber}'s. The canvas on screen was not changed.`;
}

/** After a lost answer, reading the topology again failed too. */
export function restoreAnswerLostText(versionNumber: number): string {
  return `No usable answer came back, so v${versionNumber} may have been restored, and the topology could not be read again. The canvas on screen was not changed; if the restore went through, Save will say the topology changed.`;
}

/**
 * Whether two JSON values are the same value: objects compared key by key
 * whatever their key order, arrays item by item in order. The restore check
 * compares the stored canvas with the version's canvas this way, since both
 * come back from cabling as JSON.
 */
export function sameJson(a: unknown, b: unknown): boolean {
  if (a === b) return true;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    return a.every((item, i) => sameJson(item, b[i]));
  }
  if (typeof a !== "object" || typeof b !== "object" || a === null || b === null) return false;
  const left = a as Record<string, unknown>;
  const right = b as Record<string, unknown>;
  const keys = Object.keys(left);
  if (keys.length !== Object.keys(right).length) return false;
  return keys.every((key) => Object.prototype.hasOwnProperty.call(right, key) && sameJson(left[key], right[key]));
}
