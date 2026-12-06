// The integration service's webhook shapes (`services/integration/app/schemas/webhook.py`),
// served under /api/v1/webhooks.

/** One row of GET /v1/webhooks, or GET or PATCH /v1/webhooks/{id}: never the signing key. */
export interface Webhook {
  id: string;
  target_url: string;
  event_types: string[];
  is_active: boolean;
  description: string | null;
  created_by: string | null;
  created_at: string;
  /**
   * A delete began and did not finish, so the signing key may be gone: the
   * webhook is left out of every event handled after the mark (one already
   * being delivered finishes) and cannot be resumed, and deleting it again
   * finishes the delete (INTEG-HOOK-25).
   */
  delete_pending: boolean;
}

/**
 * Body of POST /v1/webhooks. The page never sends `secret`, so the server
 * generates the signing key (INTEG-HOOK-5); an omitted `description` is null.
 */
export interface WebhookCreate {
  target_url: string;
  event_types: string[];
  description?: string | null;
}

/**
 * The answer of POST /v1/webhooks. `secret` is the signing key, returned this
 * once and never again (INTEG-HOOK-5, INTEG-HOOK-28): it is held only by the
 * dialog that shows it (`components/admin/RegisterWebhookDialog.tsx`), never
 * in a query cache, a store, storage, a URL, a toast, or a log.
 */
export interface WebhookCreated extends Webhook {
  secret: string;
}

/** Body of PATCH /v1/webhooks/{id}: pause (false) or resume (true), nothing else (INTEG-HOOK-9). */
export interface WebhookUpdate {
  is_active: boolean;
}

/** One row of GET /v1/webhooks/{id}/deliveries, the delivery ledger (INTEG-HOOK-10). */
export interface WebhookDelivery {
  id: string;
  subscription_id: string;
  event_id: string;
  event_type: string;
  /** `delivered`, `dead`, or `failed` (the state model in docs/specs/integration.md). */
  status: string;
  attempts: number;
  response_status: number | null;
  last_error: string | null;
  created_at: string;
  delivered_at: string | null;
}
