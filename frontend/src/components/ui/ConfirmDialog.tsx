import { useId, useRef, type ReactNode } from "react";
import { useModalDialog } from "@/hooks/useModalDialog";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  /** Text, or text with inline markup (a `<bdi>` around operator text); it describes the dialog. */
  description: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  destructive?: boolean;
  onConfirm: () => void;
  onCancel: () => void;
}

export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  destructive = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  // Per-instance ids (issue #1318): one ConfirmDialog is mounted per list row.
  const titleId = useId();
  const descId = useId();
  // Escape, the platform's close requests, and any native close all reach
  // onCancel once each; the dialog stays open while `open` is true.
  const dialogProps = useModalDialog(dialogRef, open, onCancel);

  return (
    <dialog
      ref={dialogRef}
      className="m-auto rounded-lg shadow-xl border border-gray-200 p-0 backdrop:bg-black/40 max-w-sm w-full"
      aria-labelledby={titleId}
      aria-describedby={descId}
      {...dialogProps}
    >
      <div className="p-6">
        <h2 id={titleId} className="text-lg font-semibold text-gray-900 mb-2">
          {title}
        </h2>
        <p id={descId} className="text-sm text-gray-600 mb-6">
          {description}
        </p>
        <div className="flex justify-end gap-3">
          <button
            onClick={onCancel}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
          >
            {cancelLabel}
          </button>
          <button
            onClick={onConfirm}
            className={`px-4 py-2 text-sm font-medium text-white rounded-lg transition-colors ${
              destructive
                ? "bg-red-600 hover:bg-red-700"
                : "bg-blue-600 hover:bg-blue-700"
            }`}
          >
            {confirmLabel}
          </button>
        </div>
      </div>
    </dialog>
  );
}
