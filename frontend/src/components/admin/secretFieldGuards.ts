import { useState, type ClipboardEvent, type DragEvent } from "react";
import { oneLinePasteRefusal } from "@/lib/secrets";

/**
 * On every field of the secret dialogs: the opt-outs the common browser
 * password managers honor (1Password, LastPass, Bitwarden, and the
 * `data-form-type` hint several read), so none offers to fill a field from a
 * saved login. `autocomplete` stays "off": "new-password" would invite the
 * browser to suggest a generated password into a value field. A browser may
 * still offer to save a typed value (OPS-SECRET-26); this cannot be tested
 * outside a real browser.
 */
export const PASSWORD_MANAGER_OPT_OUT = {
  autoComplete: "off",
  "data-1p-ignore": "true",
  "data-lpignore": "true",
  "data-bwignore": "true",
  "data-form-type": "other",
} as const;

/** On the name, the keys, and the multi-line value: no browser feature rewrites typed text. */
export const NO_TEXT_ASSIST = { autoCorrect: "off", autoCapitalize: "off", spellCheck: false } as const;

/** On the multi-line value: the grammar extensions' opt-outs. */
export const GRAMMAR_OPT_OUT = { "data-gramm": "false", "data-enable-grammarly": "false" } as const;

export function pastedText(event: ClipboardEvent<HTMLElement> | DragEvent<HTMLElement>): string {
  const data = "clipboardData" in event ? event.clipboardData : event.dataTransfer;
  return data?.getData("text/plain") ?? data?.getData("text") ?? "";
}

/**
 * The paste guard of a one-line name or description field: a paste or a drop
 * holding a line break is refused, never changed, and `notice` says why until
 * the next paste, drop, or edit (`clear`).
 */
export function useOneLinePasteGuard() {
  const [notice, setNotice] = useState<string | null>(null);
  const guard = (event: ClipboardEvent<HTMLElement> | DragEvent<HTMLElement>) => {
    const refusal = oneLinePasteRefusal(pastedText(event));
    if (refusal) event.preventDefault();
    setNotice(refusal);
  };
  return { notice, guard, clear: () => setNotice(null) };
}

/** A field's `aria-describedby`: its hint, then its notice while one shows. */
export function describedBy(hintId: string | undefined, noticeId: string, notice: string | null): string | undefined {
  const ids = [hintId, notice ? noticeId : undefined].filter((id): id is string => Boolean(id));
  return ids.length > 0 ? ids.join(" ") : undefined;
}
