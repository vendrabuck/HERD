import { useId, useRef } from "react";
import { useModalDialog } from "@/hooks/useModalDialog";
import {
  KEEP_EDITING_LABEL,
  OVERWRITE_LABEL,
  RELOAD_LABEL,
  TOPOLOGY_CHANGED_TEXT,
  TOPOLOGY_CHANGED_TITLE,
} from "@/lib/topologySaveConflict";

interface TopologyChangedDialogProps {
  open: boolean;
  /** Reload or Overwrite is under way: every button is disabled and Escape does nothing. */
  busy: boolean;
  onReload: () => void;
  onOverwrite: () => void;
  onKeepEditing: () => void;
}

/**
 * Shown when a plain Save is refused with cabling's 409 `topology_changed`
 * (TOPO-UI-37, issue #1813): the topology was written after the canvas on screen
 * was read. Reload drops the screen's changes for the stored canvas; Overwrite
 * saves the screen's canvas over the stored one; Keep editing (or Escape) closes
 * the dialog with nothing sent. The look is ConfirmDialog's, with a third button.
 */
export function TopologyChangedDialog({
  open,
  busy,
  onReload,
  onOverwrite,
  onKeepEditing,
}: TopologyChangedDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const descId = useId();
  const keepEditing = () => {
    if (!busy) onKeepEditing();
  };
  const dialogProps = useModalDialog(dialogRef, open, keepEditing);

  return (
    <dialog
      ref={dialogRef}
      className="m-auto rounded-lg shadow-xl border border-gray-200 p-0 backdrop:bg-black/40 max-w-md w-full"
      aria-labelledby={titleId}
      aria-describedby={descId}
      {...dialogProps}
    >
      <div className="p-6">
        <h2 id={titleId} className="text-lg font-semibold text-gray-900 mb-2">
          {TOPOLOGY_CHANGED_TITLE}
        </h2>
        <p id={descId} className="text-sm text-gray-600 mb-6">
          {TOPOLOGY_CHANGED_TEXT}
        </p>
        <div className="flex justify-end gap-3">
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
      </div>
    </dialog>
  );
}
