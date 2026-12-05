import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type {
  Webhook,
  WebhookCreate,
  WebhookCreated,
  WebhookDelivery,
  WebhookUpdate,
} from "@/types/webhook.types";
import apiClient from "./client";
import { useOneTimeSecretRequest } from "./oneTimeSecret";

// The integration service's webhook routes (`services/integration/app/routers/webhooks.py`),
// under /api/v1, admin and superadmin only (INTEG-HOOK-1). GET /webhooks
// answers a plain list, every subscription newest first, with no paging
// (INTEG-HOOK-6); GET /webhooks/{id}/deliveries answers the newest `limit`
// ledger rows, 1 to 500, with no total (INTEG-HOOK-10).

export const WEBHOOKS_KEY = ["webhooks"] as const;

/**
 * How many delivery rows the page asks for: the route's own default. The
 * route answers no total, so the page cannot tell whether older rows exist;
 * it says so when the answer is this long.
 */
export const DELIVERIES_LIMIT = 100;

function webhookPath(id: string): string {
  return `/v1/webhooks/${encodeURIComponent(id)}`;
}

async function fetchWebhooks(): Promise<Webhook[]> {
  const resp = await apiClient.get<Webhook[]>("/v1/webhooks");
  return resp.data;
}

/**
 * POST /v1/webhooks. The answer carries the signing key, the one time it is
 * ever returned (INTEG-HOOK-5); the caller keeps it in component state only.
 */
export async function registerWebhook(body: WebhookCreate): Promise<WebhookCreated> {
  const resp = await apiClient.post<WebhookCreated>("/v1/webhooks", body);
  return resp.data;
}

async function setWebhookActive({ id, isActive }: { id: string; isActive: boolean }): Promise<Webhook> {
  const body: WebhookUpdate = { is_active: isActive };
  const resp = await apiClient.patch<Webhook>(webhookPath(id), body);
  return resp.data;
}

async function deleteWebhook(id: string): Promise<void> {
  await apiClient.delete(webhookPath(id));
}

async function fetchDeliveries(id: string): Promise<WebhookDelivery[]> {
  const resp = await apiClient.get<WebhookDelivery[]>(`${webhookPath(id)}/deliveries`, {
    params: { limit: DELIVERIES_LIMIT },
  });
  return resp.data;
}

export function useWebhooks() {
  return useQuery({ queryKey: WEBHOOKS_KEY, queryFn: fetchWebhooks });
}

/**
 * Register a webhook and refetch the list. Not a `useMutation`, for the reason
 * `useOneTimeSecretRequest` gives: the answer holds the signing key.
 */
export function useRegisterWebhook() {
  const { request, isPending } = useOneTimeSecretRequest<WebhookCreate, WebhookCreated>(
    registerWebhook,
    WEBHOOKS_KEY,
  );
  return { register: request, isPending };
}

/** PATCH /v1/webhooks/{id} with `{is_active}`: pause or resume (INTEG-HOOK-9), then refetch. */
export function useSetWebhookActive() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: setWebhookActive,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: WEBHOOKS_KEY }),
  });
}

/** DELETE /v1/webhooks/{id}: the subscription, its ledger, and its key (INTEG-HOOK-7, INTEG-HOOK-25). */
export function useDeleteWebhook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteWebhook,
    onSuccess: (_data, id) => {
      queryClient.removeQueries({ queryKey: [...WEBHOOKS_KEY, id, "deliveries"] });
      return queryClient.invalidateQueries({ queryKey: WEBHOOKS_KEY, exact: true });
    },
  });
}

/** The newest delivery rows of one subscription; no request while `id` is null. */
export function useWebhookDeliveries(id: string | null) {
  return useQuery({
    queryKey: [...WEBHOOKS_KEY, id, "deliveries"],
    queryFn: () => fetchDeliveries(id as string),
    enabled: id !== null,
  });
}
