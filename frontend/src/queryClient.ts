import type { QueryClient } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * The app's one TanStack Query client, created here rather than in main.tsx
 * so the sign-out reset below sits beside it and tests can import both. Made
 * through `createQueryClient`, like every client (issue #1778).
 */
export const queryClient = createQueryClient({
  defaultOptions: {
    queries: {
      staleTime: 30_000,
      retry: 1,
    },
  },
});

/**
 * The ONE reaction to every sign-out, whatever caused it (issue #1333 review):
 * on each true-to-false edge of `isAuthenticated` (a deliberate logout, a
 * logout in another tab arriving as a storage event, a refused refresh, a
 * whole-storage clear, or a switch to another account) the query cache is
 * emptied and the preferences store reset, so the next account to sign in in
 * this tab never sees the previous account's data.
 *
 * The signed-in account can also change with no such edge, when `setTokens`
 * replaces one account's tokens with another's (issue #2253). Both are then
 * cleared as well. The app's layout stays mounted, so the queries in use are
 * reset, which also asks for them again, where `clear` would leave their
 * observers on the old answers. Returns the unsubscribe.
 *
 * No import cycle: this module imports the two stores, and nothing under
 * src/stores or src/api imports it; only main.tsx (and tests) do.
 */
export function resetOnSignOut(client: QueryClient): () => void {
  return useAuthStore.subscribe((state, previous) => {
    if (previous.isAuthenticated && !state.isAuthenticated) {
      client.clear();
      usePreferencesStore.getState().clear();
    } else if (previous.isAuthenticated && previous.lastSubject !== state.lastSubject) {
      usePreferencesStore.getState().clear();
      void client.resetQueries();
    }
  });
}

export const stopResetOnSignOut = resetOnSignOut(queryClient);
