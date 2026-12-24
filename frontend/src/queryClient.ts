import type { QueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";
import { releaseForkWrites } from "@/api/reservations";
import { releaseReservationLocks } from "@/hooks/useReservationLocks";
import { createQueryClient } from "@/lib/createQueryClient";
import { sameAccount } from "@/lib/signedInAccount";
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
 * observers on the old answers.
 *
 * Either way the mutation cache is emptied too (`clear` does it on a sign-out),
 * so a change waiting for the network to come back is not sent, and the
 * reservation locks are released, since the answer that would release one is
 * dropped (IAM-UI-2); the live editor's wait for the fork writes under way is
 * bounded for the same reason. The messages on screen go when another account than the
 * last one is signed in. Returns the unsubscribe.
 *
 * No import cycle: this module imports the two stores, and nothing under
 * src/stores or src/api imports it; only main.tsx (and tests) do.
 */
export function resetOnSignOut(client: QueryClient): () => void {
  return useAuthStore.subscribe((state, previous) => {
    if (previous.isAuthenticated && !state.isAuthenticated) {
      client.clear();
      usePreferencesStore.getState().clear();
      releaseReservationLocks(client);
      releaseForkWrites();
    } else if (
      previous.isAuthenticated &&
      !sameAccount(previous.accessToken, state.accessToken)
    ) {
      usePreferencesStore.getState().clear();
      client.getMutationCache().clear();
      releaseReservationLocks(client);
      releaseForkWrites();
      void client.resetQueries();
    }
    if (previous.lastSubject !== null && previous.lastSubject !== state.lastSubject) {
      toast.remove();
    }
  });
}

export const stopResetOnSignOut = resetOnSignOut(queryClient);
