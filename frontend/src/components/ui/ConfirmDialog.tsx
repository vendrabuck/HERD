import { useEffect, useId, useRef, useState, type ReactNode } from "react";
import { useModalDialog } from "@/hooks/useModalDialog";

interface ConfirmDialogProps {
  open: boolean;
  title: string;
  /** Text, or text with inline markup (a `<bdi>` around operator text); it describes the dialog. */
  description: ReactNode;
  confirmLabel?: string;
  cancelLabel?: string;
  destructive?: boolean;
  /**
   * Confirm is disabled (nothing to confirm, for example a bulk action with
   * no eligible row); Cancel still closes the dialog.
   */
  confirmDisabled?: boolean;
  /**
   * Runs on Confirm. When it returns a promise, the dialog waits for it to
   * settle (`ConfirmDialog` says what it does meanwhile); any other return
   * value leaves the dialog as it was.
   */
  onConfirm: () => unknown;
  onCancel: () => void;
}

function isPromiseLike(value: unknown): value is PromiseLike<unknown> {
  return (
    (typeof value === "object" || typeof value === "function") &&
    value !== null &&
    typeof (value as { then?: unknown }).then === "function"
  );
}

/**
 * The one confirm dialog. While a promise `onConfirm` returned is out, the
 * action is under way: Confirm and Cancel are disabled (Confirm is also
 * `aria-disabled` and `aria-busy`), a second activation of Confirm, even one
 * in the same task as the first, calls nothing, and the dialog's own close
 * requests (Escape, the platform's close request, a native close) do not
 * reach `onCancel`, so the action is never sent twice and the dialog never
 * reads as cancelled while it is carried out. When the promise settles,
 * fulfilled or rejected, both buttons are enabled again; the owner closes the
 * dialog, usually right after. The dialog only waits for the promise: a
 * rejection is the owner's to handle, and one the owner leaves unhandled is
 * still reported as unhandled. When the owner closes the dialog before its
 * promise settles, the dialog forgets it, so the next opening starts enabled.
 */
export function ConfirmDialog({
  open,
  title,
  description,
  confirmLabel = "Confirm",
  cancelLabel = "Cancel",
  destructive = false,
  confirmDisabled = false,
  onConfirm,
  onCancel,
}: ConfirmDialogProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  // Per-instance ids (issue #1318): one ConfirmDialog is mounted per list row.
  const titleId = useId();
  const descId = useId();

  // The confirm whose promise is out, if any. The ref is set in the click
  // itself, so a second activation before the next render already finds it;
  // the state renders the buttons disabled.
  const outRef = useRef<object | null>(null);
  const [out, setOut] = useState<object | null>(null);
  const [wasOpen, setWasOpen] = useState(open);
  if (wasOpen !== open) {
    setWasOpen(open);
    if (!open) setOut(null);
  }
  useEffect(() => {
    if (!open) outRef.current = null;
  }, [open]);
  const busy = out !== null;

  const cancel = () => {
    if (outRef.current === null) onCancel();
  };

  const confirm = () => {
    if (outRef.current !== null) return;
    const result = onConfirm();
    if (!isPromiseLike(result)) return;
    const token = {};
    outRef.current = token;
    setOut(token);
    const settle = () => {
      if (outRef.current === token) outRef.current = null;
      setOut((current) => (current === token ? null : current));
    };
    // `finally` passes a rejection on: the promise it returns rejects with
    // the same reason, so a rejection nobody handles is still reported.
    void Promise.resolve(result).finally(settle);
  };

  // Escape, the platform's close requests, and any native close all reach
  // `cancel` once each; the dialog stays open while `open` is true.
  const dialogProps = useModalDialog(dialogRef, open, cancel);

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
            onClick={cancel}
            disabled={busy}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 disabled:opacity-50 transition-colors"
          >
            {cancelLabel}
          </button>
          <button
            onClick={confirm}
            disabled={busy || confirmDisabled}
            aria-disabled={busy || undefined}
            aria-busy={busy || undefined}
            className={`px-4 py-2 text-sm font-medium text-white rounded-lg disabled:opacity-50 transition-colors ${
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
