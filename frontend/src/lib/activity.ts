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

/**
 * How the reserved hours are counted (RES-ACTIVITY-7), said under the figure on
 * the Details tab: each device counts every UTC hour its measured window meets,
 * which ends now on a running booking, and a begun hour counts whole. So two
 * devices in the first UTC hour of a two-hour booking read "0 of 2", one hour
 * each, though the booking holds them for two hours (the newcomer walk, 2026-12-17).
 */
export const RESERVED_HOURS_SENTENCE =
  "Reserved hours count each device once for every UTC clock hour the measured booking has reached so far. An hour that has begun counts in full.";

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
 * The label of a cancelled reservation's measured hours (owner decision on issue
 * #1974). They count up to the earlier of the booked end and the recorded cancel
 * (a cancel made before cancels were recorded, or after the booked end, counts to
 * the booked end), and HERD does not record whether the reservation was ever
 * active, so the label says they may have been held and never activated.
 */
export const CANCELLED_HELD_TEXT =
  "Cancelled: these hours count up to the booked end or the recorded cancel, whichever came first, and may have been held without ever being activated.";

/** The list cell's short line for a cancelled reservation's measured hours. */
export const CANCELLED_HELD_SHORT = "Cancelled; may never have been activated";

/**
 * The Reporting section's sentence for the Of which cancelled column: a part of
 * Reserved, never to be added to it.
 */
export const REPORT_CANCELLED_SENTENCE =
  "Of which cancelled is the part of Reserved that belongs to cancelled reservations, counted up to the booked end or the recorded cancel, whichever came first; those hours may have been held without ever being activated.";
