/**
 * THE copy and the leave rule of the unsaved-changes guard (issue #1342),
 * used by `useUnsavedChangesGuard` in `src/hooks/useUnsavedChangesGuard.ts`
 * and rendered by `UnsavedChangesDialog` in
 * `src/components/ui/UnsavedChangesDialog.tsx`.
 */

export const UNSAVED_CHANGES_TITLE = "Leave without saving?";
export const UNSAVED_TOPOLOGY_TEXT =
  "This topology has changes that are not saved. If you leave, they are lost.";
export const UNSAVED_TEMPLATE_TEXT =
  "This template has changes that are not saved. If you leave, they are lost.";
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
