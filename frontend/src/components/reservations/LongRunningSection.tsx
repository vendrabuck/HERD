import { useState } from "react";
import { useClearLongRunning, useDeclareLongRunning } from "@/api/reservations";
import { LONG_RUNNING_NOTE_MAX_LENGTH, longRunningDeclaredText } from "@/lib/longRunning";
import type { Reservation } from "@/types/reservation.types";

interface Props {
  reservation: Reservation;
  /** The caller owns the reservation and it is PENDING or ACTIVE (`canDeclareLongRunningAs`). */
  canEdit: boolean;
}

/**
 * The reservation's long-running test declaration on the detail modal's Details
 * tab (issue #1943, RES-LONGRUN-7). Anyone who can open the reservation sees a
 * declared one: the state line and the holder's note, rendered as text. The
 * holder of a PENDING or ACTIVE reservation also gets the note field (at most
 * 200 characters) with Save, which declares or replaces the note, and Clear
 * while it is declared. Both buttons are disabled while either request is out.
 */
export function LongRunningSection({ reservation, canEdit }: Props) {
  const declaredAt = reservation.long_running_declared_at ?? null;
  const storedNote = reservation.long_running_note ?? null;
  // The field starts from the stored note and starts over whenever the stored
  // note or the reservation changes (a save, a clear, another reservation).
  const source = JSON.stringify([reservation.id, declaredAt, storedNote]);
  const [draft, setDraft] = useState({ source, value: storedNote ?? "" });
  if (draft.source !== source) setDraft({ source, value: storedNote ?? "" });
  const declare = useDeclareLongRunning();
  const clear = useClearLongRunning();
  const busy = declare.isPending || clear.isPending;

  if (!declaredAt && !canEdit) return null;

  return (
    <div
      role="group"
      aria-label="Long-running test"
      className="space-y-2 pt-2 border-t border-gray-200"
    >
      <div className="flex justify-between items-center gap-2">
        <span className="text-gray-500">Long-running test</span>
        {declaredAt ? (
          <span className="text-xs px-1.5 py-0.5 rounded border border-gray-300 text-gray-700 font-medium">
            {longRunningDeclaredText(declaredAt)}
          </span>
        ) : (
          <span className="text-gray-400">Not declared</span>
        )}
      </div>
      {declaredAt && storedNote && (
        <p className="text-gray-700 whitespace-pre-wrap [overflow-wrap:anywhere]">{storedNote}</p>
      )}
      {canEdit && (
        <div className="space-y-1">
          <label className="block text-xs text-gray-500" htmlFor={`long-running-note-${reservation.id}`}>
            Note (optional, up to {LONG_RUNNING_NOTE_MAX_LENGTH} characters)
          </label>
          <div className="flex items-center gap-2">
            <input
              id={`long-running-note-${reservation.id}`}
              type="text"
              value={draft.value}
              maxLength={LONG_RUNNING_NOTE_MAX_LENGTH}
              onChange={(e) => setDraft({ source, value: e.target.value })}
              className="flex-1 min-w-0 border border-gray-300 rounded-md px-2 py-1 text-xs focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <button
              type="button"
              aria-label="Save long-running test"
              disabled={busy}
              onClick={() =>
                declare.mutate({ id: reservation.id, note: draft.value === "" ? null : draft.value })
              }
              className="text-xs px-2.5 py-1 rounded bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50"
            >
              Save
            </button>
            {declaredAt && (
              <button
                type="button"
                aria-label="Clear long-running test"
                disabled={busy}
                onClick={() => clear.mutate(reservation.id)}
                className="text-xs px-2.5 py-1 rounded border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50"
              >
                Clear
              </button>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
