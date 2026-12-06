import { useCallback, useEffect, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";

import { fetchForkVersion, forkVersionKey, useForkVersion, useRestoreForkVersion } from "@/api/reservations";
import type { ForkVersionDetail, ForkVersionSummary } from "@/types/reservation.types";
import type { CanvasData, DeviceNodeData, LayerEdgeData } from "@/types/topology.types";
import { buildForkDiffOverlayCanvas, diffForkCanvases, type ForkCanvasDiff } from "@/lib/forkDiff";
import { hydrateAndLoadCanvas } from "@/lib/canvasHydration";
import { errorDetail } from "@/lib/errors";

export type ForkHistoryViewMode = "idle" | "preview" | "diff";

export type ForkDiffCompareTarget =
  | { kind: "version"; version: ForkVersionSummary }
  | { kind: "current" };

interface UseForkVersionPreviewParams {
  reservationId: string | null;
  // The live draft canvas (the editor's current nodes/edges), captured fresh
  // on every render. Used as the "current draft" side of a diff and as the
  // snapshot restored when the history view exits.
  currentCanvas: CanvasData | null;
  loadCanvas: (canvas: CanvasData) => void;
  // Fires the fork's debounced autosave immediately if a pending edit exists
  // (ForkAutosaveController.flush), called before this hook hijacks the
  // canvas store. Without this an edit made just before Preview/Diff sits
  // unsaved: the autosave effect's own cleanup only CANCELS a pending PUT
  // when it gets disabled (which entering a history view does, via
  // isReadOnly), it never sends one first.
  flushAutosave: () => void;
}

export interface UseForkVersionPreviewResult {
  mode: ForkHistoryViewMode;
  // True whenever a history view (preview or diff) has taken over the canvas:
  // callers lock editing, the wiring dialog, and Save on this.
  isActive: boolean;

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

  restoreVersion: (version: ForkVersionSummary) => Promise<void>;
  isRestoring: boolean;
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
 * canvas_data server-side; nothing is wired until the caller's own Save.
 */
export function useForkVersionPreview({
  reservationId,
  currentCanvas,
  loadCanvas,
  flushAutosave,
}: UseForkVersionPreviewParams): UseForkVersionPreviewResult {
  const [mode, setMode] = useState<ForkHistoryViewMode>("idle");
  const [previewVersion, setPreviewVersion] = useState<ForkVersionSummary | null>(null);
  const [diffBase, setDiffBase] = useState<ForkVersionSummary | null>(null);
  const [diffCompare, setDiffCompare] = useState<ForkDiffCompareTarget | null>(null);

  // The live draft as it stood the instant a history view was entered. Used
  // both to restore on exit and as the "current draft" side of a diff, since
  // by the time a diff resolves the store itself may already be painting a
  // locked, annotated canvas rather than the real draft. State, not a ref: it
  // is read during render (to build the diff), and a ref may not be read
  // there.
  const [preservedCanvas, setPreservedCanvas] = useState<CanvasData | null>(null);

  const queryClient = useQueryClient();
  const restoreMutation = useRestoreForkVersion(reservationId ?? "");

  const enterHistoryView = useCallback(() => {
    // Flush BEFORE the snapshot: latestRef inside useForkAutosave already
    // captures whatever is live right now, so ordering only matters in that
    // flush must run before loadCanvas below ever overwrites the store with
    // a preview/diff/restored canvas.
    flushAutosave();
    setPreservedCanvas((prev) => prev ?? currentCanvas ?? { nodes: [], edges: [] });
  }, [currentCanvas, flushAutosave]);

  const exit = useCallback(() => {
    if (preservedCanvas) {
      loadCanvas(preservedCanvas);
    }
    setPreservedCanvas(null);
    setMode("idle");
    setPreviewVersion(null);
    setDiffBase(null);
    setDiffCompare(null);
  }, [loadCanvas, preservedCanvas]);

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
      ? preservedCanvas
      : (diffCompareQuery.data?.canvas_data ?? null);

  const diffReady =
    mode === "diff" &&
    !!diffBaseQuery.data &&
    (diffCompare?.kind === "current" || !!diffCompareQuery.data);

  const diffResult = useMemo<ForkCanvasDiff | null>(() => {
    if (!diffReady) return null;
    return diffForkCanvases(diffBaseQuery.data?.canvas_data ?? null, diffCompareCanvas);
  }, [diffReady, diffBaseQuery.data, diffCompareCanvas]);

  // Push the resolved preview/diff canvas onto the shared editor store once
  // it is ready. Preview ghosts the whole canvas (isProposal, matching the
  // parent-topology HistoryPanel's own preview treatment); diff shows the
  // compare side at full opacity with only the changed edges colored, since
  // the compare side can be the live draft itself, which should not look
  // like an AI ghost proposal. Both route through hydrateAndLoadCanvas
  // (issue #622 review), not a raw loadCanvas: a version's canvas_data comes
  // straight off the server and can carry thin nodes (`{ device: { id } }`
  // with no name/topology_type), exactly like the normal fork/topology load
  // path this mirrors.
  useEffect(() => {
    let cancelled = false;
    if (mode === "preview" && previewQuery.data?.canvas_data) {
      const canvas = previewQuery.data.canvas_data;
      const ghosted: CanvasData = {
        ...canvas,
        nodes: canvas.nodes.map((n) => ({
          ...n,
          data: { ...(n.data as DeviceNodeData), isProposal: true },
        })),
        edges: canvas.edges.map((e) => ({
          ...e,
          data: { ...((e.data as LayerEdgeData | undefined) ?? { layer: "L1" }), isProposal: true },
        })),
      };
      void hydrateAndLoadCanvas(ghosted, (hydrated) => {
        if (!cancelled) loadCanvas(hydrated);
      });
    } else if (mode === "diff" && diffResult && diffCompareCanvas) {
      const overlay = buildForkDiffOverlayCanvas(diffCompareCanvas, diffResult);
      void hydrateAndLoadCanvas(overlay, (hydrated) => {
        if (!cancelled) loadCanvas(hydrated);
      });
    }
    return () => {
      cancelled = true;
    };
  }, [mode, previewQuery.data, diffResult, diffCompareCanvas, loadCanvas]);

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

  const restoreVersion = useCallback(
    async (version: ForkVersionSummary) => {
      if (!reservationId) return;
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
      try {
        detail =
          queryClient.getQueryData<ForkVersionDetail>(forkVersionKey(reservationId, version.id)) ??
          (await fetchForkVersion(reservationId, version.id));
      } catch (err: unknown) {
        // The restore was never sent.
        toast.error(errorDetail(err, "Failed to restore version"));
        return;
      }
      try {
        await restoreMutation.mutateAsync(version.id);
      } catch {
        // `useRestoreForkVersion`'s onError has shown the refusal.
        return;
      }
      // Clear the history-view state directly (not via exit(), which would
      // load the stale preservedCanvas onto the store first) so the ONLY
      // visible canvas write here is the restored version itself; a null
      // canvas_data still replaces the stale draft, with an empty canvas.
      setPreservedCanvas(null);
      setMode("idle");
      setPreviewVersion(null);
      setDiffBase(null);
      setDiffCompare(null);
      await hydrateAndLoadCanvas(detail.canvas_data ?? { nodes: [], edges: [] }, loadCanvas);
    },
    [reservationId, queryClient, restoreMutation, loadCanvas],
  );

  return {
    mode,
    isActive: mode !== "idle",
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
    isRestoring: restoreMutation.isPending,
  };
}
