import { useQueryClient } from "@tanstack/react-query";
import toast from "react-hot-toast";
import { fetchTopology, isTopologyAnswer } from "@/api/topologies";
import { bookingDiffers } from "@/lib/bookedCanvas";
import { SAVED_TOPOLOGY_UNREAD_TEXT } from "@/lib/reserveQuestion";
import { forTheAccountSignedIn } from "@/lib/signedInAccount";
import type { CanvasData, TopologyDetail } from "@/types/topology.types";

/**
 * Asked by the reservation form right before it books (TOPO-UI-9): the topology may have
 * been saved elsewhere since the page read it, so it is read again, past the cache and any
 * read already out. The answer is the revision read, for the booking to name, so a save
 * that lands after this read refuses it (RES-TOPO-7). One that differs from `canvas` goes to
 * the cache and to `onDiffers`, and an unread one is said; both answer null, and nothing is
 * booked. The answer for a form closed meanwhile (`isAwaited`) says and changes nothing: the
 * topology may have been saved from here since, and an older read must not replace that one
 * in the cache.
 */
export function useSavedTopologyCheck(
  id: string,
  canvas: CanvasData,
  onDiffers: () => void,
): (isAwaited: () => boolean) => Promise<number | null> {
  const queryClient = useQueryClient();
  return async (isAwaited) => {
    let saved: TopologyDetail;
    try {
      saved = await forTheAccountSignedIn(() => fetchTopology(id));
      if (!isTopologyAnswer(saved)) throw new TypeError("the answer is no topology");
    } catch {
      if (isAwaited()) toast.error(SAVED_TOPOLOGY_UNREAD_TEXT);
      return null;
    }
    if (!isAwaited()) return null;
    if (!bookingDiffers(saved.canvas_data, canvas)) return saved.revision;
    queryClient.setQueryData(["topologies", id], saved);
    onDiffers();
    return null;
  };
}
