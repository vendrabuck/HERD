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
 * `className` goes to the toast's box. With `id`, a later call under the same
 * id replaces the earlier toast instead of stacking another. Returns the
 * toast's id.
 */
export function toastErrorUntilDismissed(
  text: string,
  options: { className?: string; id?: string } = {},
): string {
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

/**
 * A success toast that stays until it is dismissed and offers one action
 * beside its Dismiss button (the topology editor's "Reservation created" with
 * Open reservation): a toast with a button must not time out under the
 * user's pointer. The action closes the toast, then runs `onAction`. With
 * `id`, a later call under the same id replaces the earlier toast instead of
 * stacking another (react-hot-toast updates a toast in place by id), so
 * repeated creates leave one toast, offering the latest.
 * Returns the toast's id.
 */
export function toastSuccessWithAction(
  text: string,
  action: { label: string; onAction: () => void },
  options: { id?: string } = {},
): string {
  return toast.success(
    (t) =>
      createElement(DismissibleToastText, {
        text,
        onDismiss: () => toast.dismiss(t.id),
        action: {
          label: action.label,
          onClick: () => {
            toast.dismiss(t.id);
            action.onAction();
          },
        },
      }),
    { ...options, duration: Infinity },
  );
}
