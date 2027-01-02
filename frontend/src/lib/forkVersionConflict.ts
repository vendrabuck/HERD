/**
 * What live edit says when a Commit is refused because the reservation's wiring was
 * committed again after its canvas was made (TOPO-UIFORK-20, issue #2387). The buttons are
 * the plain Save's (`topologySaveConflict`).
 */

export const NEWER_VERSION_TITLE = "A newer version was committed";

export function newerVersionText(version: number): string {
  return `v${version} of this reservation's wiring was committed after the canvas on this screen was made, so this Commit stored nothing. Reload puts v${version} on the canvas and drops the changes on this screen. Overwrite commits this canvas in place of v${version}.`;
}

export const OVERWRITE_RELEASES_LABEL = "Overwrite releases:";
export const OVERWRITE_RELEASES_NOTHING_TEXT = "Overwrite releases no line, route, or device.";

/** Before the names of the devices the refused Commit had already added. */
export const ALREADY_ADDED_LABEL =
  "Added to the reservation before this Commit was refused. Your next Commit from this editor takes off each one the canvas does not draw then:";

export function reloadedText(version: number): string {
  return `v${version} is on the canvas. The changes that were on this screen were dropped.`;
}
