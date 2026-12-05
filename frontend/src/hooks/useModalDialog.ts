import { useCallback, useEffect, useRef, type KeyboardEvent, type RefObject } from "react";

/**
 * Escape key presses a dialog has already turned into a close request. A
 * dialog nested inside another in the React tree sees the same key press
 * first; the outer one then leaves it alone, so Escape closes only the
 * innermost dialog.
 */
const answeredEscapes = new WeakSet<Event>();

/**
 * Keeps a native `<dialog>` opened with `showModal()` in step with a React
 * `open` flag, whatever the browser does natively. The one implementation
 * behind `Modal`, `ConfirmDialog`, and `BulkImportExport`.
 *
 * While `open` is true the dialog is open and modal: the owner decides every
 * close. Each close request reaches `onCloseRequest` exactly once; an owner
 * that allows the close sets `open` to false, one that refuses leaves it true
 * and the dialog stays.
 *
 * - Escape is handled on keydown. The capture-phase handler cancels the
 *   default action of every Escape whose target is inside the dialog, so the
 *   browser's own close request (which, on a repeated Escape with no user
 *   activation between, closes the dialog without a cancelable `cancel`
 *   event) never starts. The bubble-phase handler turns the key press into one close
 *   request, unless a widget inside the dialog stopped its propagation (it
 *   handled the key itself), a nested dialog already answered it, or an
 *   input method is composing text (Escape then ends the composition only).
 *   An Escape whose target is outside the dialog (the body, when nothing has
 *   focus) is left to the browser and the native-close rule below.
 * - A `cancel` event the page may refuse (the platform's close request from
 *   elsewhere, such as the Android back gesture) is refused and reported.
 * - Any native close the hook did not make itself (a close request the page
 *   could not refuse, `dialog.close()` called by other code, a
 *   `<form method="dialog">` submission) is undone while `open` is still
 *   true: the dialog is shown again, focus goes back to the element inside
 *   it that last had it (when that element can still take focus), and the
 *   close is reported as one close request.
 *
 * Returns the two keydown handlers for the `<dialog>` element.
 */
export function useModalDialog(
  dialogRef: RefObject<HTMLDialogElement | null>,
  open: boolean,
  onCloseRequest: () => void,
): {
  onKeyDownCapture: (e: KeyboardEvent<HTMLDialogElement>) => void;
  onKeyDown: (e: KeyboardEvent<HTMLDialogElement>) => void;
} {
  // The latest callback and open flag, read by listeners installed once.
  const requestRef = useRef(onCloseRequest);
  useEffect(() => {
    requestRef.current = onCloseRequest;
  }, [onCloseRequest]);
  const openRef = useRef(open);
  // The element inside the dialog that last had focus.
  const lastFocusRef = useRef<HTMLElement | null>(null);

  useEffect(() => {
    openRef.current = open;
    const dialog = dialogRef.current;
    if (!dialog) return;
    if (open && !dialog.open) {
      dialog.showModal();
    } else if (!open && dialog.open) {
      dialog.close();
    }
  }, [open, dialogRef]);

  useEffect(() => {
    const dialog = dialogRef.current;
    if (!dialog) return;
    const handleFocusIn = (e: FocusEvent) => {
      if (e.target instanceof HTMLElement) lastFocusRef.current = e.target;
    };
    const handleCancel = (e: Event) => {
      e.preventDefault();
      // A cancel the page cannot refuse is followed by the native close,
      // which handleClose reports; reporting it here too would be twice.
      if (e.cancelable) requestRef.current();
    };
    const handleClose = () => {
      if (!openRef.current || dialog.open) return;
      // Read before showModal(), whose own focusing moves lastFocusRef.
      const last = lastFocusRef.current;
      dialog.showModal();
      if (last && last.isConnected && dialog.contains(last)) last.focus({ preventScroll: true });
      requestRef.current();
    };
    dialog.addEventListener("focusin", handleFocusIn);
    dialog.addEventListener("cancel", handleCancel);
    dialog.addEventListener("close", handleClose);
    return () => {
      dialog.removeEventListener("focusin", handleFocusIn);
      dialog.removeEventListener("cancel", handleCancel);
      dialog.removeEventListener("close", handleClose);
    };
  }, [dialogRef]);

  const onKeyDownCapture = useCallback((e: KeyboardEvent<HTMLDialogElement>) => {
    if (e.key === "Escape") e.preventDefault();
  }, []);

  const onKeyDown = useCallback((e: KeyboardEvent<HTMLDialogElement>) => {
    if (e.key !== "Escape" || e.nativeEvent.isComposing) return;
    if (answeredEscapes.has(e.nativeEvent)) return;
    answeredEscapes.add(e.nativeEvent);
    requestRef.current();
  }, []);

  return { onKeyDownCapture, onKeyDown };
}
