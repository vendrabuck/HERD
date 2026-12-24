import { useEffect } from "react";
import { focusManager } from "@tanstack/react-query";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * Reads the signed-in person's preferences, and reads them again after a
 * failure (issue #2253): once when they are signed in, then on each page
 * change and each time the hidden tab becomes visible again (the query
 * library's focus signal), until a read succeeds. The store ignores a call once
 * it has read them and joins a read already out, so an attempt costs one
 * request, two are never out at once, and no timer repeats one.
 *
 * Who is signed in comes from the access token, never from the answer of
 * `/auth/me`, so a failure of that read holds nobody's changes (issue #2274). The
 * service reads the account from the same token. Another account is another person,
 * whose preferences are read anew (`resetOnSignOut` clears the store); a token whose
 * account cannot be read is no other token's account (IAM-UI-16).
 */
export function usePreferencesLoad(pathname: string): void {
  const signedIn = useAuthStore((s) => s.isAuthenticated);
  const account = useAuthStore((s) => s.lastSubject ?? s.accessToken);

  useEffect(() => {
    if (signedIn) void usePreferencesStore.getState().load();
  }, [signedIn, account, pathname]);

  useEffect(() => {
    if (!signedIn) return;
    return focusManager.subscribe((focused) => {
      if (focused) void usePreferencesStore.getState().load();
    });
  }, [signedIn]);
}
