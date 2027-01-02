import { useState, type Dispatch, type SetStateAction } from "react";
import { onlineManager, useQueryClient } from "@tanstack/react-query";
import type { Node } from "@xyflow/react";
import toast from "react-hot-toast";
import { fetchDevicesByIds } from "@/api/inventory";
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
  DEVICES_UNREAD_COMMIT_TEXT,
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

/** One Commit from its press to its last answer: the page as it was then, and what it sends with. */
interface Commit extends LiveEditCommitInputs {
  reservation: Reservation;
  /** Each device of the canvas as the canvas draws it, by its id. */
  drawnNames: Map<string, string>;
  /** A device by the name the canvas draws, else by what the page read of it. */
  nameOf: DeviceNameLookup;
  readReservation: () => Promise<Reservation>;
  /** The devices the reservation holds now. A PATCH names the whole set, so each one starts
   * from this: a device added elsewhere since the page read the reservation stays (#2320). */
  readBooked: () => Promise<string[]>;
  sendDeviceSet: (deviceIds: string[]) => Promise<unknown>;
  sendCanvas: () => Promise<ForkSaveResult>;
  openConflict: (conflict: ForkConflictDetail) => void;
}

// Why the page has no reservation; while its read is out there is no more to say of it.
const NO_RESERVATION_TEXT: Partial<Record<LiveEditReservationStatus, string>> = {
  "not-owner": NOT_OWNER_COMMIT_TEXT,
  failed: RESERVATION_UNREAD_COMMIT_TEXT,
};

/**
 * The reservation a Commit may start on, or null after saying why none may. The bar offers
 * no Commit in most of these states; a press that reaches the page all the same is judged
 * here.
 */
function reservationToCommit(inputs: LiveEditCommitInputs): Reservation | null {
  const { reservation, reservationStatus } = inputs;
  if (!inputs.forkLoaded) {
    // The canvas is still empty: a save of it would release every wire the fork holds.
    toast.error("The reservation fork is still loading; try again in a moment");
    return null;
  }
  // The canvas is a version's, or is about to be replaced by the restored one, or may be
  // older than the stored draft (issue #2241).
  if (inputs.isCanvasReplaced) return null;
  if (inputs.hasInvalidLines) {
    toast.error("Fix unreachable edges before committing");
    return null;
  }
  // Which devices are new is told from the set the reservation holds: without it every
  // device of the canvas would count as added (issue #1319).
  if (!reservation) {
    toast.error(
      NO_RESERVATION_TEXT[reservationStatus] ??
        "The reservation is still loading; try again in a moment",
    );
    return null;
  }
  // TanStack Query would keep its requests back until the network returns, with no word,
  // and the canvas would be held until then. This is the state it goes by, so nothing it
  // would have sent is refused.
  if (!onlineManager.isOnline()) {
    toastErrorUntilDismissed(OFFLINE_COMMIT_TEXT, { id: OFFLINE_COMMIT_TOAST_ID });
    return null;
  }
  return reservation;
}

/**
 * The booked devices the person took off the canvas, never one the canvas did not hold
 * (TOPO-UIFORK-17). Null, after saying why, when they cannot be told, or when the Commit
 * would leave the reservation with no device: that is refused (RES-PATCH-6), so it is said
 * before the canvas is stored without them.
 */
async function devicesTakenOff(commit: Commit): Promise<string[] | null> {
  const { reservation, deviceIds, devicesHeld } = commit;
  let removed: string[];
  let unread = COMMITTED_CANVAS_UNREAD_TEXT;
  try {
    removed = await devicesHeld.takenOff(
      reservation,
      deviceIds,
      () => {
        unread = RESERVATION_UNREAD_COMMIT_TEXT;
        return commit.readReservation();
      },
      (ids) => {
        unread = DEVICES_UNREAD_COMMIT_TEXT;
        return fetchDevicesByIds(ids);
      },
    );
  } catch {
    toast.error(unread);
    return null;
  }
  if (deviceIds.length === 0 && removed.length === reservation.device_ids.length) {
    toast.error(NO_DEVICE_COMMIT_TEXT);
    return null;
  }
  return removed;
}

/**
 * Adds the newly drawn devices to the reservation, and takes none off: one taken off the
 * canvas leaves after the save. Whether the save may go out: it would be refused for a
 * device the reservation does not hold (issue #701).
 */
async function addDevices(commit: Commit, added: string[]): Promise<boolean> {
  const { deviceIds, devicesHeld } = commit;
  let booked: string[];
  try {
    booked = await commit.readBooked();
  } catch {
    toast.error(RESERVATION_UNREAD_COMMIT_TEXT);
    return false;
  }
  try {
    await commit.sendDeviceSet([...new Set([...booked, ...deviceIds])]);
    devicesHeld.added(added);
    return true;
  } catch (err) {
    // They may be booked all the same: taking one off the canvas again takes it off the
    // reservation, whose set is read again for that.
    if (!knownUnchanged(responseStatus(err))) {
      devicesHeld.added(added);
      void commit.readBooked().catch(() => undefined);
    }
    toastReservationSaveFailure(
      err,
      "Failed to update the reservation's device set",
      commit.nameOf,
      COMMIT_WITHOUT_NEW_DEVICES_TEXT,
    );
    return false;
  }
}

// What the person is told when the fork save fails, by what became of it. The drawing
// stays as it is each time, so it can be worked on and committed again.
const ON_REFUSAL: {
  [K in ForkSaveRefusalKind]: (detail: ForkSaveRefusalDetails[K], commit: Commit) => void;
} = {
  "port claimed": (conflict, { openConflict }) => openConflict(conflict),
  "device not booked": ({ device_ids }, { drawnNames }) => {
    const names = device_ids.map((deviceId) => {
      const name = drawnNames.get(deviceId);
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
  commit: Commit,
): void {
  ON_REFUSAL[kind](detail, commit);
}

/** The save's answer, or undefined after telling the person what a refused one came to. */
async function saveCanvas(commit: Commit): Promise<ForkSaveResult | undefined> {
  try {
    return await commit.sendCanvas();
  } catch (err) {
    answerRefusal(forkSaveRefusal(err), commit);
    return undefined;
  }
}

/** The canvas is stored: nothing said of it before stands, and no draft of it is owed. */
function recordSaved(commit: Commit, result: ForkSaveResult, removed: string[]): void {
  // The canvas that was sent, not the one on screen now.
  commit.autosave.markClean(commit.canvas);
  commit.devicesHeld.committed(commit.deviceIds, removed);
  commit.setDraftOfVersion(result.version_number);
  commit.setRouteProblems([]);
  // The save judged every line with chosen ports again (issue #1066): one it skipped is
  // marked, and an earlier mark of that kind goes.
  commit.setServerEdgeProblems((current) =>
    applySkippedConstrainedEdges(current, result.constrained_edges_skipped),
  );
}

/** Says what the save released and built, by the names of the devices (issue #2140). */
function toastSaved(commit: Commit, result: ForkSaveResult, removed: string[]): void {
  // Object.fromEntries defines each entry, so a device id named like an inherited member is
  // an own key (issue #1772).
  const names = Object.fromEntries([
    ...removed.flatMap((deviceId) => {
      const name = commit.takenOffNameOf(deviceId);
      return name === undefined ? [] : [[deviceId, name]];
    }),
    ...commit.drawnNames,
  ]);
  const deviceLabels = forkSaveDeviceLabels(names, commit.storedNodes);
  // A line the save could not wire is a warning, which must not be lost to the timer.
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
}

/** Takes the devices off the reservation. A failure is not told as a failed save: the
 * canvas is stored, and these devices are still owed (issue #2240). */
async function removeDevices(commit: Commit, removed: string[]): Promise<void> {
  try {
    const booked = await commit.readBooked();
    const kept = booked.filter((deviceId) => !removed.includes(deviceId));
    if (kept.length < booked.length) await commit.sendDeviceSet(kept);
    commit.devicesHeld.committed(commit.deviceIds, []);
  } catch (err) {
    toastDeviceSetAfterSave(err, removed, commit.nameOf);
  }
}

/**
 * The steps of a Commit, each only after the one before it was answered. The order is the
 * server's: a device joins the reservation before the save, which is refused for a canvas
 * that draws one the reservation does not hold, and leaves it after the save, since a
 * removal prunes the wiring of the SAVED canvas and not of the draft (ADR 0006).
 */
async function carryOut(commit: Commit, added: string[]): Promise<void> {
  const removed = await devicesTakenOff(commit);
  if (removed === null) return;
  if (added.length > 0 && !(await addDevices(commit, added))) return;
  const result = await saveCanvas(commit);
  if (result === undefined) return;
  recordSaved(commit, result, removed);
  toastSaved(commit, result, removed);
  if (removed.length > 0) await removeDevices(commit, removed);
}

/**
 * Live edit's Commit (ADR 0006 Decision 6): the reservation's devices and its fork become
 * what the canvas draws. The topology the reservation was made from is never written.
 *
 * `commit` settles once the last request is answered, and holds the canvas until then
 * (`setIsCommitting`, TOPO-UIFORK-18). `saveConflict` is the port claim a refused save
 * named, until `closeSaveConflict`.
 */
export function useLiveEditCommit(inputs: LiveEditCommitInputs) {
  const queryClient = useQueryClient();
  const updateReservation = useUpdateReservation();
  const saveFork = useSaveReservationFork();
  const [saveConflict, setSaveConflict] = useState<ForkConflictDetail | null>(null);

  const commit = async (): Promise<void> => {
    const { reservationId, readMode, canvas, deviceIds, takenOffNameOf, setIsCommitting } = inputs;
    if (!reservationId) return;
    const reservation = reservationToCommit(inputs);
    if (!reservation) return;
    const added = deviceIds.filter((deviceId) => !reservation.device_ids.includes(deviceId));
    const drawnNames = new Map(
      canvas.nodes
        .filter(isDeviceNode)
        .map((node) => [(node.data as DeviceNodeData).device.id, nodeDisplayName(node)]),
    );
    // What an earlier Commit left on screen no longer stands.
    dismissDeviceSetAfterSave();
    toast.dismiss(OFFLINE_COMMIT_TOAST_ID);
    toast.dismiss(COMMIT_MAY_BE_STORED_TOAST_ID);
    setIsCommitting(true);
    try {
      await carryOut(
        {
          ...inputs,
          reservation,
          drawnNames,
          nameOf: (deviceId) => drawnNames.get(deviceId) ?? takenOffNameOf(deviceId),
          readReservation: () => readReservationAgain(queryClient, reservationId, readMode),
          readBooked: () => readReservationDeviceIds(queryClient, reservationId, readMode),
          sendDeviceSet: (device_ids) =>
            updateReservation.mutateAsync({ id: reservationId, data: { device_ids } }),
          sendCanvas: () => saveFork.mutateAsync({ reservationId, canvasData: canvas }),
          openConflict: setSaveConflict,
        },
        added,
      );
    } finally {
      setIsCommitting(false);
    }
  };

  return { commit, saveConflict, closeSaveConflict: () => setSaveConflict(null) };
}
