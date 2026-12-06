import { useEffect, useId, useRef, useState, type ReactNode } from "react";

/**
 * The body of a dialog that shows a secret the server returns exactly once
 * (issue #1330: an API token at creation, a webhook's signing key at
 * registration; the Secrets page has no such value, since a secret's value is
 * typed in and never comes back). It renders the value read-only with a Copy action and a plain
 * "you will not see this again" note, and keeps nothing: the value lives in
 * the caller's state, and the caller drops it by unmounting this panel when
 * its dialog closes (IAM-APITOK-13). Nothing here logs, stores, toasts, or
 * routes the value.
 *
 * On mount, focus moves to the Copy button (the control the admin needs
 * next); the note is its description. The copy result is announced through a
 * polite status region.
 */
export function OneTimeSecretPanel({
  label,
  noun,
  value,
  onDone,
  children,
}: {
  /** The field's label, in sentence case: "API token". */
  label: string;
  /** The value's name inside a sentence: "API token", "signing secret". */
  noun: string;
  value: string;
  onDone: () => void;
  /** Optional facts about what was created, shown above the value. */
  children?: ReactNode;
}) {
  const fieldId = useId();
  const noteId = useId();
  const copyRef = useRef<HTMLButtonElement>(null);
  const [copyResult, setCopyResult] = useState<"copied" | "failed" | null>(null);

  useEffect(() => {
    copyRef.current?.focus();
  }, []);

  const copy = async () => {
    try {
      if (!navigator.clipboard?.writeText) throw new Error("no clipboard");
      await navigator.clipboard.writeText(value);
      setCopyResult("copied");
    } catch {
      setCopyResult("failed");
    }
  };

  return (
    <div className="space-y-4">
      {children}
      <p
        id={noteId}
        className="px-3 py-2 rounded-lg border border-amber-200 bg-amber-50 text-sm text-amber-800"
      >
        Copy this {noun} now. You will not see it again: no page or request shows it
        later, and closing this dialog discards it.
      </p>
      <div>
        <label htmlFor={fieldId} className="block text-sm font-medium text-gray-700 mb-1">
          {label}
        </label>
        <div className="flex gap-2">
          <input
            id={fieldId}
            type="text"
            readOnly
            value={value}
            autoComplete="off"
            spellCheck={false}
            aria-describedby={noteId}
            onFocus={(e) => e.currentTarget.select()}
            className="flex-1 min-w-0 border border-gray-300 rounded-lg px-3 py-2 text-sm font-mono bg-gray-50 focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
          <button
            ref={copyRef}
            type="button"
            onClick={() => void copy()}
            aria-describedby={noteId}
            className="shrink-0 px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
          >
            Copy {noun}
          </button>
        </div>
        <p role="status" className="mt-1 min-h-5 text-xs text-gray-600">
          {copyResult === "copied"
            ? "Copied to the clipboard."
            : copyResult === "failed"
              ? "Could not copy. Select the value and copy it by hand."
              : ""}
        </p>
      </div>
      <div className="flex justify-end pt-2">
        <button
          type="button"
          onClick={onDone}
          className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
        >
          Done
        </button>
      </div>
    </div>
  );
}
