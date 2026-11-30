import type { MouseEvent } from "react";

/**
 * Row navigation on list pages (issue #1317). The keyboard and assistive
 * technology path to a row's destination is a real control in the row's
 * primary cell: a `<Link>` when the destination is a route, a `<button>` when
 * it opens a dialog. A click anywhere else on the row is a MOUSE CONVENIENCE
 * only, and it must never run for a click that started on an interactive
 * child: that child (the name link, a checkbox, a row action) already handles
 * its own click, so running the row handler too would navigate twice or
 * swallow the child's action.
 */

const INTERACTIVE_SELECTOR = [
  "a[href]",
  "button",
  "input",
  "select",
  "textarea",
  "label",
  "summary",
  "dialog",
  "[role='button']",
  "[role='link']",
  "[role='checkbox']",
  "[role='switch']",
  "[role='menuitem']",
  "[role='tab']",
  "[role='combobox']",
  "[role='option']",
  "[contenteditable='true']",
].join(", ");

/** Classes for the primary-cell link or button: focus ring per the HERD design tokens. */
export const ROW_PRIMARY_CONTROL_CLASS =
  "rounded-sm hover:underline focus:outline-none focus:ring-2 focus:ring-blue-500";

/**
 * True when the click started on an interactive element inside the row (not
 * the row itself). A target that is not an Element (a text node in some
 * synthetic events) is resolved through its parent.
 */
export function isInteractiveChildClick(event: MouseEvent<HTMLElement>): boolean {
  const row = event.currentTarget;
  let target: Node | null = event.target as Node | null;
  if (target && !(target instanceof Element)) target = target.parentElement;
  if (!(target instanceof Element)) return false;
  const hit = target.closest(INTERACTIVE_SELECTOR);
  return hit !== null && hit !== row && row.contains(hit);
}

/**
 * Wraps a row's mouse handler so it ignores clicks on interactive children.
 * Use as `<tr onClick={rowClick(() => navigate(to))}>`.
 */
export function rowClick(open: () => void) {
  return (event: MouseEvent<HTMLElement>) => {
    if (isInteractiveChildClick(event)) return;
    open();
  };
}

/** Longest purpose, in code points, carried into a reservation row's control name. */
export const RESERVATION_NAME_PURPOSE_MAX = 60;

/**
 * Accessible name for the Reservations row's open button (issue #1317). It
 * STARTS with the visible short id (WCAG 2.5.3, so speech input can say what
 * it sees), then says what the button does, then the purpose when there is
 * one, whitespace collapsed and cut to RESERVATION_NAME_PURPOSE_MAX code
 * points with "..." so a long purpose does not flood a screen reader.
 */
export function reservationOpenLabel(shortId: string, purpose: string | null | undefined): string {
  const base = `${shortId}, open reservation`;
  const cut = shortPurpose(purpose);
  return cut ? `${base}: ${cut}` : base;
}

/** The purpose, whitespace collapsed and cut to RESERVATION_NAME_PURPOSE_MAX code points, or "". */
function shortPurpose(purpose: string | null | undefined): string {
  const text = (purpose ?? "").replace(/\s+/g, " ").trim();
  const points = Array.from(text);
  return points.length > RESERVATION_NAME_PURPOSE_MAX
    ? `${points.slice(0, RESERVATION_NAME_PURPOSE_MAX - 3).join("").trimEnd()}...`
    : text;
}

/**
 * Names one reservation in a row's confirm (issue #1331 review): the short id
 * the row shows, then its purpose in quotes, cut as in `reservationOpenLabel`,
 * when it has one. A list that refreshes can reorder its rows while a confirm
 * is open, so the confirm says which reservation it acts on.
 */
export function reservationConfirmName(shortId: string, purpose: string | null | undefined): string {
  const cut = shortPurpose(purpose);
  return cut ? `${shortId} ("${cut}")` : shortId;
}
