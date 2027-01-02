import { useId, useMemo } from "react";
import { Modal } from "@/components/ui/Modal";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import type { ForkVersionConflict } from "@/hooks/useLiveEditCommit";
import {
  ALREADY_ADDED_LABEL,
  NEWER_VERSION_TITLE,
  OVERWRITE_RELEASES_LABEL,
  OVERWRITE_RELEASES_NOTHING_TEXT,
  newerVersionText,
} from "@/lib/forkVersionConflict";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { KEEP_EDITING_LABEL, OVERWRITE_LABEL, RELOAD_LABEL } from "@/lib/topologySaveConflict";

interface ForkVersionChangedDialogProps {
  /** The refused Commit; null while there is none, and the dialog is closed. */
  conflict: ForkVersionConflict | null;
  /** Reload or Overwrite is under way: every button is disabled and Escape does nothing. */
  busy: boolean;
  onReload: () => void;
  onOverwrite: () => void;
  onKeepEditing: () => void;
}

/** A name somebody typed, which cannot change the text around it. */
function Name({ children }: { children: string }) {
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(children)}</bdi>;
}

/**
 * Shown when a live-edit Commit is refused because a newer version was committed since its
 * canvas was made (TOPO-UIFORK-20). It lists by name everything Overwrite would release,
 * before Overwrite can be chosen. Keep editing (or Escape, or the cross) sends nothing.
 */
export function ForkVersionChangedDialog({
  conflict,
  busy,
  onReload,
  onOverwrite,
  onKeepEditing,
}: ForkVersionChangedDialogProps) {
  const releasesId = useId();
  const { lines, routes, devices, added, ids } = useMemo(() => {
    const lines = conflict?.detail.released_lines ?? [];
    const routes = conflict?.detail.released_routes ?? [];
    const devices = conflict?.takenOff ?? [];
    const added = conflict?.added ?? [];
    return {
      lines,
      routes,
      devices,
      added,
      ids: [
        ...lines.flatMap((line) => [line.device_a_id, line.device_b_id]),
        ...routes.map((route) => route.device_id),
        ...devices,
        ...added,
      ],
    };
  }, [conflict]);
  const names = useDeviceNames(ids, { names: conflict?.drawnNames });
  const keepEditing = () => {
    if (!busy) onKeepEditing();
  };
  const end = (deviceId: string, port: string | null) => (
    <>
      <Name>{names.text(deviceId)}</Name> {port ? <Name>{port}</Name> : "any port"}
    </>
  );
  const releasesNothing = lines.length + routes.length + devices.length === 0;

  return (
    <Modal open={conflict !== null} onClose={keepEditing} title={NEWER_VERSION_TITLE}>
      <p className="text-sm text-gray-700">
        {conflict && newerVersionText(conflict.detail.current_version)}
      </p>
      {releasesNothing ? (
        <p className="mt-4 text-sm text-gray-700">{OVERWRITE_RELEASES_NOTHING_TEXT}</p>
      ) : (
        <>
          <p id={releasesId} className="mt-4 text-sm font-medium text-gray-900">
            {OVERWRITE_RELEASES_LABEL}
          </p>
          {/* A list longer than the dialog scrolls in place, so the buttons stay in view; it
              takes the focus so that the arrow keys can scroll it. */}
          <ul
            tabIndex={0}
            aria-labelledby={releasesId}
            className="mt-2 max-h-60 overflow-y-auto divide-y divide-gray-100 border border-gray-200 rounded text-sm text-gray-700"
          >
            {lines.map((line, i) => (
              <li key={`line-${i}`} className="px-3 py-2">
                Line {end(line.device_a_id, line.port_a)} to {end(line.device_b_id, line.port_b)}
              </li>
            ))}
            {routes.map((route, i) => (
              <li key={`route-${i}`} className="px-3 py-2">
                Route to <Name>{route.destination}</Name> on <Name>{names.text(route.device_id)}</Name>
              </li>
            ))}
            {devices.map((deviceId) => (
              <li key={deviceId} className="px-3 py-2">
                Device <Name>{names.text(deviceId)}</Name>, from the reservation
              </li>
            ))}
          </ul>
        </>
      )}
      {added.length > 0 && (
        <p className="mt-4 text-sm text-gray-700">
          {ALREADY_ADDED_LABEL}{" "}
          {added.map((deviceId, i) => (
            <span key={deviceId}>
              {i > 0 && ", "}
              <Name>{names.text(deviceId)}</Name>
            </span>
          ))}
        </p>
      )}
      <div className="mt-6 flex justify-end gap-3">
        <button
          onClick={keepEditing}
          disabled={busy}
          className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 disabled:opacity-50 transition-colors"
        >
          {KEEP_EDITING_LABEL}
        </button>
        <button
          onClick={onReload}
          disabled={busy}
          aria-busy={busy || undefined}
          className="px-4 py-2 text-sm font-medium text-gray-700 bg-white border border-gray-300 rounded-lg hover:bg-gray-50 disabled:opacity-50 transition-colors"
        >
          {RELOAD_LABEL}
        </button>
        <button
          onClick={onOverwrite}
          disabled={busy}
          aria-busy={busy || undefined}
          className="px-4 py-2 text-sm font-medium text-white bg-red-600 rounded-lg hover:bg-red-700 disabled:opacity-50 transition-colors"
        >
          {OVERWRITE_LABEL}
        </button>
      </div>
    </Modal>
  );
}
