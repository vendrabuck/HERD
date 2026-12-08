import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";

/**
 * A secret's name where a sentence, a title, or a table cell carries it
 * (OPS-SECRET-25). The name is operator text, and the server allows format
 * characters in it, direction controls among them: `<bdi>` isolates
 * `containedText` of it (its isolates balanced, its separators made spaces),
 * so a direction control inside it reorders nothing outside it, and
 * `BREAK_ANYWHERE_CLASS` breaks a long name inside its box. It is rendered as
 * text, never as a link, and nothing is cut.
 */
export function SecretName({ name }: { name: string }) {
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(name)}</bdi>;
}
