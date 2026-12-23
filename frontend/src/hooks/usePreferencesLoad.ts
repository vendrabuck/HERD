import { useEffect } from "react";
import { focusManager } from "@tanstack/react-query";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * Reads the signed-in person's preferences, and reads them again after a
 * failure (issue #2253): once when they are signed in, then on each page
 * change and each time the hidden tab becomes visible again (the query
 * library's focus signal), until a read succeeds. `userId` is null while
 * nobody is signed in; another id is another account, whose preferences are
 * read anew (`resetOnSignOut` clears the store). The store ignores a call once
 * it has read them and joins a read already out, so an attempt costs one
 * request, two are never out at once, and no timer repeats one.
 */
export function usePreferencesLoad(userId: string | null, pathname: string): void {
  useEffect(() => {
    if (userId !== null) void usePreferencesStore.getState().load();
  }, [userId, pathname]);

  useEffect(() => {
    if (userId === null) return;
    return focusManager.subscribe((focused) => {
      if (focused) void usePreferencesStore.getState().load();
    });
  }, [userId]);
}
