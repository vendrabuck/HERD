import { useMemo } from "react";
import { Modal } from "@/components/ui/Modal";
import { useDevicesByIds } from "@/api/inventory";
import { detailText } from "@/lib/errors";
import { reservationDeviceLabel } from "@/lib/deviceLabels";
import { isAdminRole } from "@/lib/roles";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { useAuthStore } from "@/stores/authStore";
import type { ForkConflictDetail, ForkPortConflict } from "@/types/reservation.types";

// Shown when the server sends no message, or a blank one.
const FORK_CONFLICT_FALLBACK_MESSAGE =
  "One or more ports are already claimed by another active reservation.";

/**
 * What a conflict row says of a holder the server did not name to a non-admin
 * (issue #2068): a booking the viewer may not see, under the calendar's rule
 * (RES-FORK-24).
 */
export const HIDDEN_HOLDER_TEXT = "held by a reservation you cannot see";

interface ForkConflictDialogProps {
  open: boolean;
  detail: ForkConflictDetail | null;
  onClose: () => void;
}

function shortId(id: string): string {
  return id.length > 8 ? id.slice(0, 8) : id;
}

/**
 * The holder half of a conflict row (issue #2068): the owner's name and the
 * booked window when the server named them, with the reservation's short id
 * for an admin, who can find it in All reservations; otherwise (an owner name
 * that is empty or only blank counts as not named) the short id for an admin
 * and `HIDDEN_HOLDER_TEXT` for anyone else.
 */
function HolderText({ conflict, isAdmin }: { conflict: ForkPortConflict; isAdmin: boolean }) {
  const id = isAdmin ? (
    <>
      {" "}
      <span className="font-mono">{shortId(conflict.reservation_id)}</span>
    </>
  ) : null;
  if (conflict.owner_name?.trim() && conflict.start_time && conflict.end_time) {
    const start = new Date(conflict.start_time).toLocaleString();
    const end = new Date(conflict.end_time).toLocaleString();
    return (
      <>
        held by <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(conflict.owner_name)}</bdi>
        &apos;s reservation{id} ({start} to {end})
      </>
    );
  }
  if (isAdmin) return <>held by reservation{id}</>;
  return <>{HIDDEN_HOLDER_TEXT}</>;
}

// Shown when a fork save is refused with a cross-reservation port-claim 409
// (ADR 0006 Decision 4). Lists every refused port with its device and holder
// from the structured detail. The editor keeps the user's drawing so they can
// rework the wiring and save again. `detail` comes only from
// `forkConflictDetail`, which has checked every field rendered here (issue
// #1406); the message still goes through `detailText` so a blank one falls
// back and a long one is cut. Issue #2068: each device is named through the
// batch read, which applies the viewer's visibility (`reservationDeviceLabel`),
// and each holder by owner and window where the server named them.
export function ForkConflictDialog({ open, detail, onClose }: ForkConflictDialogProps) {
  const conflicts = useMemo(() => detail?.conflicts ?? [], [detail]);
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  const deviceIds = useMemo(
    () => (open ? Array.from(new Set(conflicts.map((c) => c.device_id))) : []),
    [open, conflicts],
  );
  const devicesQuery = useDevicesByIds(deviceIds);
  const answered = devicesQuery.isSuccess ? devicesQuery.data : undefined;
  const names = useMemo(
    () => new Map((answered ?? []).map((d) => [d.id, d.name])),
    [answered],
  );
  const answeredWithout = useMemo(
    () => new Set(answered ? deviceIds.filter((id) => !names.has(id)) : []),
    [answered, deviceIds, names],
  );
  return (
    <Modal open={open} onClose={onClose} title="Ports already claimed" className="max-w-lg">
      <p className="text-sm text-gray-700">
        {detailText(detail?.message, FORK_CONFLICT_FALLBACK_MESSAGE)}
      </p>
      <p className="text-xs text-gray-500 mt-1">
        Your drawing is kept on the canvas. Re-wire the conflicting ports and save again.
      </p>
      <ul className="mt-3 divide-y divide-gray-100 border border-gray-200 rounded">
        {conflicts.map((c, i) => (
          <li
            key={`${c.reservation_id}-${c.device_id}-${c.port}-${i}`}
            className="px-3 py-2 text-sm"
          >
            <div className="flex items-center gap-2 flex-wrap">
              <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-red-100 text-red-700">
                port <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(c.port)}</bdi>
              </span>
              <span className="text-gray-700">
                on{" "}
                <bdi className={`font-mono text-xs ${BREAK_ANYWHERE_CLASS}`}>
                  {containedText(reservationDeviceLabel(c.device_id, names, answeredWithout, isAdmin))}
                </bdi>
              </span>
            </div>
            <p className="text-gray-500 text-xs mt-0.5" data-testid="conflict-holder">
              <HolderText conflict={c} isAdmin={isAdmin} />
            </p>
          </li>
        ))}
      </ul>
      <div className="flex justify-end mt-4">
        <button
          onClick={onClose}
          className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700"
        >
          Back to editing
        </button>
      </div>
    </Modal>
  );
}
