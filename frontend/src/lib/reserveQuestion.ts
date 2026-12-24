/**
 * What Reserve Topology says when the canvas on screen is not the saved topology
 * (TOPO-UI-9, issue #2343). The server checks and copies the saved one, so nothing is
 * booked until the two agree on what a booking takes (`bookingDiffers`).
 */

import { isolated } from "@/lib/operatorText";

export const SAVE_TO_RESERVE_TITLE = "Save before you reserve?";
export const SAVE_TO_RESERVE_TEXT =
  "The canvas on screen is not the saved topology. A reservation gets the devices, lines, and routes of the saved one.";
export const SAVE_AND_RESERVE_LABEL = "Save and reserve";

/** For a person who may not save the topology (TOPO-EDIT-1): never a save that is refused. */
export const CLONE_TO_RESERVE_TITLE = "You cannot save this topology";
export const CLONE_TO_RESERVE_TEXT =
  "The canvas on screen is not the saved topology, and a reservation gets the devices, lines, and routes of the saved one. Only the person who created this topology or an admin can save it. Clone it to keep this canvas as a topology of your own, then reserve the clone.";
/** Added only when a reload lets the person reserve (`isReservableAsSaved`). */
export const RELOAD_TO_RESERVE_TEXT = "To reserve the saved one instead, reload the page first.";
export const CLONE_LABEL = "Clone topology";

/** The check before Create could not read the saved topology, so nothing was booked. */
export const SAVED_TOPOLOGY_UNREAD_TEXT =
  "Nothing was reserved, because the saved topology could not be read. Try again.";

const NAME_MAX_LENGTH = 100; // cabling's NAME_MAX_LENGTH, counted in characters
const COPY_SUFFIX = " (copy)";

/** The clone's name, as the Topologies page suggests it, cut to what cabling takes. */
export function cloneNameOf(name: string): string {
  return [...name].slice(0, NAME_MAX_LENGTH - COPY_SUFFIX.length).join("") + COPY_SUFFIX;
}

export function clonedToReserveText(name: string, hadPlaceholders: boolean): string {
  return (
    `Topology cloned as ${isolated(name)}, with this canvas. You can reserve it from here.` +
    (hadPlaceholders ? " Dynamic placeholders are not saved; add them again before you reserve." : "")
  );
}

/**
 * The clone was made and its save failed. A lost answer may hide a save that was stored, so
 * both canvases the clone may hold are named. `isCanvasHere`: the person is still in the
 * editor whose canvas was to be saved.
 */
export function clonedWithoutCanvasText(name: string, isCanvasHere: boolean): string {
  return (
    `Topology cloned as ${isolated(name)}, but saving the canvas in it was not confirmed. The clone holds either that canvas or the topology as it was last saved. ` +
    (isCanvasHere
      ? "Open it in another tab to see before you clone again: this page still has the canvas."
      : "Open it to see before you clone again.")
  );
}
