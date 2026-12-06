/**
 * THE copy and the leave rule of the unsaved-changes guard (issue #1342),
 * used by `useUnsavedChangesGuard` in `src/hooks/useUnsavedChangesGuard.ts`
 * and rendered by `UnsavedChangesDialog` in
 * `src/components/ui/UnsavedChangesDialog.tsx`.
 */

import type { Blocker } from "react-router-dom";

export const UNSAVED_CHANGES_TITLE = "Leave without saving?";
export const UNSAVED_TOPOLOGY_TEXT =
  "This topology has changes that are not saved. If you leave, they are lost.";
export const UNSAVED_TEMPLATE_TEXT =
  "This template has changes that are not saved. If you leave, they are lost.";
/** The API Tokens page while a create request is out (IAM-APITOK-13). */
export const UNSAVED_API_TOKEN_CREATING_TEXT =
  "An API token is being created. If you leave now, it is created but never shown, and you will have to revoke it.";
/** The API Tokens page while a new token is on screen (IAM-APITOK-13). */
export const UNSAVED_API_TOKEN_SHOWN_TEXT =
  "This API token is shown only once. If you leave, you will not see it again.";
/** The Webhooks page while a register request is out (INTEG-UI-8). */
export const UNSAVED_WEBHOOK_REGISTERING_TEXT =
  "A webhook is being registered. If you leave now, it is registered but its signing key is never shown, and you will have to delete it and register it again.";
/** The Webhooks page while a new signing key is on screen (INTEG-UI-8). */
export const UNSAVED_WEBHOOK_KEY_SHOWN_TEXT =
  "This signing key is shown only once. If you leave, you will not see it again.";
/** The Secrets page while a create or replace request is out (OPS-SECRET-27). */
export const UNSAVED_SECRET_SAVING_TEXT =
  "A secret is being stored. If you leave now, it may be stored anyway, and this page will not confirm it.";
/** The confirm button: go where the user was going, dropping the edits. */
export const LEAVE_LABEL = "Leave";
/** The cancel button: stay on the page with every edit intact. */
export const STAY_LABEL = "Keep editing";

interface PathAndSearch {
  pathname: string;
  search: string;
}

/**
 * Whether a navigation from `current` to `next` leaves the page. A different
 * path does, and so does a different query string: the topology editor is
 * remounted per id AND `reservationId` (TOPO-UI-13), so either change drops
 * its state. A hash-only change does not.
 */
export function leavesPage(current: PathAndSearch, next: PathAndSearch): boolean {
  return current.pathname !== next.pathname || current.search !== next.search;
}

// Held navigations already answered, by React Router's blocker object (it
// makes one per held navigation). React Router publishes its own state in a
// transition, so a render can still carry a blocker that was answered after
// the router's state changed: the user's Leave or Keep editing, or the guard
// proceeding it once the page read clean (issue #1660). Proceeding with it
// again throws in React Router (`Invalid blocker state transition`); from an
// effect that replaces the page with the router's error screen.
const answeredNavigations = new WeakSet<Blocker>();

/**
 * Answer a held navigation once: `proceed` goes where the user was going,
 * `reset` stays. A blocker that is not `blocked`, or that was answered
 * already, is left alone.
 */
export function answerHeldNavigation(blocker: Blocker, answer: "proceed" | "reset"): void {
  if (blocker.state !== "blocked" || answeredNavigations.has(blocker)) return;
  answeredNavigations.add(blocker);
  if (answer === "proceed") blocker.proceed();
  else blocker.reset();
}
