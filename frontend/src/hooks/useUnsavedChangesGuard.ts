import { useCallback, useEffect, useRef } from "react";
import { useBlocker, type Blocker, type BlockerFunction } from "react-router-dom";
import { leavesPage } from "@/lib/unsavedChanges";

export interface UnsavedChangesGuard {
  /**
   * React Router's blocker: `blocked` while an in-app navigation waits for the
   * user's answer (render `UnsavedChangesDialog` with it), else `unblocked`.
   */
  blocker: Blocker;
  /**
   * Let the page's own next navigation through without asking: call it right
   * before the `navigate` a successful save performs, in the same task. The
   * dirty flag the blocker reads is the one of the last render whose effects
   * have run (React Router installs the blocker's test in an effect), so without
   * this the navigate fired straight after the save would still see the
   * edits as unsaved. The permission lasts until the current task ends (a
   * queued microtask withdraws it): React Router judges a `navigate` call
   * synchronously, inside the call.
   */
  allowNextNavigation: () => void;
}

/**
 * Asks before unsaved edits are thrown away (issue #1342).
 *
 * - While `isDirty` is true, a `beforeunload` listener asks the browser to
 *   confirm a reload, a tab close, or a navigation to another document. It is
 *   registered only while dirty, and removed when the page turns clean or
 *   unmounts.
 * - While `isDirty` is true, an in-app navigation that leaves the page
 *   (`leavesPage`: another path or query string) is held by React Router's
 *   `useBlocker` (it needs a data router, `createAppRouter`) until the user answers:
 *   `blocker.proceed()` goes on once, `blocker.reset()` stays. A clean page
 *   never blocks, and a blocker left `blocked` when the page turns clean is
 *   reset. A navigation that unmounts the page first (the signed-out
 *   AuthGuard's redirect to /login) is never held: the blocker goes with the
 *   page.
 * - `isDirty` must not read true for any render in which nothing is at stake,
 *   not even one: such a render arms both the listener and the hold, a
 *   navigation can meet that hold until a later render's effects have run,
 *   and when the page then reads clean the hold is reset with no question
 *   and no navigation. A page that swaps its content in several steps commits
 *   them in one render (the topology editor's preview and Restore landings).
 */
export function useUnsavedChangesGuard(isDirty: boolean): UnsavedChangesGuard {
  useEffect(() => {
    if (!isDirty) return;
    const onBeforeUnload = (event: BeforeUnloadEvent) => {
      event.preventDefault();
      // Older Chromium asks only when returnValue is set as well.
      event.returnValue = true;
    };
    window.addEventListener("beforeunload", onBeforeUnload);
    return () => window.removeEventListener("beforeunload", onBeforeUnload);
  }, [isDirty]);

  const allowNextRef = useRef(false);
  const shouldBlock = useCallback<BlockerFunction>(
    ({ currentLocation, nextLocation }) => {
      if (allowNextRef.current) return false;
      return isDirty && leavesPage(currentLocation, nextLocation);
    },
    [isDirty],
  );
  const blocker = useBlocker(shouldBlock);

  useEffect(() => {
    if (blocker.state === "blocked" && !isDirty) blocker.reset();
  }, [blocker, isDirty]);

  const allowNextNavigation = useCallback(() => {
    allowNextRef.current = true;
    queueMicrotask(() => {
      allowNextRef.current = false;
    });
  }, []);

  return { blocker, allowNextNavigation };
}
