import { useState, type MouseEvent } from "react";

/** The slice of a TanStack Query result the rule reads. */
export interface ReadableQuery {
  isFetching: boolean;
  dataUpdatedAt: number;
}

/**
 * THE rule for a view that acts on a list it reads (issues #1782, #1799): it
 * is waiting for the read its own action started, so its controls must not
 * act on what it shows, exactly when
 *
 *   an action succeeded at `succeededAt` (the time the page reported it), AND
 *   the query is fetching, AND
 *   the data it shows was stored no later than that success
 *   (`dataUpdatedAt <= succeededAt`).
 *
 * The mutation hooks read the list again on a success without waiting for
 * that read, so from the success until the read lands the view still shows
 * the old rows. When the read lands the query stops fetching, so the view is
 * not waiting, and its `dataUpdatedAt` is later than the success, so no later
 * fetch makes it wait; when the read fails the query stops fetching too, and
 * the view is not waiting (the page shows its load error). A fetch with no
 * success reported before it (a window-focus or reconnect refetch, a mount
 * over a stale cache, a page or filter change, an invalidation by another
 * component) never makes the view wait. Three cases make it wait wider,
 * never narrower: a later fetch while the data is still the one from before
 * the success (the read after it failed) waits too, since the view still
 * shows the old rows; a page or filter change after a success, whose new
 * query has no data of its own yet, waits until its first read lands; and
 * equal times count as before the success, so after a read that landed in
 * the same millisecond as the success (or under a clock that does not move)
 * a later fetch waits until it lands.
 */
export function isWaitingForRead(query: ReadableQuery, succeededAt: number | null): boolean {
  return succeededAt !== null && query.isFetching && query.dataUpdatedAt <= succeededAt;
}

/**
 * The classes a held control adds so it looks unavailable while it waits.
 * `aria-disabled` makes assistive technology announce it as unavailable.
 */
export const HELD_CONTROL_CLASS = "aria-disabled:opacity-50 aria-disabled:cursor-not-allowed";

/** A control's held props: see `ReadAfterAction.hold`. */
export interface HeldControlProps<E> {
  "aria-disabled": true | undefined;
  onClick: (event: E) => void;
}

/**
 * The props for a control that must not act while `held`: `aria-disabled`,
 * never `disabled`, so a control that holds focus keeps it (the precedent is
 * LoadError's Retry and the notification bell's Delete), and a click, which
 * Enter and Space also send, that does nothing while held: the handler is not
 * called, and the click neither reaches an ancestor's handler (a row that
 * opens on a click) nor does a default action, as a `disabled` control's
 * click would not. The control adds `HELD_CONTROL_CLASS` to look unavailable.
 */
export function holdControl<E extends MouseEvent<HTMLElement>>(
  held: boolean,
  onClick: (event: E) => void,
): HeldControlProps<E> {
  return {
    "aria-disabled": held || undefined,
    onClick: (event) => {
      if (!held) {
        onClick(event);
        return;
      }
      event.preventDefault();
      event.stopPropagation();
    },
  };
}

export interface ReadAfterAction {
  /** `isWaitingForRead` for the query, with the page's latest reported success. */
  waiting: boolean;
  /** Report that an action on the list succeeded: call it when the mutation has resolved. */
  succeeded: () => void;
  /** `holdControl(waiting, onClick)`: the props for a control that acts on the list. */
  hold: <E extends MouseEvent<HTMLElement>>(onClick: (event: E) => void) => HeldControlProps<E>;
}

/**
 * The ONE helper a list page uses to keep its controls from acting on the
 * rows it showed before its own action succeeded (see `isWaitingForRead`).
 * The page passes its list query, calls `succeeded()` after each action that
 * changes rows it shows, and spreads `hold(onClick)` on each control that
 * acts on a row (or passes `waiting` where a control is replaced rather than
 * held, as a transfer list shows Loading).
 */
export function useReadAfterAction(query: ReadableQuery): ReadAfterAction {
  const [succeededAt, setSucceededAt] = useState<number | null>(null);
  const waiting = isWaitingForRead(query, succeededAt);
  return {
    waiting,
    succeeded: () => setSucceededAt(Date.now()),
    hold: (onClick) => holdControl(waiting, onClick),
  };
}
