import { useMemo, useState } from "react";
import { useUpdateReservation } from "@/api/reservations";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import { useAuthStore } from "@/stores/authStore";
import toast from "react-hot-toast";
import { toastReservationChangeFailure } from "@/lib/windowConflictToast";
import { extensionAvailabilityRequest } from "@/lib/availability";
import { canEditAs } from "@/lib/reservationStatus";
import type { Reservation } from "@/types/reservation.types";
import { WindowAvailability } from "./WindowAvailability";

interface Props {
  reservation: Reservation;
  onUpdated: () => void;
}

function toLocalInput(iso: string): string {
  const d = new Date(iso);
  const offset = d.getTimezoneOffset();
  const local = new Date(d.getTime() - offset * 60000);
  return local.toISOString().slice(0, 16);
}

export function ReservationStatusTab({ reservation, onUpdated }: Props) {
  const user = useAuthStore((s) => s.user);
  const update = useUpdateReservation();
  const [editing, setEditing] = useState(false);
  const [endTime, setEndTime] = useState(() => toLocalInput(reservation.end_time));
  const [purpose, setPurpose] = useState(reservation.purpose ?? "");

  // Issue #1939: while a later end is typed, say which devices another booking
  // holds in the added span and when each is free again. Advice only: Save
  // stays enabled, the server judges the extension.
  // The reservation's devices are named through the shared name source (issue
  // #2141), so one outside the DUT listing is named too; where no name can be
  // had, words, never its id, in the busy list (`names.text`) and in the
  // refusal toast (`windowConflictLines`, issue #2140).
  const names = useDeviceNames(reservation.device_ids, { enabled: editing });
  const extensionRequest = useMemo(
    () => (editing ? extensionAvailabilityRequest(reservation, endTime) : null),
    [editing, reservation, endTime],
  );

  // The owner or an admin, while PENDING or ACTIVE (issue #2164, RES-PATCH-2).
  const canEdit = canEditAs(reservation, user);

  const handleSave = async () => {
    const data: Record<string, string> = {};
    const newEnd = new Date(endTime).toISOString();
    if (newEnd !== reservation.end_time) {
      data.end_time = newEnd;
    }
    if (purpose !== (reservation.purpose ?? "")) {
      data.purpose = purpose;
    }
    if (Object.keys(data).length === 0) {
      setEditing(false);
      return;
    }
    try {
      await update.mutateAsync({ id: reservation.id, data });
      toast.success("Reservation updated");
      setEditing(false);
      onUpdated();
    } catch (err: unknown) {
      // The server's own refusal text, e.g. the duration cap (issue #995); a
      // window conflict also names each refused device and when it is free
      // again (issue #1939).
      toastReservationChangeFailure(err, "Update failed", names.nameOf);
    }
  };

  return (
    <div className="space-y-4 text-sm">
      <div className="grid grid-cols-2 gap-3">
        <div>
          <span className="text-gray-500 text-xs uppercase">Status</span>
          <p className="font-medium">{reservation.status}</p>
        </div>
        <div>
          <span className="text-gray-500 text-xs uppercase">Created</span>
          <p>{new Date(reservation.created_at).toLocaleString()}</p>
        </div>
      </div>

      <div className="border-t border-gray-200 pt-3">
        <div className="grid grid-cols-2 gap-3">
          <div>
            <span className="text-gray-500 text-xs uppercase">Start Time</span>
            <p>{new Date(reservation.start_time).toLocaleString()}</p>
          </div>
          <div>
            <span className="text-gray-500 text-xs uppercase">End Time</span>
            {editing ? (
              <input
                type="datetime-local"
                aria-label="End time"
                value={endTime}
                onChange={(e) => setEndTime(e.target.value)}
                className="mt-0.5 w-full border border-gray-300 rounded px-2 py-1 text-sm"
              />
            ) : (
              <p>{new Date(reservation.end_time).toLocaleString()}</p>
            )}
          </div>
        </div>
        <WindowAvailability request={extensionRequest} nameOf={names.text} className="mt-2" />
      </div>

      <div className="border-t border-gray-200 pt-3">
        <span className="text-gray-500 text-xs uppercase">Purpose</span>
        {editing ? (
          <input
            type="text"
            value={purpose}
            onChange={(e) => setPurpose(e.target.value)}
            placeholder="Purpose"
            aria-label="Purpose"
            className="mt-0.5 w-full border border-gray-300 rounded px-2 py-1 text-sm"
          />
        ) : (
          <p>{reservation.purpose || "-"}</p>
        )}
      </div>

      {canEdit && (
        <div className="border-t border-gray-200 pt-3 flex gap-2">
          {editing ? (
            <>
              <button
                onClick={handleSave}
                disabled={update.isPending}
                className="text-sm px-3 py-1.5 rounded bg-gray-900 text-white hover:bg-gray-800 disabled:opacity-50"
              >
                {update.isPending ? "Saving..." : "Save"}
              </button>
              <button
                onClick={() => {
                  setEditing(false);
                  setEndTime(toLocalInput(reservation.end_time));
                  setPurpose(reservation.purpose ?? "");
                }}
                className="text-sm px-3 py-1.5 rounded border border-gray-300 text-gray-600 hover:bg-gray-50"
              >
                Cancel
              </button>
            </>
          ) : (
            <button
              onClick={() => setEditing(true)}
              className="text-sm px-3 py-1.5 rounded border border-gray-300 text-gray-600 hover:bg-gray-50"
            >
              Edit Schedule
            </button>
          )}
        </div>
      )}
    </div>
  );
}
