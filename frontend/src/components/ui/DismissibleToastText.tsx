/**
 * The body of a toast that stays until it is dismissed
 * (`toastErrorUntilDismissed`): the text, then a close button named
 * "Dismiss", as `ForkSaveResultToast` has.
 */
export function DismissibleToastText({ text, onDismiss }: { text: string; onDismiss: () => void }) {
  return (
    <span className="flex items-start gap-3">
      <span className="flex-1 min-w-0">{text}</span>
      <button
        type="button"
        onClick={onDismiss}
        aria-label="Dismiss"
        className="text-gray-400 hover:text-gray-600 text-lg leading-none"
      >
        &times;
      </button>
    </span>
  );
}
