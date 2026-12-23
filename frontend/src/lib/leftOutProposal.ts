import { nodeDisplayName } from "@/lib/canvasConnect";
import { splitProposalItems } from "@/lib/canvasNodes";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { CanvasData } from "@/types/topology.types";

// A canvas stored before issue #2228 can hold devices and network elements of an
// AI proposal nobody accepted. The load leaves them out with every line on them
// (`hydrateAndLoadCanvas`), and this says so, because something a person made can go
// with them: a line drawn to one of them after a reload carries no mark and was
// wired; a reservation can hold one of the devices from an earlier Commit, and the
// next one takes it off; and a booking of a topology is refused while its stored
// canvas names a device the booking leaves out.

/** Where the canvas is opened: what stores it next, if anything does. */
export type LeftOutPlace = "topology" | "reservation" | "as-built";

const NEXT_STEP: Record<LeftOutPlace, string> = {
  topology: " Add back any you want to keep, and save the topology before you reserve it.",
  reservation: " Add back any you want to keep before the next Commit, which stores the canvas as shown.",
  "as-built": "",
};

/** The sentence for the items left out of `stored`, or null when none was. */
export function leftOutProposalText(stored: CanvasData | null | undefined, place: LeftOutPlace): string | null {
  const names = splitProposalItems(stored).leftOut.map((node) => isolated(nodeDisplayName(node)));
  if (names.length === 0) return null;
  return (
    `Left off the canvas, with every line on them: ${names.join(", ")}. ` +
    `They came from an AI proposal that was never accepted.${NEXT_STEP[place]}`
  );
}

/** Shows that sentence, until dismissed, when the load of `stored` left something out. */
export function toastLeftOutProposal(stored: CanvasData | null | undefined, place: LeftOutPlace): void {
  const text = leftOutProposalText(stored, place);
  if (text !== null) toastErrorUntilDismissed(text, { className: BREAK_ANYWHERE_CLASS });
}
