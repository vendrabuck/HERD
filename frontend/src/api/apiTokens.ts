import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ApiToken, ApiTokenCreate, ApiTokenCreated } from "@/types/apiToken.types";
import { hasFields, isString, type FieldCheck } from "@/lib/errors";
import { readAgainWithoutWaiting } from "./readAgain";
import apiClient from "./client";
import { useOneTimeSecretRequest } from "./oneTimeSecret";

// The auth service's API token routes (`services/auth/app/routers/tokens.py`),
// admin and superadmin only. GET /tokens answers a plain list, every token
// newest first, with no paging (IAM-APITOK-6).

export const API_TOKENS_KEY = ["apiTokens"] as const;

async function fetchApiTokens(): Promise<ApiToken[]> {
  const resp = await apiClient.get<ApiToken[]>("/auth/tokens");
  return resp.data;
}

/**
 * POST /auth/tokens. The answer carries the raw token, the one time it is ever
 * returned (IAM-APITOK-4); the caller keeps it in component state only.
 */
export async function createApiToken(body: ApiTokenCreate): Promise<ApiTokenCreated> {
  const resp = await apiClient.post<ApiTokenCreated>("/auth/tokens", body);
  return resp.data;
}

async function revokeApiToken(id: string): Promise<void> {
  await apiClient.delete(`/auth/tokens/${encodeURIComponent(id)}`);
}

export function useApiTokens() {
  return useQuery({ queryKey: API_TOKENS_KEY, queryFn: fetchApiTokens });
}

/**
 * Whether a create answer can be shown: a non-empty `token`, and every field
 * the dialog renders of the type it renders (IAM-APITOK-13). Anything else is
 * read as a lost answer, never rendered.
 */
export function isUsableApiTokenCreated(answer: unknown): boolean {
  const expiresAt: FieldCheck = (v) => v === undefined || v === null || typeof v === "string";
  return hasFields(answer, {
    token: (v) => typeof v === "string" && v !== "",
    name: isString,
    principal_id: isString,
    role: isString,
    expires_at: expiresAt,
  });
}

/**
 * Create a token and refetch the list (IAM-APITOK-13). Deliberately NOT a
 * `useMutation`, for the reason `useOneTimeSecretRequest` gives: the answer
 * is the raw token, and a mutation's cache would keep it after the dialog is
 * gone. The list refetch reads GET /tokens, which never carries the token.
 */
export function useCreateApiToken() {
  const { request, isPending } = useOneTimeSecretRequest<ApiTokenCreate, ApiTokenCreated>(
    createApiToken,
    API_TOKENS_KEY,
    isUsableApiTokenCreated,
  );
  return { create: request, isPending };
}

/** DELETE /auth/tokens/{id}: revoke (IAM-APITOK-7), then refetch the list. */
export function useRevokeApiToken() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: revokeApiToken,
    // Whatever the outcome, the list is read again, and the read is never
    // returned, so the caller hears the outcome without waiting for it
    // (issues #1782, #1799).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: API_TOKENS_KEY }),
  });
}
