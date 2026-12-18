import { useReservationActivity } from "@/api/reservations";
import {
  CANCELLED_HELD_TEXT,
  RESERVED_HOURS_SENTENCE,
  activitySentence,
  measuredSinceText,
} from "@/lib/activity";
import type { Reservation } from "@/types/reservation.types";

interface Props {
  reservation: Reservation;
  /** The caller owns the reservation or is an admin: the only callers the route answers. */
  canView: boolean;
  /** The name the dialog shows for a device id (`reservationDeviceLabel`, issue #2075). */
  deviceLabel: (id: string) => string;
}

/**
 * Reserved against active device-hours on the detail modal's Details tab
 * (issue #1946, RES-ACTIVITY-12): the figure as a sentence, the holder's
 * long-running test declaration directly beside it, since when it counts and
 * what HERD cannot see, a cancelled reservation's measured hours labelled
 * (CANCELLED_HELD_TEXT), and the per-device table from GET /reservations/{id}/activity. Shown
 * to the holder and admins only; nothing is asked for anyone else.
 */
export function ActivitySection({ reservation, canView, deviceLabel }: Props) {
  const { data, isLoading, isError } = useReservationActivity(canView ? reservation.id : null);
  if (!canView) return null;
  // An answer for another reservation (the modal switched) is never shown.
  const activity = data && data.reservation_id === reservation.id ? data : null;
  // The declaration as the modal's reservation holds it, which a save or a clear
  // updates at once (RES-LONGRUN-7), rather than as the activity answer last read it.
  const declared = reservation.long_running_declared_at ?? null;
  const note = reservation.long_running_note ?? null;

  return (
    <div
      role="group"
      aria-label="Activity through HERD"
      className="space-y-2 pt-2 border-t border-gray-200"
    >
      <div className="flex justify-between items-start gap-2">
        <span className="text-gray-500">Activity</span>
        {activity ? (
          <span className="text-right tabular-nums">
            {activity.measured
              ? activitySentence(activity.active_device_hours, activity.reserved_device_hours)
              : "Not measured"}
          </span>
        ) : isError ? (
          <span className="text-gray-400">Activity could not be loaded</span>
        ) : isLoading ? (
          <span className="text-gray-400">Loading...</span>
        ) : null}
      </div>
      {activity && declared && (
        <div className="flex justify-end items-center gap-2 flex-wrap">
          <span className="text-xs px-1.5 py-0.5 rounded border border-gray-300 text-gray-700 font-medium">
            Long-running test declared
          </span>
          {note && (
            <span className="text-xs text-gray-700 whitespace-pre-wrap [overflow-wrap:anywhere]">
              {note}
            </span>
          )}
        </div>
      )}
      {activity && (
        <p className="text-xs text-gray-500">{measuredSinceText(activity.since)}</p>
      )}
      {activity && activity.measured && (
        <p className="text-xs text-gray-500">{RESERVED_HOURS_SENTENCE}</p>
      )}
      {activity && activity.measured && reservation.status === "CANCELLED" && (
        <p className="text-xs text-gray-500">{CANCELLED_HELD_TEXT}</p>
      )}
      {activity && activity.measured && activity.devices.length > 0 && (
        <table className="w-full text-xs text-left">
          <thead className="bg-gray-50 text-gray-500 uppercase">
            <tr>
              <th scope="col" className="px-2 py-1.5">Device</th>
              <th scope="col" className="px-2 py-1.5 text-right">Active h</th>
              <th scope="col" className="px-2 py-1.5 text-right">Reserved h</th>
              <th scope="col" className="px-2 py-1.5 text-right">Last activity</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {activity.devices.map((d) => (
              <tr key={d.device_id}>
                <td className="px-2 py-1.5 font-mono text-gray-700">
                  {deviceLabel(d.device_id)}
                </td>
                <td className="px-2 py-1.5 text-right tabular-nums">{d.active_hours}</td>
                <td className="px-2 py-1.5 text-right tabular-nums">{d.reserved_hours}</td>
                <td className="px-2 py-1.5 text-right tabular-nums text-gray-500">
                  {d.last_activity_at ? new Date(d.last_activity_at).toLocaleString() : "-"}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
