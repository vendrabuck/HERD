import { useCallback, useEffect, useRef } from "react";
import { useBlocker, type Blocker, type BlockerFunction } from "react-router-dom";
import { answerHeldNavigation, leavesPage } from "@/lib/unsavedChanges";

// What a clean page shows the question while React Router still holds a
// navigation: nothing to answer (issue #1660).
const NOTHING_HELD: Blocker = {
  state: "unblocked",
  proceed: undefined,
  reset: undefined,
  location: undefined,
};

export interface UnsavedChangesGuard {
  /**
   * React Router's blocker: `blocked` while an in-app navigation waits for the
   * user's answer (render `UnsavedChangesDialog` with it), else `unblocked`,
   * or `proceeding` while a navigation the guard let go is under way. In a
   * render that reads clean it is never `blocked`: a navigation React Router
   * still holds then reads `unblocked`, and the guard proceeds with it.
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
 *   never blocks. A navigation still held when a render reads clean (a save
 *   landed while the question was open, or the hold came from the dirty
 *   render before) proceeds on its own, in that render's effects, and the
 *   question closes, or never opens (issue #1660). A navigation the user
 *   already answered is not answered again (`answerHeldNavigation`): Keep
 *   editing then a clean page stays. A navigation that unmounts the page first
 *   (the signed-out AuthGuard's redirect to /login) is never held: the
 *   blocker goes with the page.
 * - `isDirty` must read true for every render in which something is at
 *   stake: while a navigation is held, one render that reads clean sends the
 *   user where they clicked and the edits are lost without a question.
 * - `isDirty` must not read true for any render in which nothing is at stake,
 *   not even one: such a render arms both the listener and the hold for
 *   nothing, so a reload in that time asks, and a navigation that meets the
 *   hold before a later render's effects have run waits for the next render
 *   that reads clean, which proceeds it. A page that swaps its content in
 *   several steps commits them in one render (the topology editor's preview
 *   and Restore landings).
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
  const heldBlocker = useBlocker(shouldBlock);

  // Issue #1660, owner decision: once the page reads clean nothing is at
  // stake, so a navigation still waiting on the question goes where the user
  // clicked. One the user already answered (Leave or Keep editing) is left
  // alone, even when this render still carries it as `blocked`.
  useEffect(() => {
    if (!isDirty) answerHeldNavigation(heldBlocker, "proceed");
  }, [heldBlocker, isDirty]);
  // A clean render never shows the question: one left open closes as this
  // render commits, and a navigation held by the dirty render before (the window
  // `allowNextNavigation` describes) goes without it ever opening.
  const blocker = !isDirty && heldBlocker.state === "blocked" ? NOTHING_HELD : heldBlocker;

  const allowNextNavigation = useCallback(() => {
    allowNextRef.current = true;
    queueMicrotask(() => {
      allowNextRef.current = false;
    });
  }, []);

  return { blocker, allowNextNavigation };
}
