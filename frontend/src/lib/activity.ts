/**
 * Reserved against active device-hours through HERD (issue #1946): the wording
 * every surface that shows the figure uses, in one place, so the list, the
 * reservation's Details tab, and the Reporting page say the same thing.
 */

/** The figure as a sentence: A of R device-hours had activity through HERD. */
export function activitySentence(active: number, reserved: number): string {
  return `${active} of ${reserved} device-hours had activity through HERD`;
}

/** The list cell's short form of the figure. */
export function activityCellText(active: number, reserved: number): string {
  return `${active} of ${reserved} h`;
}

/** What HERD sees and does not see, said wherever the figure is shown. */
export const ACTIVITY_SCOPE_SENTENCE =
  "HERD sees only actions taken through HERD; sessions opened directly on a device are not seen.";

/**
 * Since when the figure counts, in the viewer's local date, then the scope
 * sentence; the scope sentence alone when the ledger start is unknown.
 */
export function measuredSinceText(since: string | null | undefined): string {
  if (!since) return ACTIVITY_SCOPE_SENTENCE;
  return `Measured since ${new Date(since).toLocaleDateString()}. ${ACTIVITY_SCOPE_SENTENCE}`;
}

/**
 * The label of a cancelled reservation's hours (owner decision on issue #1974):
 * they run to the cancel, and HERD does not record whether the reservation was
 * ever active, so the label says when they were held and never activated.
 */
export const CANCELLED_HELD_TEXT =
  "Cancelled: these hours run to the cancel. If the reservation was cancelled before it became active, they were held and never activated.";

/** The list cell's short line for a cancelled reservation's measured hours. */
export const CANCELLED_HELD_SHORT = "Held to the cancel";

/** The Reporting section's sentence for the cancelled column. */
export const REPORT_CANCELLED_SENTENCE =
  "Cancelled hours are the reserved hours of reservations cancelled after their start, counted to the cancel; a reservation cancelled before it became active held them and never activated.";
