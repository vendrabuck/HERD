import type { MouseEvent } from "react";
import { HELD_CONTROL_CLASS, holdControl, type HeldControlProps } from "@/hooks/useReadAfterAction";

/** The slice of a TanStack Query result the rule reads. */
export interface RowsQuery {
  /** The rows are the previous view's, kept while this view's request is out. */
  isPlaceholderData: boolean;
}

/** The page's search, exactly as typed: the two differ from a keystroke until the search is applied. */
export interface RowsSearch {
  /** The text the search box shows. */
  shown: string;
  /** The search the page's request carries. */
  applied: string;
}

export interface RowsOnScreen<Row> {
  /**
   * The rows do not answer the filters shown: the search box holds a text that
   * is not applied yet, or this view's request is still out (`loading`).
   */
  outdated: boolean;
  /** This view's request is still out, and the rows are the previous view's. */
  loading: boolean;
  /** There are rows to dim while `loading`, and to say in a status that the new ones are loading. */
  dimmed: boolean;
  /** An empty previous view: the page shows its loading state, not that nothing matches. */
  loadingInstead: boolean;
  /**
   * The only rows a selection or a bulk action may be taken from: the rows on
   * screen when they answer the filters shown, else none.
   */
  actionable: readonly Row[];
  /** For the box the rows stand in: dimmed and `aria-busy` while `loading`. */
  boxProps: { "aria-busy": boolean; className: string };
  /**
   * For each checkbox that selects a row, or every row: `aria-disabled` while
   * the rows are outdated, never `disabled`, so one with the focus keeps it.
   * Its handler goes through `whenCurrent`, which is what makes it inert.
   */
  checkboxProps: { "aria-disabled": true | undefined };
  /** `act`, or nothing while the rows are outdated. */
  whenCurrent: (act: () => void) => void;
  /**
   * The props of a row's own control that deletes, cancels, or releases what
   * the row stands for: held (`holdControl`) while the rows are outdated, or
   * while `held`, the page's own reason. It takes `rowActionClass`.
   */
  rowAction: <E extends MouseEvent<HTMLElement>>(
    held: boolean,
    onClick: (event: E) => void,
  ) => HeldControlProps<E>;
  /** A held control's classes, without its own dimming while outdated: `boxProps` dims the rows. */
  rowActionClass: string;
}

/**
 * THE rule for a list page whose rows can be selected for a bulk action
 * (issues #2226, #2252): no selection, bulk action, or destructive row action
 * is ever taken on rows that do not answer the filters shown. They do not in
 * two states, which follow each other when a search is typed:
 *
 * - From the first keystroke that makes the search box's text differ from the
 *   search applied, until it is applied (300 ms after the last keystroke). The
 *   rows are inert but look as before: nothing is loading yet, and a list that
 *   dimmed at once would flash at every pause in the typing.
 * - While the request for a changed filter, sort, or page is out (its
 *   automatic retry and a Retry included). The query then still holds the
 *   previous view's rows (`keepPreviousData`), and `isPlaceholderData` says
 *   so; they stay, dimmed and inert, and the page says that it is loading.
 *
 * A background read of the same view is neither, so it dims nothing and keeps
 * the selection.
 *
 * `rows` is undefined while the page has none to show. The page says that the
 * rows are loading in a `role="status"` outside the box `boxProps` goes on.
 */
export function rowsOnScreen<Row>(
  query: RowsQuery,
  rows: readonly Row[] | undefined,
  search: RowsSearch,
): RowsOnScreen<Row> {
  const loading = query.isPlaceholderData;
  const outdated = loading || search.shown !== search.applied;
  const count = rows?.length ?? 0;
  const dimmed = loading && count > 0;
  return {
    outdated,
    loading,
    dimmed,
    loadingInstead: loading && rows !== undefined && count === 0,
    actionable: outdated ? [] : (rows ?? []),
    boxProps: { "aria-busy": dimmed, className: `overflow-x-auto ${dimmed ? "opacity-50" : ""}` },
    checkboxProps: { "aria-disabled": outdated || undefined },
    whenCurrent: (act) => {
      if (!outdated) act();
    },
    rowAction: (held, onClick) => holdControl(outdated || held, onClick),
    rowActionClass: outdated ? "aria-disabled:cursor-not-allowed" : HELD_CONTROL_CLASS,
  };
}
