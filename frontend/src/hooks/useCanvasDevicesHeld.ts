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

/** Whether the device was on the reservation when the version was saved. Not when either
 * time is unknown. */
function joinedBefore(addedAt: string | undefined, version: ForkVersionSummary): boolean {
  return addedAt !== undefined && Date.parse(addedAt) <= Date.parse(version.created_at);
}

/**
 * Which booked devices a live-edit Commit takes off the reservation (TOPO-UIFORK-17,
 * issue #2320): only those the person took off the canvas. A booked device the canvas
 * never held (a dynamic instance, one added with Edit Resources) is not one of them, and
 * neither is one of which that cannot be told.
 *
 * `held` is every device the fork's canvas held when this page opened it, restored a
 * version onto it, or last committed it. One of those that is booked and no longer drawn
 * was taken off here. `saved` is the last saved version as the page opened the fork: a
 * device it draws and the opened draft did not was taken off in an earlier visit, unless
 * it joined the reservation after that version (removed and added again with Edit
 * Resources, which takes it off the draft and not off the version).
 */
export function useCanvasDevicesHeld(reservationId: string | null) {
  const queryClient = useQueryClient();
  const heldRef = useRef(new Set<string>());
  const savedRef = useRef<ForkVersionSummary | null>(null);

  return useMemo(() => {
    const hold = (ids: readonly string[]) => ids.forEach((id) => heldRef.current.add(same(id)));
    return {
      /** The fork's draft is on screen, with these nodes; null when none was stored. Nobody
       * took a device off that one, so the last version says nothing. */
      opened(draft: CanvasNodes | null, versions: readonly ForkVersionSummary[] | undefined) {
        heldRef.current = new Set();
        hold(deviceIdsIn(draft ?? []));
        savedRef.current = draft ? (versions?.[0] ?? null) : null;
      },
      /** A version with these nodes was restored onto the draft. */
      restored(nodes: CanvasNodes) {
        hold(deviceIdsIn(nodes));
      },
      /** A Commit added these to the reservation, or may have; its save comes after. */
      added: hold,
      /** A Commit's canvas was saved. `owed` are the devices it took off that are still
       * booked: they stay taken off until the reservation has let them go. */
      committed(drawn: readonly string[], owed: readonly string[]) {
        heldRef.current = new Set();
        hold(drawn);
        hold(owed);
        savedRef.current = null;
      },
      /** The booked devices the person took off the canvas that now draws `drawn`. Reads
       * the last version only for a device it could decide, and rejects when it cannot. */
      async takenOff(
        reservation: Pick<Reservation, "device_ids" | "device_added_at">,
        drawn: readonly string[],
      ): Promise<string[]> {
        const onCanvas = new Set(drawn.map(same));
        const undrawn = reservation.device_ids.filter((id) => !onCanvas.has(same(id)));
        const saved = savedRef.current;
        const undecided = undrawn.filter(
          (id) =>
            saved && !heldRef.current.has(same(id)) && joinedBefore(reservation.device_added_at?.[id], saved),
        );
        let drawnBefore = new Set<string>();
        if (reservationId && saved && undecided.length > 0) {
          const version =
            queryClient.getQueryData<ForkVersionDetail>(forkVersionKey(reservationId, saved.id)) ??
            (await fetchForkVersion(reservationId, saved.id));
          drawnBefore = new Set(deviceIdsIn(version.canvas_data?.nodes ?? []).map(same));
        }
        return undrawn.filter(
          (id) => heldRef.current.has(same(id)) || (undecided.includes(id) && drawnBefore.has(same(id))),
        );
      },
    };
  }, [queryClient, reservationId]);
}
