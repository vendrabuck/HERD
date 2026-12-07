import { createElement } from "react";
import toast from "react-hot-toast";
import { DismissibleToastText } from "@/components/ui/DismissibleToastText";

/**
 * An error toast that stays until the admin dismisses it, for a message that
 * needs an action (a credential may exist that nobody saw) and is too long to
 * read in the default four seconds. It never times out (`duration:
 * Infinity`); its Dismiss button closes it (`toast.dismiss` with its id), the
 * pattern of the fork save toast. It stays an error toast, so the toaster
 * shows the error icon and reads the text out in its polite status region.
 * `className` goes to the toast's box. Returns the toast's id.
 */
export function toastErrorUntilDismissed(text: string, options: { className?: string } = {}): string {
  return toast.error(
    (t) => createElement(DismissibleToastText, { text, onDismiss: () => toast.dismiss(t.id) }),
    { ...options, duration: Infinity },
  );
}

/**
 * A success toast that stays until the admin dismisses it, for a success that
 * carries something to read before it goes (Duplicate's list of the values it
 * left out, INV-LIST-20): `toastErrorUntilDismissed`'s body and Dismiss
 * button, with the success icon. `className` goes to the toast's box.
 * Returns the toast's id.
 */
export function toastSuccessUntilDismissed(text: string, options: { className?: string } = {}): string {
  return toast.success(
    (t) => createElement(DismissibleToastText, { text, onDismiss: () => toast.dismiss(t.id) }),
    { ...options, duration: Infinity },
  );
}
