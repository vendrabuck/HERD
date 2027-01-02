import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { onlineManager, useQueryClient } from "@tanstack/react-query";
import type { Node } from "@xyflow/react";
import { isCancel } from "axios";
import toast from "react-hot-toast";

import { rejectOnAbort, withClientTimeout } from "@/api/client";
import {
  FORK_RESTORE_TIMEOUT_MS,
  fetchForkVersion,
  fetchReservationFork,
  forkWriteMayBeStored,
  forkVersionKey,
  trackForkWrite,
  useForkVersion,
  useRestoreForkVersion,
} from "@/api/reservations";
import type { ForkVersionDetail, ForkVersionSummary } from "@/types/reservation.types";
import type { CanvasData, CanvasNodeData } from "@/types/topology.types";
import { buildForkDiffOverlayCanvas, diffForkCanvases, type ForkCanvasDiff } from "@/lib/forkDiff";
import { hydrateAndLoadCanvas } from "@/lib/canvasHydration";
import { splitProposalItems } from "@/lib/canvasNodes";
import { previewCanvasOf } from "@/lib/canvasPersist";
import { toastLeftOutProposal } from "@/lib/leftOutProposal";
import { errorDetail } from "@/lib/errors";
import { forkVersionSeen } from "@/lib/forkCanvasOrigin";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";

export type ForkHistoryViewMode = "idle" | "preview" | "diff";

export type ForkDiffCompareTarget =
  | { kind: "version"; version: ForkVersionSummary }
  | { kind: "current" };

/** A restore given up before it was sent: what it waits for did not answer in time. */
export function restoreNotSentText(versionNumber: number): string {
  return `v${versionNumber} was not restored, because the server did not answer in time. Your canvas is unchanged. You can try the restore again.`;
}

/** A restore given up before it was sent, because the browser reports no network. */
export function restoreOfflineText(versionNumber: number): string {
  return `v${versionNumber} was not restored, because the browser is offline. Your canvas is unchanged. You can try the restore again once you are back online.`;
}

/** The draft a restore stored, with the instances the server drew in it. When it cannot be
 * read, the version itself: the server has the instances all the same, and no Commit takes
 * one off. */
async function readRestoredDraft(
  reservationId: string,
  version: CanvasData | null,
): Promise<CanvasData | null> {
  try {
    const fork = await withClientTimeout(FORK_RESTORE_TIMEOUT_MS, (bound) =>
      Promise.race([fetchReservationFork(reservationId), rejectOnAbort(bound)]),
    );
    return fork.canvas_data;
  } catch {
    return version;
  }
}

const NONE_HELD: readonly string[] = [];
const readNoneHeld = () => Promise.resolve(NONE_HELD);

/** What a restore needs to know of the version. */
export type VersionToRestore = Pick<ForkVersionSummary, "id" | "version_number">;

/**
 * What became of a restore: its canvas is on screen; or nothing changed; or no answer says,
 * and the canvas held here may not be sent (TOPO-UIFORK-15).
 */
export type RestoreOutcome = "restored" | "not restored" | "unknown";

interface UseForkVersionPreviewParams {
  reservationId: string | null;
  // The live draft as a save would send it, captured fresh on every render: the
  // "current draft" side of a diff.
  currentCanvas: CanvasData | null;
  // The canvas on screen, the ghosts of an AI proposal under review included
  // (issue #2228): what exit puts back, so the review goes on where it was.
  liveCanvas: CanvasData;
  loadCanvas: (canvas: CanvasData) => void;
  // The devices the reservation holds, as the page has them: a version's device marked as
  // proposed (issue #2228) is previewed and compared as an ordinary one when it is among
  // them, as a restore would load it.
  heldDeviceIds?: readonly string[];
  // The same set read for `canvas` before a restore puts it on screen for editing
  // (TOPO-UI-40); it rejects when the reservation cannot be read.
  readHeldDeviceIds?: (canvas: CanvasData | null) => Promise<readonly string[]>;
  // The reservation booked dynamic instances. A restore then stores the version with those
  // the version lacks (TOPO-INST-2), so the canvas to show is read back from the draft.
  drawsInstances?: boolean;
  // A Commit is out. It carries the canvas it was pressed with, so a restore sent now
  // could be overwritten by it: none is sent until it has ended (issue #2289).
  isCommitting?: boolean;
  // Fires the fork's debounced autosave immediately if a pending edit exists
  // (ForkAutosaveController.flush), called before this hook hijacks the
  // canvas store. Without this an edit made just before Preview/Diff sits
  // unsaved: the autosave effect's own cleanup only CANCELS a pending PUT
  // when it gets disabled (which a restore does), it never sends one first.
  // Settles once every draft already sent has been answered: a restore waits
  // for it before it is sent (issue #2241).
  flushAutosave: () => void | Promise<void>;
  // Called as soon as a restore has replaced the stored draft, before its canvas
  // is on screen, with its nodes: the draft held here is no longer owed to the server.
  onDraftReplaced?: (restored: Node<CanvasNodeData>[]) => void;
}

export interface UseForkVersionPreviewResult {
  mode: ForkHistoryViewMode;
  // True whenever a history view (preview or diff) has taken over the canvas:
  // callers lock editing, the wiring dialog, and Save on this.
  isActive: boolean;
  // While a history view is up: the person's own draft, as a save would send it and
  // as Exit brings it back. Null otherwise, when the canvas on screen is theirs.
  // Everything the page sends or books reads this one (TOPO-UIFORK-14).
  keptDraft: CanvasData | null;

  previewVersion: ForkVersionSummary | null;
  previewLoading: boolean;
  startPreview: (version: ForkVersionSummary) => void;

  diffBase: ForkVersionSummary | null;
  diffCompareLabel: string | null;
  diffLoading: boolean;
  diffResult: ForkCanvasDiff | null;
  startDiff: (base: ForkVersionSummary, compare: ForkDiffCompareTarget) => void;

  // Exits either preview or diff, restoring the live draft untouched.
  exit: () => void;

  // Never rejects. `doneText` is said in place of the usual words once it is stored.
  restoreVersion: (version: VersionToRestore, doneText?: string) => Promise<RestoreOutcome>;
  // True from a restore's confirm until the restored canvas is on screen or the
  // restore has failed, its inventory read included. The canvas on screen for that
  // time is about to be replaced, so callers lock editing and Commit on this. Each
  // wait of a restore has a bound, so it always ends.
  isRestoring: boolean;
  // The number of the version whose restore was sent and got no answer that says what
  // became of it, until a later restore lands; null otherwise. The stored draft may be
  // that version, and the server would take a draft or a Commit sent now as the newer one,
  // so callers send nothing of the canvas held here (TOPO-UIFORK-15).
  unsettledRestore: number | null;
}

/**
 * Owns the fork history panel's preview/diff/restore canvas state (issue
 * #622), so TopologyEditorPage only wires this hook's result to its ReactFlow
 * props and the ForkHistoryPanel, rather than growing several more inline
 * useState/useCallback blocks.
 *
 * Preview and diff both work by temporarily loading a read-only canvas into
 * the shared editor store (the same technique the pre-existing parent-
 * topology version preview uses in TopologyEditorPage's handlePreviewVersion)
 * and restoring the preserved live draft on exit. Restore is different: it is
 * a real mutation (POST .../restore) that replaces the fork's DRAFT
 * canvas_data server-side; nothing is wired until the caller's own Save. The view on
 * screen stays up until the restored canvas takes its place, in one render.
 */
export function useForkVersionPreview({
  reservationId,
  currentCanvas,
  liveCanvas,
  loadCanvas,
  heldDeviceIds = NONE_HELD,
  readHeldDeviceIds = readNoneHeld,
  drawsInstances = false,
  isCommitting = false,
  flushAutosave,
  onDraftReplaced,
}: UseForkVersionPreviewParams): UseForkVersionPreviewResult {
  const [mode, setMode] = useState<ForkHistoryViewMode>("idle");
  const [previewVersion, setPreviewVersion] = useState<ForkVersionSummary | null>(null);
  const [diffBase, setDiffBase] = useState<ForkVersionSummary | null>(null);
  const [diffCompare, setDiffCompare] = useState<ForkDiffCompareTarget | null>(null);
  const [isRestoring, setIsRestoring] = useState(false);
  const [unsettledRestore, setUnsettledRestore] = useState<number | null>(null);

  // The live canvas and the draft of it, as they stood the instant a history view
  // was entered: the first to restore on exit, the second as the "current draft"
  // side of a diff, since by the time a diff resolves the store itself may already be painting a
  // locked, annotated canvas rather than the real draft. State, not a ref: it
  // is read during render (to build the diff), and a ref may not be read
  // there.
  const [preserved, setPreserved] = useState<{ live: CanvasData; draft: CanvasData } | null>(null);

  // False once the editor is gone: a restore still in flight then says nothing.
  const mountedRef = useRef(false);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  const queryClient = useQueryClient();
  const restoreMutation = useRestoreForkVersion(reservationId ?? "");

  const enterHistoryView = useCallback(() => {
    // Flush BEFORE the snapshot: latestRef inside useForkAutosave already
    // captures whatever is live right now, so ordering only matters in that
    // flush must run before loadCanvas below ever overwrites the store with
    // a preview/diff/restored canvas.
    void flushAutosave();
    setPreserved(
      (prev) => prev ?? { live: liveCanvas, draft: currentCanvas ?? { nodes: [], edges: [] } },
    );
  }, [currentCanvas, liveCanvas, flushAutosave]);

  const clearHistoryView = useCallback(() => {
    setPreserved(null);
    setMode("idle");
    setPreviewVersion(null);
    setDiffBase(null);
    setDiffCompare(null);
  }, []);

  const exit = useCallback(() => {
    if (preserved) {
      loadCanvas(preserved.live);
    }
    clearHistoryView();
  }, [loadCanvas, preserved, clearHistoryView]);

  const startPreview = useCallback(
    (version: ForkVersionSummary) => {
      enterHistoryView();
      setDiffBase(null);
      setDiffCompare(null);
      setPreviewVersion(version);
      setMode("preview");
    },
    [enterHistoryView],
  );

  const startDiff = useCallback(
    (base: ForkVersionSummary, compare: ForkDiffCompareTarget) => {
      enterHistoryView();
      setPreviewVersion(null);
      setDiffBase(base);
      setDiffCompare(compare);
      setMode("diff");
    },
    [enterHistoryView],
  );

  const previewQuery = useForkVersion(reservationId, mode === "preview" ? previewVersion?.id : null);
  const diffBaseQuery = useForkVersion(reservationId, mode === "diff" ? diffBase?.id : null);
  const diffCompareVersionId =
    mode === "diff" && diffCompare?.kind === "version" ? diffCompare.version.id : null;
  const diffCompareQuery = useForkVersion(reservationId, diffCompareVersionId);

  const diffCompareCanvas: CanvasData | null =
    mode === "diff" && diffCompare?.kind === "current"
      ? (preserved?.draft ?? null)
      : (diffCompareQuery.data?.canvas_data ?? null);

  const diffReady =
    mode === "diff" &&
    !!diffBaseQuery.data &&
    (diffCompare?.kind === "current" || !!diffCompareQuery.data);

  const diffResult = useMemo<ForkCanvasDiff | null>(() => {
    if (!diffReady) return null;
    return diffForkCanvases(diffBaseQuery.data?.canvas_data ?? null, diffCompareCanvas, heldDeviceIds);
  }, [diffReady, diffBaseQuery.data, diffCompareCanvas, heldDeviceIds]);

  // Push the resolved preview/diff canvas onto the shared editor store once
  // it is ready. Preview ghosts the whole canvas (previewCanvasOf, as the
  // parent-topology preview does); diff shows the compare side at full opacity
  // with only the changed edges colored, since the compare side can be the live
  // draft itself, which should not look like a ghost. Both route through hydrateAndLoadCanvas
  // (issue #622 review), not a raw loadCanvas: a version's canvas_data comes
  // straight off the server and can carry thin nodes (`{ device: { id } }`
  // with no name/topology_type), exactly like the normal fork/topology load
  // path this mirrors.
  useEffect(() => {
    let cancelled = false;
    if (mode === "preview" && previewQuery.data?.canvas_data) {
      void hydrateAndLoadCanvas(
        previewQuery.data.canvas_data,
        (hydrated) => {
          if (!cancelled) loadCanvas(previewCanvasOf(hydrated));
        },
        heldDeviceIds,
      );
    } else if (mode === "diff" && diffResult && diffCompareCanvas) {
      const overlay = buildForkDiffOverlayCanvas(diffCompareCanvas, diffResult);
      void hydrateAndLoadCanvas(
        overlay,
        (hydrated) => {
          if (!cancelled) loadCanvas(hydrated);
        },
        heldDeviceIds,
      );
    }
    return () => {
      cancelled = true;
    };
  }, [mode, previewQuery.data, diffResult, diffCompareCanvas, heldDeviceIds, loadCanvas]);

  // A failed version fetch leaves the mode active with no canvas ever
  // reaching loadCanvas: the store keeps showing the last thing it painted
  // (often the locked read-only banner) with no way out but the exit button
  // buried behind it. Bail out to idle and say so instead.
  const previewErrored = mode === "preview" && previewQuery.isError;
  const diffErrored =
    mode === "diff" && (diffBaseQuery.isError || diffCompareQuery.isError);
  useEffect(() => {
    if (previewErrored || diffErrored) {
      // Intentional state sync: bail out to idle the moment the active
      // version fetch reports an error, so a broken preview/diff never
      // leaves the canvas locked with no way out.
      // eslint-disable-next-line react-hooks/set-state-in-effect
      exit();
      toast.error("Could not load that version");
    }
    // exit is deliberately omitted below: including it would refire this
    // effect on every exit() identity change instead of only on a fresh error.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [previewErrored, diffErrored]);

  const runRestore = useCallback(
    async (
      reservationId: string,
      version: VersionToRestore,
      doneText?: string,
    ): Promise<RestoreOutcome> => {
      setIsRestoring(true);
      // An edit not yet sent is stored first, and every draft already sent is
      // answered before the restore goes out: one that reached the server after it
      // would replace the restored draft (issue #2241).
      const draftsAnswered = flushAutosave();
      // The restore response carries no canvas payload (ForkVersionRestoreResult
      // is ForkCanvasUpdateResponse-shaped); the version's own canvas_data is
      // immutable, so the cached version detail, or a fetch of it, gives the
      // exact payload the restore just copied onto the draft.
      //
      // A failure is shown here or by the mutation's own `onError`, and never
      // passed on: the caller confirmed and moved on, so a rejection would
      // reach nobody. The draft and the view stay as they were.
      //
      // A version the cache does not hold is fetched outside the query cache:
      // a failure recorded on the version's query would read as the open
      // preview's or diff's own failed load, which exits the view with a toast
      // of its own, and a restore clicked while that view's fetch of the same
      // version is still out would share that fetch and its failure (issue
      // #1765).
      let detail: ForkVersionDetail;
      let held: readonly string[];
      const readForRestore = async () => {
        const read =
          queryClient.getQueryData<ForkVersionDetail>(forkVersionKey(reservationId, version.id)) ??
          (await fetchForkVersion(reservationId, version.id));
        const heldNow = await readHeldDeviceIds(read.canvas_data);
        await draftsAnswered;
        return [read, heldNow] as const;
      };
      try {
        // One bound over everything the restore waits for before it is sent.
        [detail, held] = await withClientTimeout(FORK_RESTORE_TIMEOUT_MS, (bound) =>
          Promise.race([readForRestore(), rejectOnAbort(bound)]),
        );
        // Sent offline it would fail with no answer, which reads as a restore that may be
        // stored and holds a canvas whose last edit no draft has carried.
        if (!onlineManager.isOnline()) throw new Error("offline");
      } catch (err: unknown) {
        // The restore was never sent.
        setIsRestoring(false);
        const number = version.version_number;
        if (!onlineManager.isOnline()) toastErrorUntilDismissed(restoreOfflineText(number));
        else if (isCancel(err)) toastErrorUntilDismissed(restoreNotSentText(number));
        else toast.error(errorDetail(err, "Failed to restore version"));
        return "not restored";
      }
      try {
        await restoreMutation.mutateAsync({ versionId: version.id, doneText });
      } catch (err: unknown) {
        // `useRestoreForkVersion`'s onError has shown the failure, by the same rule.
        setIsRestoring(false);
        if (!forkWriteMayBeStored(err)) return "not restored";
        setUnsettledRestore(version.version_number);
        return "unknown";
      }
      forkVersionSeen(reservationId, version.version_number);
      const restored = drawsInstances
        ? await readRestoredDraft(reservationId, detail.canvas_data)
        : detail.canvas_data;
      onDraftReplaced?.(splitProposalItems(restored, held).nodes);
      // Clear the history-view state directly (not via exit(), which would
      // load the stale preserved canvas onto the store first) so the ONLY
      // visible canvas write here is the restored version itself; a null
      // canvas_data still replaces the stale draft, with an empty canvas. In one
      // render with the restored canvas, and not before it: a view ended while the
      // inventory read is out left the version on screen as an ordinary, editable
      // canvas that a Commit sent (issue #2241).
      await hydrateAndLoadCanvas(
        restored ?? { nodes: [], edges: [] },
        (hydrated) => {
          flushSync(() => {
            clearHistoryView();
            setIsRestoring(false);
            setUnsettledRestore(null);
            loadCanvas(hydrated);
          });
          if (mountedRef.current) toastLeftOutProposal(restored, "reservation", held);
        },
        held,
      );
      return "restored";
    },
    [
      queryClient,
      readHeldDeviceIds,
      drawsInstances,
      restoreMutation,
      loadCanvas,
      flushAutosave,
      onDraftReplaced,
      clearHistoryView,
    ],
  );
  const restoreVersion = useCallback(
    async (version: VersionToRestore, doneText?: string): Promise<RestoreOutcome> => {
      // The panel offers no Restore during a Commit and says why.
      if (!reservationId || isCommitting) return "not restored";
      return trackForkWrite(reservationId, runRestore(reservationId, version, doneText));
    },
    [reservationId, isCommitting, runRestore],
  );

  return {
    mode,
    isActive: mode !== "idle",
    keptDraft: preserved?.draft ?? null,
    previewVersion,
    previewLoading: mode === "preview" && previewQuery.isLoading,
    startPreview,
    diffBase,
    diffCompareLabel:
      mode !== "diff" || !diffCompare
        ? null
        : diffCompare.kind === "current"
          ? "current draft"
          : `v${diffCompare.version.version_number}`,
    diffLoading:
      mode === "diff" &&
      (diffBaseQuery.isLoading || (diffCompare?.kind === "version" && diffCompareQuery.isLoading)),
    diffResult,
    startDiff,
    exit,
    restoreVersion,
    isRestoring,
    unsettledRestore,
  };
}
