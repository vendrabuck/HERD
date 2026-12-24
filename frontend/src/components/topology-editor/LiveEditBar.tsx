import { NOT_OWNER_COMMIT_TEXT } from "@/lib/reservationStatus";
import type { ForkAutosaveStatus } from "@/hooks/useForkAutosave";

/**
 * The editor's read of the reservation itself (issue #1319). "loaded" whenever
 * a copy is held, even when a later background refetch failed; "not-owner" is
 * the read's 404, which `GET /reservations/{id}` answers to anyone but the
 * owner (RES-VIEW-1); an admin reads through the admin lookup instead and never
 * meets it (issue #2164); "failed" is any other failure.
 */
export type LiveEditReservationStatus = "loading" | "loaded" | "failed" | "not-owner";

interface LiveEditBarProps {
  deviceCount: number;
  invalidEdgeCount: number;
  // Issue #1066: lines the client checks pass but the fork's last draft check
  // (the loose canvas PUT's invalid_edges) reported. Stated, never a commit
  // block: the save answers 200 for them and wires everything else.
  serverInvalidEdgeCount?: number;
  isCommitting: boolean;
  // A version restore is under way (TOPO-UIFORK-6): the canvas on screen is about to
  // be replaced, so Commit waits for the restored one.
  isRestoring?: boolean;
  // The number of a version whose restore got no answer that says what became of it
  // (TOPO-UIFORK-15): the stored draft may not be the canvas on screen, so it is neither
  // saved nor committed.
  unsettledRestore?: number | null;
  // False until the reservation's fork has been fetched and hydrated onto the
  // canvas (TopologyEditorPage's forkLoaded state). Committing before then
  // would save whatever is currently in the store, which is an empty canvas
  // in the hydration window: the fork save would release live wiring and the
  // device-set PATCH would send an empty device_ids, which the reservations
  // schema rejects with 422. The button stays disabled until this is true.
  forkLoaded: boolean;
  // The editor's read of the reservation itself (issue #1319). Commit needs
  // its current device set to compute the pre-save union, so the button stays
  // disabled until it is "loaded", and a failed read says why in red.
  reservationStatus: LiveEditReservationStatus;
  autosaveStatus?: ForkAutosaveStatus;
  // The server's sentence for a refused draft (useForkAutosave's `refusal`).
  autosaveRefusal?: string | null;
  onCommit: () => void;
  onCancel: () => void;
}

const AUTOSAVE_LABEL: Record<ForkAutosaveStatus, string> = {
  idle: "Draft up to date",
  saving: "Saving draft...",
  saved: "Draft saved",
  error: "Draft save failed",
};

// The canvas takes no edit during a Commit (TOPO-UIFORK-18), and this says so.
export const COMMIT_HOLDS_CANVAS_TEXT =
  "The canvas is read-only until this Commit has ended, so that no edit is lost.";

function restoreUnsettledText(versionNumber: number): string {
  return `v${versionNumber} may already be stored as the draft, so this canvas is read-only and cannot be committed. Reload the page to see the stored draft, or restore v${versionNumber} again.`;
}

// Shown when the topology editor is opened bound to a live (ACTIVE) reservation
// (/topology/:id?reservationId=...). Editing the canvas here re-wires the
// reservation's fork: edits autosave as loose drafts, and committing reconciles
// the fork (POST /reservations/{id}/fork/save, which appends a fork version and
// leaves the parent topology's history untouched) and PATCHes the reservation's
// device set to drive incremental provisioning. Commit is blocked while any edge
// has no physical path, matching the server-side validation, and until both the
// fork and the reservation itself have loaded.
export function LiveEditBar({
  deviceCount,
  invalidEdgeCount,
  serverInvalidEdgeCount = 0,
  isCommitting,
  isRestoring = false,
  unsettledRestore = null,
  forkLoaded,
  reservationStatus,
  autosaveStatus,
  autosaveRefusal = null,
  onCommit,
  onCancel,
}: LiveEditBarProps) {
  const blocked = invalidEdgeCount > 0;
  const reservationLoaded = reservationStatus === "loaded";
  const commitLabel = isCommitting
    ? "Committing..."
    : !forkLoaded
      ? "Loading fork..."
      : isRestoring
        ? "Restoring version..."
        : reservationStatus === "loading"
          ? "Loading reservation..."
          : "Commit to reservation";
  return (
    <div className="absolute top-4 left-1/2 -translate-x-1/2 z-10 bg-white border-2 border-blue-400 rounded-lg shadow-lg px-4 py-3 max-w-2xl">
      <div className="flex items-start gap-4">
        <div className="flex-1 min-w-0">
          <div className="flex items-center gap-2">
            <span className="text-xs font-bold px-1.5 py-0.5 rounded bg-blue-600 text-white">
              EDITING LIVE RESERVATION
            </span>
            <span className="text-sm font-medium text-gray-900">
              {deviceCount} device{deviceCount !== 1 ? "s" : ""}
            </span>
            {autosaveStatus && unsettledRestore === null && (
              <span
                className={`text-xs ${
                  autosaveStatus === "error" ? "text-red-600" : "text-gray-400"
                }`}
                aria-live="polite"
              >
                {AUTOSAVE_LABEL[autosaveStatus]}
              </span>
            )}
          </div>
          <p className="text-xs text-gray-600 mt-1">
            Changes commit to the fork and reconcile the wiring to hardware.
            Edits autosave as drafts; committing saves a fork version and
            leaves the master topology untouched.
          </p>
          {/* The live region stands before its text comes, so the text is announced. */}
          <div aria-live="polite">
            {isCommitting && (
              <p className="text-xs font-medium text-gray-900 mt-1">{COMMIT_HOLDS_CANVAS_TEXT}</p>
            )}
          </div>
          {unsettledRestore !== null && (
            <p className="text-xs text-red-600 mt-1" role="alert">
              {restoreUnsettledText(unsettledRestore)}
            </p>
          )}
          {autosaveRefusal && (
            <p className="text-xs text-red-600 mt-1" role="alert">
              Draft not saved: {autosaveRefusal.replace(/\.$/, "")}. Remove the devices the
              owner cannot see from the canvas to save the draft.
            </p>
          )}
          {blocked && (
            <p className="text-xs text-red-600 mt-1">
              {invalidEdgeCount} edge{invalidEdgeCount !== 1 ? "s" : ""} have no
              physical path; fix or remove them before committing.
            </p>
          )}
          {reservationStatus === "not-owner" && (
            <p className="text-xs text-red-600 mt-1" role="alert">
              {NOT_OWNER_COMMIT_TEXT}
            </p>
          )}
          {reservationStatus === "failed" && (
            <p className="text-xs text-red-600 mt-1" role="alert">
              Could not load this reservation, so committing is disabled. Reload the page to try
              again.
            </p>
          )}
          {serverInvalidEdgeCount > 0 && (
            <p className="text-xs text-red-600 mt-1">
              {serverInvalidEdgeCount === 1
                ? "1 line failed the last draft check; committing does not wire it. Hover its label for the reason."
                : `${serverInvalidEdgeCount} lines failed the last draft check; committing does not wire them. Hover their labels for the reason.`}
            </p>
          )}
        </div>
        <div className="flex items-center gap-2 shrink-0">
          <button
            onClick={onCancel}
            disabled={isCommitting}
            className="text-sm px-3 py-1 rounded text-gray-700 hover:bg-gray-100 border border-gray-300 disabled:opacity-50"
          >
            Cancel
          </button>
          <button
            onClick={onCommit}
            disabled={
              blocked ||
              isCommitting ||
              isRestoring ||
              unsettledRestore !== null ||
              !forkLoaded ||
              !reservationLoaded
            }
            title={
              blocked
                ? `Cannot commit: ${invalidEdgeCount} edge${invalidEdgeCount !== 1 ? "s" : ""} have no physical path`
                : undefined
            }
            className="text-sm px-3 py-1 rounded text-white bg-blue-600 hover:bg-blue-700 disabled:opacity-40 disabled:cursor-not-allowed"
          >
            {commitLabel}
          </button>
        </div>
      </div>
    </div>
  );
}
