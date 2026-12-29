import { useCallback, useState, type Dispatch, type SetStateAction } from "react";
import { onlineManager, useQueryClient } from "@tanstack/react-query";
import type { Node } from "@xyflow/react";
import toast from "react-hot-toast";
import {
  readReservationAgain,
  readReservationDeviceIds,
  useSaveReservationFork,
  useUpdateReservation,
} from "@/api/reservations";
import { ForkSaveResultToast } from "@/components/topology-editor/ForkSaveResultToast";
import type { LiveEditReservationStatus } from "@/components/topology-editor/LiveEditBar";
import type { useCanvasDevicesHeld } from "@/hooks/useCanvasDevicesHeld";
import type { ForkAutosaveController } from "@/hooks/useForkAutosave";
import { canvasNodeLabel, isDeviceNode } from "@/lib/canvasNodes";
import { nodeDisplayName } from "@/lib/canvasConnect";
import { UNKNOWN_DEVICE_LABEL } from "@/lib/canvasValues";
import {
  COMMITTED_CANVAS_UNREAD_TEXT,
  COMMIT_MAY_BE_STORED_TEXT,
  COMMIT_MAY_BE_STORED_TOAST_ID,
  COMMIT_WITHOUT_NEW_DEVICES_TEXT,
  NO_DEVICE_COMMIT_TEXT,
  OFFLINE_COMMIT_TEXT,
  OFFLINE_COMMIT_TOAST_ID,
  RESERVATION_UNREAD_COMMIT_TEXT,
  dismissDeviceSetAfterSave,
  knownUnchanged,
  toastDeviceSetAfterSave,
} from "@/lib/deviceSetAfterSave";
import { applySkippedConstrainedEdges, type ServerEdgeProblems } from "@/lib/edgeProblems";
import { detailText, responseStatus, type DeviceNameLookup } from "@/lib/errors";
import {
  forkSaveRefusal,
  type ForkSaveRefusal,
  type ForkSaveRefusalDetails,
  type ForkSaveRefusalKind,
} from "@/lib/forkSaveRefusal";
import { forkSaveDeviceLabels } from "@/lib/forkSaveResult";
import {
  isBlockingRouteProblem,
  resolveRouteProblems,
  routingSentence,
  type ResolvedRouteProblem,
} from "@/lib/l3";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { NOT_OWNER_COMMIT_TEXT, type ReservationReadMode } from "@/lib/reservationStatus";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { toastReservationSaveFailure } from "@/lib/windowConflictToast";
import type { ForkConflictDetail, ForkSaveResult, Reservation } from "@/types/reservation.types";
import type { CanvasData, CanvasNodeData, DeviceNodeData } from "@/types/topology.types";

/** What a Commit needs of the page, as it stands in the render the Commit is pressed in. */
export interface LiveEditCommitInputs {
  /** Null outside live edit, where a Commit does nothing. */
  reservationId: string | null;
  /** The reservation as the page read it; null while that read is out or after it failed. */
  reservation: Reservation | null;
  reservationStatus: LiveEditReservationStatus;
  /** Which route answers the reads of the reservation to this account. */
  readMode: ReservationReadMode | undefined;
  /** The fork's canvas is on screen. Before that the canvas is empty and not the person's. */
  forkLoaded: boolean;
  /** A stored version stands in for the canvas, or a restore is replacing it. */
  isCanvasReplaced: boolean;
  /** The canvas has a line drawn red. */
  hasInvalidLines: boolean;
  /** The person's own canvas as a save sends it, and the devices it draws. */
  canvas: CanvasData;
  deviceIds: string[];
  /** The fork's nodes as last read, which name a device the save released a line of. */
  storedNodes: Node<CanvasNodeData>[] | null | undefined;
  /** The name of a booked device the canvas no longer draws. */
  takenOffNameOf: DeviceNameLookup;
  devicesHeld: ReturnType<typeof useCanvasDevicesHeld>;
  autosave: Pick<ForkAutosaveController, "markClean" | "storedIsUnknown">;
  setIsCommitting: (isCommitting: boolean) => void;
  setDraftOfVersion: (versionNumber: number) => void;
  setRouteProblems: (problems: ResolvedRouteProblem[]) => void;
  setServerEdgeProblems: Dispatch<SetStateAction<ServerEdgeProblems>>;
}

/** What answering a refused save needs of the Commit. */
interface RefusedSave extends Pick<LiveEditCommitInputs, "canvas" | "autosave" | "setRouteProblems"> {
  /** Each device of the canvas as the canvas draws it, by its id. */
  canvasLabels: Map<string, string>;
  setSaveConflict: (conflict: ForkConflictDetail) => void;
}

// What the person is told when the fork save fails, by what became of it. The drawing
// stays as it is each time, so it can be worked on and committed again.
const ON_REFUSAL: {
  [K in ForkSaveRefusalKind]: (detail: ForkSaveRefusalDetails[K], save: RefusedSave) => void;
} = {
  "port claimed": (conflict, { setSaveConflict }) => setSaveConflict(conflict),
  "device not booked": ({ device_ids }, { canvasLabels }) => {
    const names = device_ids.map((deviceId) => {
      const name = canvasLabels.get(deviceId);
      return name === undefined ? UNKNOWN_DEVICE_LABEL : isolated(name);
    });
    toast.error(`These devices are not part of the reservation: ${names.join(", ")}`, {
      className: BREAK_ANYWHERE_CLASS,
    });
  },
  "routes refused": ({ invalid_routes }, { canvas, setRouteProblems }) => {
    // Resolved against the canvas that was sent: an index alone could name another route
    // after an edit. The count leaves out what is only informational.
    setRouteProblems(resolveRouteProblems(invalid_routes, canvas.nodes));
    const count = invalid_routes.filter(isBlockingRouteProblem).length;
    toast.error(`Routing intent refused: ${count} problem${count === 1 ? "" : "s"}`);
  },
  "routes unreadable": ({ message, node_id }, { canvas }) => {
    const label = canvasNodeLabel(canvas.nodes.find((n) => n.id === node_id));
    const reason = routingSentence(detailText(message, "no reason given"), label);
    toast.error(`Routing intent malformed: ${reason}`, { className: BREAK_ANYWHERE_CLASS });
  },
  "routes unchecked": () =>
    toast.error("Could not verify routing intent: inventory unavailable"),
  "may be stored": (_, { autosave }) => {
    autosave.storedIsUnknown();
    toastErrorUntilDismissed(COMMIT_MAY_BE_STORED_TEXT, { id: COMMIT_MAY_BE_STORED_TOAST_ID });
  },
  refused: (sentence) => toast.error(sentence),
};

function answerRefusal<K extends ForkSaveRefusalKind>(
  { kind, detail }: ForkSaveRefusal<K>,
  save: RefusedSave,
): void {
  ON_REFUSAL[kind](detail, save);
}

/**
 * Live edit's Commit (ADR 0006 Decision 6), and the port conflict a refused one opens.
 * `commit` settles once the Commit's last request is answered; it never rejects for a
 * request that failed.
 */
export function useLiveEditCommit({
  reservationId,
  reservation: liveReservation,
  reservationStatus,
  readMode,
  forkLoaded,
  isCanvasReplaced,
  hasInvalidLines: hasInvalidEdges,
  canvas: persistableCanvas,
  deviceIds: allDeviceIds,
  storedNodes,
  takenOffNameOf,
  devicesHeld: canvasDevicesHeld,
  autosave,
  setIsCommitting,
  setDraftOfVersion,
  setRouteProblems,
  setServerEdgeProblems,
}: LiveEditCommitInputs) {
  const queryClient = useQueryClient();
  const updateReservation = useUpdateReservation();
  const saveFork = useSaveReservationFork();
  const [saveConflict, setSaveConflict] = useState<ForkConflictDetail | null>(null);
  const closeSaveConflict = useCallback(() => setSaveConflict(null), []);

  // Live-edit commit (ADR 0006 Decision 6): re-point the reservation's device
  // set for any device newly drawn onto the canvas, THEN reconcile the
  // reservation's FORK against the canvas. Ordering is load-bearing (issue
  // #701): cabling's fork endpoint-membership check 409s a save whose canvas
  // names a device outside the reservation's device set, and reservations
  // computes that set from the reservation row at call time, so a device
  // drawn onto the canvas must join the reservation BEFORE the save runs, or
  // the very first commit that adds it would be refused. A removed device is
  // the opposite ordering and stays there: the device-set PATCH for a
  // removal runs AFTER a successful save, because PATCH-remove prunes wiring
  // off the SAVED intended set (docs/design/0006-fork-reconcile-and-as-built.md),
  // never the draft canvas, so pruning before the save would prune against a
  // set that has not yet caught up with this canvas. The fork save replaces
  // the old parent-topology PUT: it appends a fork version and leaves the
  // parent's TopologyVersion history byte-for-byte unchanged.
  // Blocked when the validator reports any invalid edge, including chosen
  // ports with no cable between them (issue #1007). The fork save itself does
  // not refuse such an edge: it builds nothing for it and still answers 200,
  // naming it in `constrained_edges_skipped`, which the save toast lists (a
  // cable removed between the validation and the save lands there).
  const commit = useCallback(async () => {
    if (!reservationId) return;
    // LiveEditBar disables the Commit button until forkLoaded, but a
    // keyboard activation or a programmatic trigger could still reach this
    // handler in the hydration window (fork fetched, hydrateAndLoadCanvas
    // not yet finished). The store holds no nodes until forkLoaded flips, so
    // committing now would save an empty canvas as a new fork version
    // (releasing any wiring the fork already holds) and then PATCH an empty
    // device_ids, which the reservations schema 422s. Guard here too, before
    // computing device sets, so the disabled button is defense in depth
    // rather than the only guard.
    if (!forkLoaded) {
      toast.error("The reservation fork is still loading; try again in a moment");
      return;
    }
    // The bar offers no Commit then (issue #2241): the canvas is a version's, or is
    // about to be replaced by the restored one, or may be older than the stored draft.
    if (isCanvasReplaced) return;
    if (hasInvalidEdges) {
      toast.error("Fix unreachable edges before committing");
      return;
    }
    // Issue #1319: the device-set union below needs the reservation's own
    // current set. Without it (still loading, or the read failed) the union
    // would start from nothing, every canvas device would count as added, and
    // the pre-save PATCH would drop the devices not yet removed from the
    // canvas. Fail closed: no PATCH, no fork save.
    if (!liveReservation) {
      toast.error(
        reservationStatus === "not-owner"
          ? NOT_OWNER_COMMIT_TEXT
          : reservationStatus === "failed"
            ? RESERVATION_UNREAD_COMMIT_TEXT
            : "The reservation is still loading; try again in a moment",
      );
      return;
    }
    // TanStack Query would keep its requests back until the network returns, with no
    // word, and the canvas would be held until then. This is the state it goes by, so
    // nothing it would have sent is refused.
    if (!onlineManager.isOnline()) {
      toastErrorUntilDismissed(OFFLINE_COMMIT_TEXT, { id: OFFLINE_COMMIT_TOAST_ID });
      return;
    }
    const currentDeviceIds = liveReservation.device_ids;
    const addedDeviceIds = allDeviceIds.filter((deviceId) => !currentDeviceIds.includes(deviceId));
    // Each device of this canvas as the canvas draws it: a refusal that names
    // devices by id is written with these (issues #1939, #2152).
    const canvasLabels = new Map(
      persistableCanvas.nodes
        .filter(isDeviceNode)
        .map((node) => [(node.data as DeviceNodeData).device.id, nodeDisplayName(node)]),
    );
    // A device the canvas no longer draws is named by what the page read of it.
    const nameOf = (deviceId: string) =>
      canvasLabels.get(deviceId) ?? takenOffNameOf(deviceId);
    dismissDeviceSetAfterSave();
    toast.dismiss(OFFLINE_COMMIT_TOAST_ID);
    toast.dismiss(COMMIT_MAY_BE_STORED_TOAST_ID);
    setIsCommitting(true);
    // The PATCH names the whole set, so each one starts from the set as it is booked
    // now: a device added elsewhere since the page read the reservation stays (#2320).
    const readBooked = () =>
      readReservationDeviceIds(queryClient, reservationId, readMode);
    try {
      // Only what the person took off the canvas leaves the reservation, never a booked
      // device the canvas did not hold (TOPO-UIFORK-17, issue #2320).
      let removedDeviceIds: string[];
      let unread = COMMITTED_CANVAS_UNREAD_TEXT;
      try {
        removedDeviceIds = await canvasDevicesHeld.takenOff(liveReservation, allDeviceIds, () => {
          unread = RESERVATION_UNREAD_COMMIT_TEXT;
          return readReservationAgain(
            queryClient,
            reservationId,
            readMode,
          );
        });
      } catch {
        toast.error(unread);
        return;
      }
      // An empty device set is refused (RES-PATCH-6): said before the save, so the
      // canvas is not stored without it.
      if (allDeviceIds.length === 0 && removedDeviceIds.length === currentDeviceIds.length) {
        toast.error(NO_DEVICE_COMMIT_TEXT);
        return;
      }
      if (addedDeviceIds.length > 0) {
        // A pure add: union with the current set so a device the user has not
        // yet removed from the canvas is never dropped early. A PATCH failure
        // here must block the save outright, since saving now would still 409.
        let booked: string[];
        try {
          booked = await readBooked();
        } catch {
          toast.error(RESERVATION_UNREAD_COMMIT_TEXT);
          return;
        }
        try {
          await updateReservation.mutateAsync({
            id: reservationId,
            data: { device_ids: [...new Set([...booked, ...allDeviceIds])] },
          });
          canvasDevicesHeld.added(addedDeviceIds);
        } catch (err) {
          // They may be booked all the same: taking one off the canvas again takes it off
          // the reservation, whose set is read again for that.
          if (!knownUnchanged(responseStatus(err))) {
            canvasDevicesHeld.added(addedDeviceIds);
            void readBooked().catch(() => undefined);
          }
          // A window conflict names each refused device, as the canvas draws
          // it, and when it is free again (issue #1939); for one the canvas does
          // not hold the lookup answers nothing and the toast says so in words,
          // never with its id (issue #2140, `windowConflictLines`).
          toastReservationSaveFailure(
            err,
            "Failed to update the reservation's device set",
            nameOf,
            COMMIT_WITHOUT_NEW_DEVICES_TEXT,
          );
          return;
        }
      }

      let result: ForkSaveResult;
      try {
        result = await saveFork.mutateAsync({
          reservationId,
          canvasData: persistableCanvas,
        });
      } catch (err) {
        answerRefusal(forkSaveRefusal(err), {
          canvas: persistableCanvas,
          canvasLabels,
          autosave,
          setSaveConflict,
          setRouteProblems,
        });
        return;
      }

      // The reconcile captured this canvas, the one it was sent: no draft of it is owed.
      autosave.markClean(persistableCanvas);
      canvasDevicesHeld.committed(allDeviceIds, removedDeviceIds);
      setDraftOfVersion(result.version_number);
      // A successful save means any prior routing-intent refusal no longer
      // applies to what is now on the fork (issue #34): clear rather than
      // leave a stale red badge/reason line from before this commit.
      setRouteProblems([]);
      // Issue #1066: the save re-judged every port-constrained line on the
      // canvas it just stored; its skipped list replaces the no_port_path
      // verdicts (an edit since the last PUT may have fixed or broken one).
      setServerEdgeProblems((current) =>
        applySkippedConstrainedEdges(current, result.constrained_edges_skipped),
      );
      // Issue #1007: a line the save could not wire on its chosen ports is
      // named in the toast by device name, and such a toast stays until
      // dismissed so the warning is not lost to the auto-hide timer.
      // Issue #1784: each device is named as the canvas draws it
      // (nodeDisplayName), so one stored with no name reads "Unnamed device".
      // Built with Object.fromEntries, which defines each entry, so a device
      // id named like an inherited member is an own key (issue #1772).
      // Issue #2140: the released and built lists name devices from the same
      // map, which also holds the fork's devices as stored before this save,
      // so a line released with a device the save took off still has a name.
      const deviceLabels = forkSaveDeviceLabels(
        Object.fromEntries([
          ...removedDeviceIds.flatMap((deviceId) => {
            const name = takenOffNameOf(deviceId);
            return name === undefined ? [] : [[deviceId, name]];
          }),
          ...canvasLabels,
        ]),
        storedNodes,
      );
      const hasSkippedLines = (result.constrained_edges_skipped?.length ?? 0) > 0;
      toast.custom(
        (t) => (
          <ForkSaveResultToast
            result={result}
            deviceLabels={deviceLabels}
            onDismiss={() => toast.dismiss(t.id)}
          />
        ),
        hasSkippedLines ? { duration: Infinity } : undefined,
      );
      // Take the removed devices off now that the save is durable. A failure here
      // must not be reported as a failed save, it gets its own message: the
      // devices still on the reservation, why, and what to do (issue #2240).
      if (removedDeviceIds.length > 0) {
        try {
          const booked = await readBooked();
          const kept = booked.filter((deviceId) => !removedDeviceIds.includes(deviceId));
          if (kept.length < booked.length) {
            await updateReservation.mutateAsync({ id: reservationId, data: { device_ids: kept } });
          }
          canvasDevicesHeld.committed(allDeviceIds, []);
        } catch (err) {
          toastDeviceSetAfterSave(err, removedDeviceIds, nameOf);
        }
      }
    } finally {
      setIsCommitting(false);
    }
  }, [
    reservationId,
    forkLoaded,
    isCanvasReplaced,
    hasInvalidEdges,
    liveReservation,
    reservationStatus,
    saveFork,
    autosave,
    persistableCanvas,
    updateReservation,
    allDeviceIds,
    storedNodes,
    takenOffNameOf,
    canvasDevicesHeld,
    queryClient,
    readMode,
    setIsCommitting,
    setDraftOfVersion,
    setRouteProblems,
    setServerEdgeProblems,
  ]);

  return { commit, saveConflict, closeSaveConflict };
}
