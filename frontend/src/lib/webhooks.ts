import type { Webhook, WebhookCreate, WebhookDelivery } from "@/types/webhook.types";

/**
 * The Webhooks page's rules (INTEG-UI-7), the client side of the integration
 * service's own: `WebhookCreate` and `KNOWN_EVENT_TYPES` in
 * `services/integration/app/schemas/webhook.py`. The form refuses exactly
 * what that schema refuses, never more: the schema's lengths count code
 * points (Python `len`), so these do too, not UTF-16 units. The server stays
 * the judge: whether the URL's host resolves to a public address
 * (INTEG-HOOK-2) is decided there only, and its refusal reaches the page.
 * `frontend/src/test/fixtures/webhookFormCases.json` holds the cases both
 * sides are held to.
 */

/** The seven event names a subscription may list (INTEG-HOOK-3), in the order the form offers them. */
export const WEBHOOK_EVENT_TYPES: readonly string[] = [
  "reservation.created",
  "reservation.updated",
  "reservation.cancelled",
  "reservation.completed",
  "reservation.failed",
  "reservation.expiring_soon",
  "device.health_transition",
];

/** `target_url`'s `max_length`. */
export const WEBHOOK_URL_MAX = 2048;
/** `description`'s `max_length`. */
export const WEBHOOK_DESCRIPTION_MAX = 1024;

/** The register form as typed: the URL, the ticked events, the description ("" for none). */
export interface WebhookForm {
  target_url: string;
  event_types: string[];
  description: string;
}

/** A string's length as Python counts it: code points, so a surrogate pair is one. */
export function codePointLength(text: string): number {
  return Array.from(text).length;
}

/**
 * The first reason the server's schema would refuse the form, or null when it
 * would accept it. An empty URL, a URL over 2048 code points, a URL that does
 * not start with `http://` or `https://` (case-sensitive, as `str.startswith`
 * is), no event, an event name the server does not know, or a description
 * over 1024 code points. Nothing else is checked: a URL of spaces after the
 * scheme, a host that does not resolve, and a description of spaces all go to
 * the server.
 */
export function webhookFormProblem(form: WebhookForm): string | null {
  if (form.target_url === "") return "Target URL is required";
  if (codePointLength(form.target_url) > WEBHOOK_URL_MAX) {
    return `Target URL is at most ${WEBHOOK_URL_MAX} characters`;
  }
  if (!form.target_url.startsWith("http://") && !form.target_url.startsWith("https://")) {
    return "Target URL must start with http:// or https://";
  }
  if (form.event_types.length === 0) return "Choose at least one event";
  if (form.event_types.some((name) => !WEBHOOK_EVENT_TYPES.includes(name))) {
    return "Choose only the events listed";
  }
  if (codePointLength(form.description) > WEBHOOK_DESCRIPTION_MAX) {
    return `Description is at most ${WEBHOOK_DESCRIPTION_MAX} characters`;
  }
  return null;
}

/**
 * The body the form sends: the URL and the description as typed, the ticked
 * events in the order the form lists them (any other name after them, as
 * given, for the server to refuse), and no `description` key when the field
 * is empty (the server stores null). Never a `secret`: the server generates
 * the signing key.
 */
export function webhookCreateBody(form: WebhookForm): WebhookCreate {
  const body: WebhookCreate = {
    target_url: form.target_url,
    event_types: [
      ...WEBHOOK_EVENT_TYPES.filter((name) => form.event_types.includes(name)),
      ...form.event_types.filter((name) => !WEBHOOK_EVENT_TYPES.includes(name)),
    ],
  };
  if (form.description !== "") body.description = form.description;
  return body;
}

/**
 * The name the page gives a subscription in its per-row controls and
 * confirmations: its description when it holds more than spaces, else its
 * target URL. A subscription has no name of its own.
 */
export function webhookName(webhook: Pick<Webhook, "description" | "target_url">): string {
  return webhook.description && webhook.description.trim() !== "" ? webhook.description : webhook.target_url;
}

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

/** How many of the given ledger rows have each status, in first-seen order of status. */
export function deliveryCounts(rows: readonly Pick<WebhookDelivery, "status">[]): [string, number][] {
  const counts = new Map<string, number>();
  for (const row of rows) counts.set(row.status, (counts.get(row.status) ?? 0) + 1);
  return [...counts.entries()];
}
