/**
 * What the topology editor says when a Save is refused because the topology
 * changed after its canvas was read (TOPO-UI-37, issue #1813), and what it says
 * after a Save (TOPO-UI-42) or a version Restore (TOPO-UI-11) that got no usable
 * answer.
 */

import { isolated } from "@/lib/operatorText";

export const TOPOLOGY_CHANGED_TITLE = "Topology changed";

export const TOPOLOGY_CHANGED_TEXT =
  "This topology was saved, restored, renamed, or imported after this canvas was loaded, so Save stored nothing. Reload shows the stored canvas and drops the changes on this screen. Overwrite saves this canvas in place of the stored one.";

export const RELOAD_LABEL = "Reload";
export const OVERWRITE_LABEL = "Overwrite";
export const KEEP_EDITING_LABEL = "Keep editing";

/**
 * A Save refused with 409 `topology_changed` whose answer came back after a
 * landing (a Restore, a Reload) replaced the canvas on screen while it was out
 * (TOPO-UI-37, issue #1887). The dialog would offer Overwrite with a canvas
 * the Save never sent, so the editor shows this toast instead.
 */
export const SAVE_REFUSED_AFTER_LANDING_TEXT =
  "That Save stored nothing; the canvas on screen was replaced before its answer came back.";

/** A Reload whose read of the topology failed; the dialog stays open. */
export const RELOAD_FAILED_FALLBACK = "Could not read the topology again";

/**
 * After a lost answer, the topology read again does not hold the version's canvas.
 * That read may land before cabling commits a restore it is still working on, or
 * after another writer replaced the restored canvas, so the text says only what
 * the read showed, and what is still safe: the next Save names the revision the
 * screen was read at, which a later restore moves.
 */
export function restoreNotTakenText(versionNumber: number): string {
  return `Restore of v${versionNumber} was not stored when the topology was read again, and it may still be applied. The canvas on screen was not changed; if the restore is applied, Save will say the topology changed instead of replacing it. Open History again to check the version list before restoring v${versionNumber} again.`;
}

/** After a lost answer, reading the topology again failed too. */
export function restoreAnswerLostText(versionNumber: number): string {
  return `No usable answer came back, so v${versionNumber} may have been restored, and the topology could not be read again. The canvas on screen was not changed; if the restore went through, Save will say the topology changed.`;
}

/**
 * After a Save whose answer was lost and that was not found stored. As for a Restore,
 * one read shows only what is stored at that moment. Both texts hold too when a landing
 * (a Restore, a Reload) replaced the canvas the Save sent while it was out: they speak of
 * what the Save did to the screen, and the next Save names the revision on screen.
 */
export const SAVE_UNCONFIRMED_TEXT = {
  "not stored":
    "The topology was read again and did not hold this save. The save may be stored after that read, or may have been stored before it and then replaced. It changed nothing on this screen. You can save again: if the topology changed in the meantime, Save says so instead of replacing it.",
  unread:
    "No usable answer came back, so the topology may have been saved, and it could not be read again. The save changed nothing on this screen. You can save again: if the topology changed in the meantime, Save says so instead of replacing it.",
} as const;

/**
 * The same for a person who left the editor before the answer: there is no screen it
 * speaks of and nothing to save again, so it names the topology and where to look.
 */
export function saveUnconfirmedAfterLeavingText(name: string): string {
  return `No usable answer came back to your save of ${isolated(name)}, so it is not known to be stored. Open the topology to see whether it holds your changes.`;
}

/** The toast of `SAVE_UNCONFIRMED_TEXT`, which the next Save of that topology takes down. */
export const saveUnconfirmedToastId = (topologyId: string) => `topology-save-unconfirmed-${topologyId}`;

/**
 * THE equality of a stored canvas and the one a write sent: the same JSON value, once
 * the sent one is what its JSON text says (a key whose value is undefined is not in it).
 * Exact, since cabling stores a canvas as it was sent: it only takes out of a node's
 * `data.device` the keys outside its allowlist (TOPO-STRIP-1), which the editor sends
 * none of (TOPO-STRIP-6).
 */
export function isStoredCanvas(stored: unknown, sent: unknown): boolean {
  const text = JSON.stringify(sent);
  return text !== undefined && sameJson(stored, JSON.parse(text));
}

/**
 * Whether two JSON values are the same value: objects compared key by key
 * whatever their key order, arrays item by item in order.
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
