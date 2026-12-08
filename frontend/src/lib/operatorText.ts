/**
 * Operator text (a webhook's name, an API token's name) inside a sentence the
 * page writes. In a toast, which renders a string, the text goes through
 * `isolated` and the toast takes `BREAK_ANYWHERE_CLASS`; where JSX carries
 * it, a `<bdi>` with the class holds `containedText` of it (`WebhookName`).
 */

// The isolate initiators: U+2066 LEFT-TO-RIGHT ISOLATE, U+2067 RIGHT-TO-LEFT
// ISOLATE, U+2068 FIRST STRONG ISOLATE.
const ISOLATE_OPENERS: ReadonlySet<string> = new Set(["\u2066", "\u2067", "\u2068"]);
// U+2069 POP DIRECTIONAL ISOLATE, which closes the innermost isolate still open.
const ISOLATE_CLOSER = "\u2069";
// Bidi class B (paragraph separator) in UAX #9: each ends the paragraph, and
// with it every isolate, embedding, and override. Then class S (segment
// separator: U+0009, U+000B, U+001F), whose rule L1 resets the whitespace and
// isolate controls just before it to the paragraph level, outside text included.
const SEPARATORS: ReadonlySet<string> = new Set([
  "\u000A",
  "\u000D",
  "\u001C",
  "\u001D",
  "\u001E",
  "\u0085",
  "\u2029",
  "\u0009",
  "\u000B",
  "\u001F",
]);

/**
 * `text` with its isolates balanced and no separator, so that, put inside an
 * isolate, nothing in it reaches past that isolate's end (UAX #9 BD9, X6a,
 * P1, L1). Each U+2069 that closes no isolate opened earlier in `text` is
 * dropped, one U+2069 is appended for each isolate `text` opens and leaves
 * open, and each bidi class B character (U+000A, U+000D, U+001C to U+001E,
 * U+0085, U+2029) and class S character (U+0009, U+000B, U+001F) becomes a
 * space. Every other character is kept in place, so text with balanced
 * isolates and no class B or S character is returned unchanged, its own
 * direction controls included; they then act only inside the isolate.
 */
export function containedText(text: string): string {
  let open = 0;
  let out = "";
  for (const point of text) {
    if (SEPARATORS.has(point)) {
      out += " ";
    } else if (ISOLATE_OPENERS.has(point)) {
      open++;
      out += point;
    } else if (point === ISOLATE_CLOSER) {
      if (open > 0) {
        open--;
        out += point;
      }
    } else {
      out += point;
    }
  }
  return out + ISOLATE_CLOSER.repeat(open);
}

/**
 * `containedText(text)` between U+2068 FIRST STRONG ISOLATE and U+2069 POP
 * DIRECTIONAL ISOLATE: the plain-text form of `<bdi>`, for a toast, which
 * renders a string. The final U+2069 is the one that closes the leading
 * U+2068, so no character of `text` (a direction control, an isolate control,
 * a separator) changes the order or direction of anything outside the pair.
 */
export function isolated(text: string): string {
  return `\u2068${containedText(text)}\u2069`;
}

/** The class that breaks a long unbroken string (a URL) inside its box rather than letting it overflow. */
export const BREAK_ANYWHERE_CLASS = "[overflow-wrap:anywhere]";
