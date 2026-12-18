/** A button a toast offers beside its Dismiss: its visible label and what it does. */
export interface ToastAction {
  label: string;
  onClick: () => void;
}

/**
 * The body of a toast that stays until it is dismissed
 * (`toastErrorUntilDismissed`): the text, then, when given, an action button
 * (`toastSuccessWithAction`), then a close button named "Dismiss", as
 * `ForkSaveResultToast` has.
 */
export function DismissibleToastText({
  text,
  onDismiss,
  action,
}: {
  text: string;
  onDismiss: () => void;
  action?: ToastAction;
}) {
  return (
    <span className="flex items-start gap-3">
      <span className="flex-1 min-w-0">{text}</span>
      {action && (
        <button
          type="button"
          onClick={action.onClick}
          className="text-sm font-medium text-blue-600 hover:text-blue-700 whitespace-nowrap transition-colors"
        >
          {action.label}
        </button>
      )}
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
