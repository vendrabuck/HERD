import { useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { Node } from "@xyflow/react";
import { fetchForkVersion, forkVersionKey } from "@/api/reservations";
import { isDeviceShapedNode } from "@/lib/canvasNodes";
import type { ForkVersionDetail, ForkVersionSummary, Reservation } from "@/types/reservation.types";
import type { CanvasNodeData, DeviceNodeData } from "@/types/topology.types";

type CanvasNodes = Node<CanvasNodeData>[];

// A canvas stored through the API may spell a device id in capitals.
const same = (deviceId: string) => deviceId.toLowerCase();

const deviceIdsIn = (nodes: CanvasNodes): string[] =>
  nodes
    .filter(isDeviceShapedNode)
    .map((n) => (n.data as DeviceNodeData).device.id as unknown)
    .filter((id): id is string => typeof id === "string");

type Booked = Pick<Reservation, "device_ids" | "device_added_at">;

/** Whether the device was on the reservation when the version was saved. Not when either
 * time is unknown. */
function joinedBefore(addedAt: string | undefined, version: ForkVersionSummary): boolean {
  return addedAt !== undefined && Date.parse(addedAt) <= Date.parse(version.created_at);
}

/** The version a stored draft was edited from: the one it names, or the last one when it
 * names none, since a Commit stores its canvas as both and a restore replaces the draft.
 * Null when it names one that is not listed. */
function versionOf(
  draftOfVersion: number | undefined,
  versions: readonly ForkVersionSummary[] | undefined,
): ForkVersionSummary | null {
  const found =
    draftOfVersion === undefined
      ? versions?.[0]
      : versions?.find((v) => v.version_number === draftOfVersion);
  return found ?? null;
}

/**
 * Which booked devices a live-edit Commit takes off the reservation (TOPO-UIFORK-17,
 * issue #2320): only those the person took off the canvas. A booked device the canvas
 * never held (a dynamic instance, one added with Edit Resources) is not one of them, and
 * neither is one of which that cannot be told.
 *
 * `held` is every device the fork's canvas held when this page opened it or last
 * committed it, and `restored` every device of the version last restored onto it. One of
 * those that is booked and no longer drawn was taken off here. `saved` is the version the
 * opened draft was edited from: a device it draws and that draft did not was taken off in
 * an earlier visit, unless it joined the reservation after that version (removed and added
 * again with Edit Resources, which takes it off the draft and not off the version). Never
 * a newer version: a draft stored by an editor opened before that one was committed lacks
 * what it added, and nobody took that off.
 */
export function useCanvasDevicesHeld(reservationId: string | null) {
  const queryClient = useQueryClient();
  const heldRef = useRef(new Set<string>());
  const restoredRef = useRef(new Set<string>());
  const savedRef = useRef<ForkVersionSummary | null>(null);

  return useMemo(() => {
    const hold = (ids: readonly string[]) => ids.forEach((id) => heldRef.current.add(same(id)));
    const isHeld = (id: string) => heldRef.current.has(same(id)) || restoredRef.current.has(same(id));
    return {
      /** The fork's draft is on screen, with these nodes; null when none was stored. Nobody
       * took a device off that one, so no version says anything. `draftOfVersion` is what
       * the stored draft names. Answers what the drafts this page stores must name. */
      opened(
        draft: CanvasNodes | null,
        versions: readonly ForkVersionSummary[] | undefined,
        draftOfVersion?: number,
      ): number {
        heldRef.current = new Set();
        restoredRef.current = new Set();
        hold(deviceIdsIn(draft ?? []));
        savedRef.current = draft ? versionOf(draftOfVersion, versions) : null;
        return savedRef.current?.version_number ?? 0;
      },
      /** A version with these nodes was restored onto the draft. It replaces the one
       * restored before it, whose devices nobody took off. */
      restored(nodes: CanvasNodes) {
        restoredRef.current = new Set(deviceIdsIn(nodes).map(same));
      },
      /** A Commit added these to the reservation, or may have; its save comes after. */
      added: hold,
      /** A Commit's canvas was saved. `owed` are the devices it took off that are still
       * booked: they stay taken off until the reservation has let them go. */
      committed(drawn: readonly string[], owed: readonly string[]) {
        heldRef.current = new Set();
        restoredRef.current = new Set();
        hold(drawn);
        hold(owed);
        savedRef.current = null;
      },
      /** The booked devices the person took off the canvas that now draws `drawn`. Reads
       * the version only for a device it could decide, then the reservation again with
       * `readAgain`, since one may have left and joined again since the page read it.
       * Rejects when either cannot be read. */
      async takenOff(
        reservation: Booked,
        drawn: readonly string[],
        readAgain: () => Promise<Booked>,
      ): Promise<string[]> {
        const onCanvas = new Set(drawn.map(same));
        const undrawn = reservation.device_ids.filter((id) => !onCanvas.has(same(id)));
        const saved = savedRef.current;
        const undecided = undrawn.filter(
          (id) =>
            saved && !isHeld(id) && joinedBefore(reservation.device_added_at?.[id], saved),
        );
        let takenOffBefore: string[] = [];
        if (reservationId && saved && undecided.length > 0) {
          const version =
            queryClient.getQueryData<ForkVersionDetail>(forkVersionKey(reservationId, saved.id)) ??
            (await fetchForkVersion(reservationId, saved.id));
          const drawnBefore = new Set(deviceIdsIn(version.canvas_data?.nodes ?? []).map(same));
          takenOffBefore = undecided.filter((id) => drawnBefore.has(same(id)));
          if (takenOffBefore.length > 0) {
            const now = await readAgain();
            takenOffBefore = takenOffBefore.filter((id) =>
              joinedBefore(now.device_added_at?.[id], saved),
            );
          }
        }
        return undrawn.filter((id) => isHeld(id) || takenOffBefore.includes(id));
      },
    };
  }, [queryClient, reservationId]);
}
