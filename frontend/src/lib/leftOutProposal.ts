import toast from "react-hot-toast";
import { nodeDisplayName } from "@/lib/canvasConnect";
import { splitProposalItems } from "@/lib/canvasNodes";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import type { CanvasData } from "@/types/topology.types";

// A canvas stored before issue #2228 can hold items marked as an AI proposal's. The load
// leaves them out with every line on them (`hydrateAndLoadCanvas`), except a device the
// reservation holds, and this says so, because something a person made can go with them:
// a line drawn to one of them after a reload carries no mark; and a booking of a topology
// is refused while its stored canvas names a device the booking leaves out.

/** Where the canvas is opened: what stores it next, if anything does. */
export type LeftOutPlace = "topology" | "reservation" | "as-built";

// Who may open a topology may not always save it (TOPO-EDIT-1, TOPO-EDIT-4); anyone who
// may open it may clone it, and the clone is theirs to save. A reservation that has not
// started takes the canvas stored when it starts, so a save without a device it holds
// would start it without that device's lines.
const NEXT_STEP: Record<LeftOutPlace, string> = {
  topology:
    " Add back any you want to keep, and save the topology before you reserve it, or before a" +
    " reservation you already have of it starts." +
    " If you cannot save it, clone it, then save and reserve the clone.",
  reservation: " Add back any you want to keep before the next Commit, which stores the canvas as shown.",
  "as-built": "",
};

const TOAST_ID = "left-out-proposal";

/** How many devices and elements, and how many lines, the message names before "and N more". */
export const LEFT_OUT_SHOWN = 10;

function firstOf(names: string[]): string {
  const rest = names.length - LEFT_OUT_SHOWN;
  return [...names.slice(0, LEFT_OUT_SHOWN), ...(rest > 0 ? [`and ${rest} more`] : [])].join(", ");
}

/**
 * The sentences for the items the load of `stored` left out, or null when it left out
 * none. `heldDeviceIds` is what that load was given. "Marked as" and not "came from":
 * the mark is all that is known, since a version preview once carried it too.
 */
export function leftOutProposalText(
  stored: CanvasData | null | undefined,
  place: LeftOutPlace,
  heldDeviceIds?: readonly string[],
): string | null {
  const { nodes, leftOut, leftOutLines } = splitProposalItems(stored, heldDeviceIds);
  const nameOf = new Map(nodes.map((node) => [node.id, isolated(nodeDisplayName(node))]));
  const lines = new Set(leftOutLines.map((e) => `${nameOf.get(e.source)} to ${nameOf.get(e.target)}`));
  const said: string[] = [];
  if (leftOut.length > 0) {
    const extent = nodes.length === 0 ? "which held nothing else" : "with every line on them";
    said.push(
      `Left off the canvas, ${extent}: ${firstOf(leftOut.map((n) => isolated(nodeDisplayName(n))))}.`,
    );
  }
  if (lines.size > 0) said.push(`Lines left off the canvas: ${firstOf([...lines])}.`);
  if (said.length === 0) return null;
  return `${said.join(" ")} They were marked as part of an AI proposal that was never accepted.${NEXT_STEP[place]}`;
}

/**
 * Shows them, until dismissed, when the load of `stored` left something out, and takes
 * down the message of the canvas before it when this one left nothing out. One id, so one
 * message stands: that of the canvas opened last.
 */
export function toastLeftOutProposal(
  stored: CanvasData | null | undefined,
  place: LeftOutPlace,
  heldDeviceIds?: readonly string[],
): void {
  const text = leftOutProposalText(stored, place, heldDeviceIds);
  if (text === null) dismissLeftOutProposal();
  else toastErrorUntilDismissed(text, { id: TOAST_ID, className: BREAK_ANYWHERE_CLASS });
}

/** Takes the message down: its canvas is no longer the one on screen. */
export function dismissLeftOutProposal(): void {
  toast.dismiss(TOAST_ID);
}
