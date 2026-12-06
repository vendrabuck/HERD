/**
 * Operator text (a webhook's name, an API token's name) inside a sentence the
 * page writes. In a toast, which renders a string, the text goes through
 * `isolated` and the toast takes `BREAK_ANYWHERE_CLASS`; where JSX carries
 * it, a `<bdi>` with the class does the same (`WebhookName`).
 */

/**
 * `text` between U+2068 FIRST STRONG ISOLATE and U+2069 POP DIRECTIONAL
 * ISOLATE: the plain-text form of `<bdi>`, for a toast, which renders a
 * string. A direction control inside `text` then reorders nothing after it.
 */
export function isolated(text: string): string {
  return `\u2068${text}\u2069`;
}

/** The class that breaks a long unbroken string (a URL) inside its box rather than letting it overflow. */
export const BREAK_ANYWHERE_CLASS = "[overflow-wrap:anywhere]";
