import { useMemo, useRef } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { Node } from "@xyflow/react";
import { fetchForkVersion, forkVersionKey } from "@/api/reservations";
import { isDeviceShapedNode, isInstanceDevice, isInstanceNode } from "@/lib/canvasNodes";
import type { Device } from "@/types/device.types";
import type {
  ForkVersionDetail,
  ForkVersionSummary,
  Reservation,
  ReservationFork,
} from "@/types/reservation.types";
import type { CanvasNodeData, DeviceNodeData } from "@/types/topology.types";

type CanvasNodes = Node<CanvasNodeData>[];

// A canvas stored through the API may spell a device id in capitals.
const same = (deviceId: string) => deviceId.toLowerCase();

const deviceIdsOf = (nodes: CanvasNodes): string[] =>
  nodes
    .filter(isDeviceShapedNode)
    .map((n) => (n.data as DeviceNodeData).device.id as unknown)
    .filter((id): id is string => typeof id === "string");

type Booked = Pick<Reservation, "device_ids" | "device_added_at" | "dynamic_requests">;

/** Whether the device was on the reservation when the version was saved. Not when either
 * time is unknown. */
function joinedBefore(addedAt: string | undefined, version: ForkVersionSummary): boolean {
  return addedAt !== undefined && Date.parse(addedAt) <= Date.parse(version.created_at);
}

type OpenedFork = Pick<ReservationFork, "canvas_data" | "versions" | "draft_restored_from_id">;

/**
 * Which booked devices a live-edit Commit takes off the reservation (TOPO-UIFORK-17,
 * issue #2320): only those the person took off the canvas. A booked device the canvas
 * never held (one added with Edit Resources) is not one of them, and neither is one of
 * which that cannot be told. Never a dynamic instance, whatever became of its node: to take
 * one off destroys it, which only Edit Resources does (TOPO-INST-4, issue #2652).
 *
 * `held` is every device the fork's canvas held when this page opened it or last
 * committed it, and `restored` every device of the version last restored onto it. One of
 * those that is booked and no longer drawn was taken off here. `saved` is the version the
 * opened draft was edited from: a device it draws and that draft did not was taken off in
 * an earlier visit, unless it joined the reservation after that version (removed and added
 * again with Edit Resources, which takes it off the draft and not off the version). Never
 * another version, and none for a draft that names none: a draft stored by an editor opened
 * before a Commit made elsewhere lacks what that one added, and nobody took that off.
 */
export function useCanvasDevicesHeld(reservationId: string | null) {
  const queryClient = useQueryClient();
  const heldRef = useRef(new Set<string>());
  const restoredRef = useRef(new Set<string>());
  const savedRef = useRef<ForkVersionSummary | null>(null);
  // The ones a Commit of this page put on the reservation or still owes it, whatever canvas
  // is on screen: added with no save after it, or taken off and still booked.
  const unsettledRef = useRef(new Set<string>());
  // Every dynamic instance a canvas of this page drew, known whatever inventory answers.
  const instancesRef = useRef(new Set<string>());

  return useMemo(() => {
    const deviceIdsIn = (nodes: CanvasNodes): string[] => {
      deviceIdsOf(nodes.filter(isInstanceNode)).forEach((id) => instancesRef.current.add(same(id)));
      return deviceIdsOf(nodes);
    };
    const readVersion = async (of: string, versionId: string) =>
      queryClient.getQueryData<ForkVersionDetail>(forkVersionKey(of, versionId)) ??
      (await fetchForkVersion(of, versionId));
    const hold = (ids: readonly string[]) => ids.forEach((id) => heldRef.current.add(same(id)));
    const isHeld = (id: string) => heldRef.current.has(same(id)) || restoredRef.current.has(same(id));
    return {
      /** The fork's draft is on screen, with these nodes; null when none was stored. */
      opened(draft: CanvasNodes | null, fork: OpenedFork) {
        heldRef.current = new Set();
        restoredRef.current = new Set();
        unsettledRef.current = new Set();
        hold(deviceIdsIn(draft ?? []));
        const named = fork.canvas_data?.draftOfVersion;
        savedRef.current = fork.versions?.find((v) => v.version_number === named) ?? null;
      },
      /** The version the drafts this page stores must name, 0 for none: the one the opened
       * draft names, or, when it names none, the one it is a copy of, stored by a restore
       * or a Commit. It is a copy only when it has every device that version draws, which
       * is read here: a page of an older release names no version, and its draft may lack
       * what a later Commit added. Never rejects. */
      async versionToName({ canvas_data, versions, draft_restored_from_id }: OpenedFork): Promise<number> {
        if (!canvas_data?.nodes) return 0;
        if (canvas_data.draftOfVersion !== undefined) return savedRef.current?.version_number ?? 0;
        const stored = versions?.find((v) => v.id === draft_restored_from_id) ?? versions?.[0];
        if (!stored || !reservationId) return 0;
        try {
          const version = await readVersion(reservationId, stored.id);
          const inDraft = new Set(deviceIdsIn(canvas_data.nodes).map(same));
          const isCopy = deviceIdsIn(version.canvas_data?.nodes ?? []).every((id) => inDraft.has(same(id)));
          return isCopy ? stored.version_number : 0;
        } catch {
          return 0;
        }
      },
      /** A version with these nodes was restored onto the draft. It replaces the one
       * restored before it, whose devices nobody took off. */
      restored(nodes: CanvasNodes) {
        restoredRef.current = new Set(deviceIdsIn(nodes).map(same));
      },
      /** The version just restored was taken in place of the person's own canvas, because
       * somebody committed it meanwhile (TOPO-UIFORK-20). What their canvas held and this
       * one does not draw was taken off by nobody here. */
      reloaded() {
        heldRef.current = new Set([...restoredRef.current, ...unsettledRef.current]);
        restoredRef.current = new Set();
        savedRef.current = null;
      },
      /** These joined the reservation before a Commit's save, or may have; `own` are the ones
       * the Commit itself added, and not somebody else meanwhile. */
      added(ids: readonly string[], own: readonly string[]) {
        hold(ids);
        own.forEach((id) => unsettledRef.current.add(same(id)));
      },
      /** A Commit's canvas was saved. `owed` are the devices it took off that are still
       * booked: they stay taken off until the reservation has let them go. */
      committed(drawn: readonly string[], owed: readonly string[]) {
        heldRef.current = new Set();
        restoredRef.current = new Set();
        hold(drawn);
        hold(owed);
        unsettledRef.current = new Set(owed.map(same));
        savedRef.current = null;
      },
      /** The booked devices the person took off the canvas that now draws `drawn`. Reads
       * the version only for a device it could decide, then the reservation again with
       * `readAgain`, since one may have left and joined again since the page read it; and
       * what it found in inventory, with `readDevices`, when the reservation booked dynamic
       * instances. Rejects when any of them cannot be read. */
      async takenOff(
        reservation: Booked,
        drawn: readonly string[],
        readAgain: () => Promise<Booked>,
        readDevices: (ids: string[]) => Promise<Device[]>,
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
          const version = await readVersion(reservationId, saved.id);
          const drawnBefore = new Set(deviceIdsIn(version.canvas_data?.nodes ?? []).map(same));
          takenOffBefore = undecided.filter((id) => drawnBefore.has(same(id)));
          if (takenOffBefore.length > 0) {
            const now = await readAgain();
            takenOffBefore = takenOffBefore.filter((id) =>
              joinedBefore(now.device_added_at?.[id], saved),
            );
          }
        }
        const leaving = undrawn.filter((id) => isHeld(id) || takenOffBefore.includes(id));
        if (leaving.length === 0 || !reservation.dynamic_requests?.length) return leaving;
        // One that inventory leaves out may be an instance: it does not answer an account for
        // those while it cannot ask who holds them. So only one it names as another kind goes.
        const read = new Map((await readDevices(leaving)).map((d) => [same(d.id), d]));
        return leaving.filter((id) => {
          const device = read.get(same(id));
          return device && !isInstanceDevice(device) && !instancesRef.current.has(same(id));
        });
      },
    };
  }, [queryClient, reservationId]);
}
