import { useId, useRef } from "react";
import { useModalDialog } from "@/hooks/useModalDialog";

interface ModalProps {
  open: boolean;
  onClose: () => void;
  /** Text, or text with inline markup (a `<bdi>` around operator text); it names the dialog. */
  title: React.ReactNode;
  children: React.ReactNode;
  className?: string;
  // Overrides the default "p-6" body padding; wider dialogs (e.g. the wiring
  // dialog's three-column layout) need flush edges the default padding breaks.
  bodyClassName?: string;
}

export function Modal({ open, onClose, title, children, className, bodyClassName }: ModalProps) {
  const dialogRef = useRef<HTMLDialogElement>(null);
  // A per-instance title id (issue #1318): closed Modals stay mounted, so a
  // shared literal id would name every dialog after the first title in the DOM.
  const titleId = useId();
  // Escape, the platform's close requests, and any native close all reach
  // onClose once each; the dialog stays open while `open` is true.
  const dialogProps = useModalDialog(dialogRef, open, onClose);

  return (
    <dialog
      ref={dialogRef}
      className={`m-auto rounded-lg shadow-xl border border-gray-200 p-0 backdrop:bg-black/40 w-full ${className ?? "max-w-lg"}`}
      aria-labelledby={titleId}
      {...dialogProps}
    >
      <div className="flex items-center justify-between px-6 py-4 border-b border-gray-200">
        <h2 id={titleId} className="text-lg font-semibold text-gray-900">
          {title}
        </h2>
        <button
          onClick={onClose}
          aria-label="Close dialog"
          className="text-gray-400 hover:text-gray-600 text-xl leading-none px-1"
        >
          &times;
        </button>
      </div>
      <div className={bodyClassName ?? "p-6"}>{children}</div>
    </dialog>
  );
}
