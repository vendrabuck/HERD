import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { SecretCreate, SecretRotateResult, SecretSummary, SecretUpdate } from "@/types/secret.types";
import { hasFields, isString } from "@/lib/errors";
import { readAgainWithoutWaiting } from "./readAgain";
import apiClient from "./client";
import { useOneTimeSecretRequest } from "./oneTimeSecret";

// The secrets service's admin routes (`services/secrets/app/routers/secrets.py`).
// GET /secrets answers a plain list ordered by name, with no paging: every secret
// for an admin (managed ones included, flagged by `managed_by`), and only the
// granted ones for anyone else (OPS-SECRET-5). The writes are admin and
// superadmin only. No call here reads a value: the page never calls the reveal
// route (OPS-SECRET-25), and no answer of the routes it calls carries one.

export const SECRETS_KEY = ["secrets"] as const;

function secretPath(id: string): string {
  return `/secrets/secrets/${encodeURIComponent(id)}`;
}

async function fetchSecrets(): Promise<SecretSummary[]> {
  const resp = await apiClient.get<SecretSummary[]>("/secrets/secrets");
  return resp.data;
}

/**
 * The list: the Secrets page, the hypervisor form's picker (which leaves out
 * managed secrets), and the Grants page's names (asked only while it shows a
 * secret's grant).
 */
export function useSecrets(options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: SECRETS_KEY,
    queryFn: fetchSecrets,
    enabled: options?.enabled ?? true,
  });
}

/** POST /secrets/secrets. The body holds the value the admin typed; the answer is metadata only. */
export async function createSecret(body: SecretCreate): Promise<SecretSummary> {
  const resp = await apiClient.post<SecretSummary>("/secrets/secrets", body);
  return resp.data;
}

/** PUT /secrets/secrets/{id}. The body may hold a new value; the answer is metadata only. */
export async function updateSecret({ id, body }: { id: string; body: SecretUpdate }): Promise<SecretSummary> {
  const resp = await apiClient.put<SecretSummary>(secretPath(id), body);
  return resp.data;
}

async function deleteSecret(id: string): Promise<void> {
  await apiClient.delete(secretPath(id));
}

async function rotateSecretKeys(): Promise<SecretRotateResult> {
  const resp = await apiClient.post<SecretRotateResult>("/secrets/keys/rotate");
  return resp.data;
}

/**
 * Whether a create or update answer names the secret it wrote: a string `id`
 * and `name`, which the page's toast reads. Anything else is read as a lost
 * answer (`UnusableAnswerError`).
 */
export function isUsableSecretAnswer(answer: unknown): boolean {
  return hasFields(answer, { id: isString, name: isString });
}

/**
 * Create a secret, then refetch the list whatever the outcome (OPS-SECRET-27).
 * Deliberately NOT a `useMutation`: TanStack Query keeps a mutation's
 * variables, here the body with the typed value, in its mutation cache after
 * the dialog is gone. `useOneTimeSecretRequest` keeps neither the body nor
 * the answer.
 */
export function useCreateSecret() {
  const { request, isPending } = useOneTimeSecretRequest<SecretCreate, SecretSummary>(
    createSecret,
    SECRETS_KEY,
    isUsableSecretAnswer,
  );
  return { create: request, isPending };
}

/** Edit a secret (its type, its description, and, when asked, its value), as `useCreateSecret` does. */
export function useUpdateSecret() {
  const { request, isPending } = useOneTimeSecretRequest<{ id: string; body: SecretUpdate }, SecretSummary>(
    updateSecret,
    SECRETS_KEY,
    isUsableSecretAnswer,
  );
  return { update: request, isPending };
}

/**
 * DELETE /secrets/secrets/{id} (OPS-SECRET-12 to OPS-SECRET-14), then refetch
 * the list whatever the outcome (OPS-SECRET-28): a 404 means another admin
 * deleted it, and a failure with no usable answer may have deleted it.
 */
export function useDeleteSecret() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteSecret,
    // Whatever the outcome, the list is read again, and the read is never
    // returned, so the caller hears the outcome without waiting for it
    // (issues #1782, #1799).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: SECRETS_KEY }),
  });
}

/**
 * POST /secrets/keys/rotate (OPS-SECRET-17), then refetch the list whatever
 * the outcome (OPS-SECRET-29).
 */
export function useRotateSecretKeys() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: rotateSecretKeys,
    // Whatever the outcome, the list is read again, and the read is never
    // returned, so the caller hears the outcome without waiting for it
    // (issues #1782, #1799).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: SECRETS_KEY }),
  });
}
