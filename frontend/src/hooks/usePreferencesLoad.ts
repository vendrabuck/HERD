import { useEffect } from "react";
import { focusManager } from "@tanstack/react-query";
import { usePreferencesStore } from "@/stores/preferencesStore";

/**
 * Reads the signed-in person's preferences, and reads them again after a
 * failure (issue #2253): once when they are signed in, then on each page
 * change and on each return to the window (the query library's own test for
 * that), until a read succeeds. The store ignores a call once it has read
 * them and joins a read already out, so an attempt costs one request, two are
 * never out at once, and no timer repeats one.
 */
export function usePreferencesLoad(signedIn: boolean, pathname: string): void {
  useEffect(() => {
    if (signedIn) void usePreferencesStore.getState().load();
  }, [signedIn, pathname]);

  useEffect(() => {
    if (!signedIn) return;
    return focusManager.subscribe((focused) => {
      if (focused) void usePreferencesStore.getState().load();
    });
  }, [signedIn]);
}
