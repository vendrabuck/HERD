import { useId, type ClipboardEvent, type DragEvent } from "react";
import { emptyEntry, holdsLineBreak, pasteRefusal, type SecretEntryDraft } from "@/lib/secrets";

const FIELD_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100 disabled:text-gray-400";

function pastedText(event: ClipboardEvent<HTMLElement> | DragEvent<HTMLElement>): string {
  const data = "clipboardData" in event ? event.clipboardData : event.dataTransfer;
  return data?.getData("text/plain") ?? data?.getData("text") ?? "";
}

/**
 * The entries of a secret's value (OPS-SECRET-26): each a key and a value,
 * sent as `data`. The typed keys and values live only in the state of the
 * dialog flow that renders this, never anywhere else.
 *
 * A value field is a password input (masked, `autocomplete` off, placeholder
 * "password") unless the entry's Multi-line value is on, when it is a
 * textarea, so a pasted key or certificate keeps its line breaks byte for
 * byte. A browser cannot hold every character in those fields, so a paste or
 * a drop that would be changed is refused with a notice, never changed: a
 * line break into the one-line field (which drops it) and a carriage return
 * into the textarea (which turns it into a line feed). Multi-line value
 * cannot be turned off while the value holds a line break, for the same
 * reason. Nothing is trimmed.
 */
export function SecretEntriesFields({
  entries,
  onChange,
  disabled,
}: {
  entries: SecretEntryDraft[];
  onChange: (entries: SecretEntryDraft[]) => void;
  disabled: boolean;
}) {
  const baseId = useId();
  const change = (index: number, patch: Partial<SecretEntryDraft>) => {
    onChange(entries.map((entry, i) => (i === index ? { ...entry, ...patch } : entry)));
  };

  const guardPaste = (index: number, entry: SecretEntryDraft) => (event: ClipboardEvent<HTMLElement> | DragEvent<HTMLElement>) => {
    const notice = pasteRefusal(pastedText(event), entry.multiline);
    if (notice) event.preventDefault();
    if (notice !== entry.notice) change(index, { notice });
  };

  return (
    <fieldset className="space-y-3" disabled={disabled}>
      <legend className="block text-sm font-medium text-gray-700 mb-1">Value</legend>
      <p className="text-xs text-gray-500">
        One or more entries, each a key and a value, stored encrypted as one value. Every character is kept as
        typed, spaces included. The value is never shown again: to change it, replace it.
      </p>
      {entries.map((entry, index) => {
        const number = index + 1;
        const id = `${baseId}-${index}`;
        const lockedMultiline = entry.multiline && holdsLineBreak(entry.value);
        const onGuard = guardPaste(index, entry);
        return (
          <div key={index} className="rounded-lg border border-gray-200 p-3 space-y-2">
            <div className="flex items-center justify-between">
              <span className="text-xs font-medium uppercase text-gray-500">Entry {number}</span>
              <button
                type="button"
                onClick={() => onChange(entries.filter((_, i) => i !== index))}
                disabled={entries.length === 1}
                aria-label={`Remove entry ${number}`}
                className="text-xs text-red-600 hover:text-red-800 disabled:opacity-50"
              >
                Remove
              </button>
            </div>
            <div>
              <label htmlFor={`${id}-key`} className="block text-xs text-gray-600 mb-1">
                Key
              </label>
              <input
                id={`${id}-key`}
                type="text"
                value={entry.key}
                onChange={(e) => change(index, { key: e.target.value })}
                aria-label={`Entry ${number} key`}
                autoComplete="off"
                autoCapitalize="off"
                spellCheck={false}
                className={`${FIELD_CLASS} font-mono`}
              />
            </div>
            <div>
              <label htmlFor={`${id}-value`} className="block text-xs text-gray-600 mb-1">
                Value
              </label>
              {entry.multiline ? (
                <textarea
                  id={`${id}-value`}
                  value={entry.value}
                  onChange={(e) => change(index, { value: e.target.value, notice: null })}
                  onPaste={onGuard}
                  onDrop={onGuard}
                  aria-label={`Entry ${number} value`}
                  aria-describedby={entry.notice ? `${id}-notice` : undefined}
                  autoComplete="off"
                  autoCapitalize="off"
                  spellCheck={false}
                  rows={6}
                  className={`${FIELD_CLASS} font-mono`}
                />
              ) : (
                <input
                  id={`${id}-value`}
                  type="password"
                  value={entry.value}
                  onChange={(e) => change(index, { value: e.target.value, notice: null })}
                  onPaste={onGuard}
                  onDrop={onGuard}
                  aria-label={`Entry ${number} value`}
                  aria-describedby={entry.notice ? `${id}-notice` : undefined}
                  autoComplete="off"
                  autoCapitalize="off"
                  spellCheck={false}
                  placeholder="password"
                  className={`${FIELD_CLASS} font-mono`}
                />
              )}
              {entry.notice && (
                <p id={`${id}-notice`} role="alert" className="mt-1 text-xs text-red-700">
                  {entry.notice}
                </p>
              )}
            </div>
            <label className="flex items-center gap-2 text-xs text-gray-700">
              <input
                type="checkbox"
                checked={entry.multiline}
                onChange={(e) => change(index, { multiline: e.target.checked, notice: null })}
                disabled={lockedMultiline}
                aria-label={`Entry ${number} multi-line value`}
                aria-describedby={lockedMultiline ? `${id}-multiline-hint ${id}-locked` : `${id}-multiline-hint`}
                className="rounded border-gray-300"
              />
              Multi-line value
              <span id={`${id}-multiline-hint`} className="text-gray-500">
                (for a key file or a certificate; the text is shown as typed)
              </span>
            </label>
            {lockedMultiline && (
              <p id={`${id}-locked`} className="text-xs text-gray-500">
                The value has a line break, so it stays multi-line.
              </p>
            )}
          </div>
        );
      })}
      <button
        type="button"
        onClick={() => onChange([...entries, emptyEntry()])}
        className="text-sm text-blue-600 hover:text-blue-800 disabled:opacity-50"
      >
        Add entry
      </button>
    </fieldset>
  );
}
