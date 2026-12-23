import { useState } from "react";
import { loadState, type LoadableQuery } from "@/lib/loadState";

/** What a page does with one filter value that is checked against a list it loads. */
export interface CheckedFilter {
  /** What to save: the value itself until a loaded list says it is gone, then "". */
  keep: string;
  /** What to send: the value once a loaded list has it, "" (All) before that and otherwise. */
  applied: string;
  /** The list is still loading: hold the rows, as a page does for its own first read. */
  pending: boolean;
  /** The list could not be read. */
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
 * (issue #2226): it is dropped, from the request and from what is saved, only
 * after a successful read shows the list does not have it. A list that is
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

/**
 * `checkFilter` for a page: a saved value also starts to apply without a click,
 * when a Retry succeeds, and `onAppliedChange` runs on every change of what is
 * applied so the page can go back to its first page. It is called while
 * rendering, so it may only set the calling component's own state.
 */
export function useCheckedFilter<T>(
  value: string,
  list: LoadableQuery<T>,
  check: FilterCheck<T>,
  onAppliedChange: () => void,
): CheckedFilter {
  const result = checkFilter(value, list, check);
  const [lastApplied, setLastApplied] = useState(result.applied);
  if (lastApplied !== result.applied) {
    setLastApplied(result.applied);
    onAppliedChange();
  }
  return result;
}
