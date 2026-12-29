import { useState } from "react";
import { loadState, type LoadableQuery } from "@/lib/loadState";

/**
 * A read as the person knows it (issue #2226): one that failed stays failed,
 * with its reason, until it is read. TanStack Query puts a query that never
 * loaded back to pending on every new attempt (a poll, a Retry, a return to the
 * window), so a screen that follows the query alone takes its error away and
 * puts it back each time.
 *
 * `of` names the thing that is read. A failure is held only for the thing it
 * was a failure of: when `of` changes, the read starts again as `loading`.
 */
export function useHeldFailure<T>(
  query: LoadableQuery<T> & { error: unknown },
  isValid?: (data: T) => boolean,
  of = "",
): LoadableQuery<T> & { error: unknown } {
  const [failure, setFailure] = useState<{ of: string; error: unknown } | null>(null);
  const state = loadState(query, undefined, isValid);
  const held = failure !== null && failure.of === of ? failure : null;
  if (state === "error" && (held === null || held.error !== query.error)) {
    setFailure({ of, error: query.error });
  } else if (state === "loaded" && failure !== null) {
    setFailure(null);
  }
  if (state === "loading" && held !== null) {
    return { data: undefined, isError: true, error: held.error };
  }
  return query;
}
