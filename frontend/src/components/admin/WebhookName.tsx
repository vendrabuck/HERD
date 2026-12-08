import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { webhookName } from "@/lib/webhooks";
import type { Webhook } from "@/types/webhook.types";

/**
 * A webhook's name (`webhookName`: its description, else its target URL) where
 * a sentence or a title carries it (INTEG-UI-6). The name is operator text:
 * `<bdi>` isolates `containedText` of it (its isolates balanced, its
 * separators made spaces), so a direction control inside it (a right-to-left
 * override) reorders nothing outside it, and `BREAK_ANYWHERE_CLASS` breaks
 * a long unbroken URL inside its box instead of letting it overflow. Nothing
 * is cut: the whole name is shown.
 */
export function WebhookName({ webhook }: { webhook: Pick<Webhook, "description" | "target_url"> }) {
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(webhookName(webhook))}</bdi>;
}
