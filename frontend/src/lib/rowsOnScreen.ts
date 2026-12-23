/** The slice of a TanStack Query result the rule reads. */
export interface RowsQuery {
  /** The rows are the previous view's, kept while this view's request is out. */
  isPlaceholderData: boolean;
}

export interface RowsOnScreen<Row> {
  /** The rows do not answer the filters, sort, or page applied: this view's request is still out. */
  outdated: boolean;
  /** There are outdated rows to dim, and to say in a status that the new ones are loading. */
  dimmed: boolean;
  /** An empty previous view: the page shows its loading state, not that nothing matches. */
  loadingInstead: boolean;
  /**
   * The only rows a selection or a bulk action may be taken from: the rows on
   * screen when they answer the filters applied, else none.
   */
  actionable: readonly Row[];
  /** For the box the rows stand in: dimmed and `aria-busy` while its rows are outdated. */
  boxProps: { "aria-busy": boolean; className: string };
  /**
   * For each checkbox that selects a row, or every row: `aria-disabled` while
   * the rows are outdated, never `disabled`, so one with the focus keeps it.
   * Its handler goes through `whenCurrent`, which is what makes it inert.
   */
  checkboxProps: { "aria-disabled": true | undefined };
  /** `act`, or nothing while the rows are outdated. */
  whenCurrent: (act: () => void) => void;
}

/**
 * THE rule for a list page whose rows can be selected for a bulk action
 * (issues #2226, #2252): the rows on screen answer the filters applied, or the
 * page is visibly loading, and no selection or bulk action is ever taken on
 * rows that do not. While the request for a changed filter, sort, or page is
 * out (its automatic retry and a Retry included) the query still holds the
 * previous view's rows (`keepPreviousData`), and `isPlaceholderData` says so;
 * they stay, dimmed and inert. A background read of the same view is not
 * placeholder data, so it dims nothing and keeps the selection.
 *
 * `rows` is undefined while the page has none to show. The page says that the
 * rows are loading in a `role="status"` outside the box `boxProps` goes on.
 */
export function rowsOnScreen<Row>(query: RowsQuery, rows: readonly Row[] | undefined): RowsOnScreen<Row> {
  const outdated = query.isPlaceholderData;
  const count = rows?.length ?? 0;
  const dimmed = outdated && count > 0;
  return {
    outdated,
    dimmed,
    loadingInstead: outdated && rows !== undefined && count === 0,
    actionable: outdated ? [] : (rows ?? []),
    boxProps: { "aria-busy": dimmed, className: `overflow-x-auto ${dimmed ? "opacity-50" : ""}` },
    checkboxProps: { "aria-disabled": outdated || undefined },
    whenCurrent: (act) => {
      if (!outdated) act();
    },
  };
}
