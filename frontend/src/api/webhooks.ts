import { useMutation, useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import type {
  Webhook,
  WebhookCreate,
  WebhookCreated,
  WebhookDelivery,
  WebhookUpdate,
} from "@/types/webhook.types";
import { hasFields, isString, isStringList, responseStatus } from "@/lib/errors";
import { readAgainWithoutWaiting } from "./readAgain";
import apiClient from "./client";
import { REFUSES_WITH_4XX_OR_503 } from "@/lib/removalOutcome";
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
 * Whether a register answer can be shown: a non-empty `secret`, and every
 * field the dialog renders of the type it renders (INTEG-UI-8). Anything else
 * is read as a lost answer, never rendered.
 */
export function isUsableWebhookCreated(answer: unknown): boolean {
  return hasFields(answer, {
    secret: (v) => typeof v === "string" && v !== "",
    target_url: isString,
    event_types: isStringList,
    description: (v) => v === undefined || v === null || typeof v === "string",
  });
}

/**
 * Register a webhook and refetch the list. Not a `useMutation`, for the reason
 * `useOneTimeSecretRequest` gives: the answer holds the signing key.
 */
export function useRegisterWebhook() {
  const { request, isPending } = useOneTimeSecretRequest<WebhookCreate, WebhookCreated>(
    registerWebhook,
    WEBHOOKS_KEY,
    isUsableWebhookCreated,
  );
  return { register: request, isPending };
}

/**
 * Refetch the list (only the list, not the ledgers under its key) when a
 * request about one subscription answered 404: another admin deleted it, and
 * the page's row is stale (INTEG-UI-6).
 */
function refetchListOnNotFound(queryClient: QueryClient, err: unknown): void {
  if (responseStatus(err) === 404) void queryClient.invalidateQueries({ queryKey: WEBHOOKS_KEY, exact: true });
}

/** PATCH /v1/webhooks/{id} with `{is_active}`: pause or resume (INTEG-HOOK-9), then refetch. */
export function useSetWebhookActive() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: setWebhookActive,
    onSuccess: () => readAgainWithoutWaiting(queryClient, { queryKey: WEBHOOKS_KEY }),
    onError: (err) => {
      if (REFUSES_WITH_4XX_OR_503(err)) readAgainWithoutWaiting(queryClient, { queryKey: WEBHOOKS_KEY });
      else refetchListOnNotFound(queryClient, err);
    },
  });
}

/** DELETE /v1/webhooks/{id}: the subscription, its ledger, and its key (INTEG-HOOK-7, INTEG-HOOK-25). */
export function useDeleteWebhook() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteWebhook,
    onSuccess: (_data, id) => {
      queryClient.removeQueries({ queryKey: [...WEBHOOKS_KEY, id, "deliveries"] });
      readAgainWithoutWaiting(queryClient, { queryKey: WEBHOOKS_KEY, exact: true });
    },
    // Whatever the failure: a 404 means another admin deleted it, and a
    // failure with no usable answer may have deleted it (INTEG-UI-6).
    // Not returned, so the page shows the failure without waiting for the
    // read (issue #1782).
    onError: () => readAgainWithoutWaiting(queryClient, { queryKey: WEBHOOKS_KEY, exact: true }),
  });
}

/** The newest delivery rows of one subscription; no request while `id` is null. */
export function useWebhookDeliveries(id: string | null) {
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: [...WEBHOOKS_KEY, id, "deliveries"],
    queryFn: async () => {
      try {
        return await fetchDeliveries(id as string);
      } catch (err: unknown) {
        refetchListOnNotFound(queryClient, err);
        throw err;
      }
    },
    enabled: id !== null,
  });
}
