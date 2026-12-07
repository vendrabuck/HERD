import type { InvalidateQueryFilters, QueryClient } from "@tanstack/react-query";

/**
 * Read every active query under `filters` again and do not wait for it
 * (issues #1782 and #1799). TanStack Query waits for a promise a mutation's
 * `onSuccess`, `onError`, or `onSettled` returns before `mutateAsync`
 * resolves or rejects, so a hook that returned the read made its caller wait
 * for the list before it could show the outcome: a failure, a bulk summary,
 * or a success. Every mutation hook under `src/api/` starts its follow-up
 * read through this helper, or as a statement it does not return; it never
 * returns the read (`src/test/removal/refetchScan.test.ts` scans for that).
 */
export function readAgainWithoutWaiting(queryClient: QueryClient, filters: InvalidateQueryFilters): void {
  void queryClient.invalidateQueries(filters);
}
