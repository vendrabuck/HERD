import { useState } from "react";
import { loadState, type LoadableQuery } from "@/lib/loadState";

/** What a page does with one filter value that is checked against a list it loads. */
export interface CheckedFilter {
  /**
   * What the filter object of a save carries and the select shows: the value itself
   * until a loaded list says it is gone, then "".
   */
  keep: string;
  /** What to send: the value once a loaded list has it, "" (All) before that and otherwise. */
  applied: string;
  /**
   * The list is still loading, so whether the value applies is not known: the
   * page shows its loading state and none of the rows it may already hold.
   */
  pending: boolean;
  /** The list could not be read, and has not been read since. */
  listFailed: boolean;
}

export interface FilterCheck<T> {
  /** Whether the loaded list has the value. */
  has: (list: T, value: string) => boolean;
  /** `loadState`'s predicate: whether the answer is a list at all. */
  isValid: (list: T) => boolean;
  /** Values that are no entry of the list and need no check, such as "none". */
  unchecked?: readonly string[];
}

/**
 * The ONE rule for a saved filter value that names an entry of a loaded list
 * (issue #2226): it is dropped, from the request and from the filter object a save
 * carries, only after a successful read shows the list does not have it. The stored
 * value stays even then, since a save of another filter does not name this one
 * (OPS-PREF-15). A list that is
 * loading or failed says nothing about the value, so `keep` holds it while
 * `applied` leaves it out. "" (All) needs no check, so an explicit All and
 * Clear filters erase the value whatever state the list is in.
 */
export function checkFilter<T>(
  value: string,
  list: LoadableQuery<T>,
  { has, isValid, unchecked = [] }: FilterCheck<T>,
): CheckedFilter {
  const state = loadState(list, undefined, isValid);
  const listFailed = state === "error";
  if (value === "" || unchecked.includes(value)) {
    return { keep: value, applied: value, pending: false, listFailed };
  }
  if (state !== "loaded") {
    return { keep: value, applied: "", pending: state === "loading", listFailed };
  }
  const checked = has(list.data as T, value) ? value : "";
  return { keep: checked, applied: checked, pending: false, listFailed };
}

/** `CheckedFilter` with the reason the list could not be read. */
export interface PageCheckedFilter extends CheckedFilter {
  listError: unknown;
}

/**
 * `checkFilter` for a page, with the two things that depend on what came before.
 *
 * A failed list stays failed, with its reason, until it is read: TanStack Query
 * puts a query that never loaded back to pending on every refetch (a Retry, a
 * return to the window), and the rows on screen are still unfiltered then.
 *
 * A saved value also starts to apply without a click, when a Retry succeeds.
 * `onAppliedChange` runs on every change of what is applied, so the page can
 * restart its view. It is called while rendering, so it may only set the
 * calling component's own state.
 */
export function useCheckedFilter<T>(
  value: string,
  list: LoadableQuery<T> & { error: unknown },
  check: FilterCheck<T>,
  onAppliedChange: () => void,
): PageCheckedFilter {
  const [failure, setFailure] = useState<{ error: unknown } | null>(null);
  const state = loadState(list, undefined, check.isValid);
  if (state === "error" && (failure === null || failure.error !== list.error)) {
    setFailure({ error: list.error });
  } else if (state === "loaded" && failure !== null) {
    setFailure(null);
  }
  const stillFailed = state === "loading" && failure !== null;
  const read: LoadableQuery<T> = stillFailed ? { data: undefined, isError: true } : list;
  const result = checkFilter(value, read, check);
  const [lastApplied, setLastApplied] = useState(result.applied);
  if (lastApplied !== result.applied) {
    setLastApplied(result.applied);
    onAppliedChange();
  }
  return { ...result, listError: stillFailed ? failure.error : list.error };
}
