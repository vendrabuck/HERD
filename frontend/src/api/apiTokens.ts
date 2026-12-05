import { useCallback, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import type { ApiToken, ApiTokenCreate, ApiTokenCreated } from "@/types/apiToken.types";
import apiClient from "./client";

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
 * Create a token and refetch the list (IAM-APITOK-13). Deliberately NOT a
 * `useMutation`: TanStack Query keeps a mutation's result in its mutation
 * cache (`state.data`) until the mutation is garbage collected, minutes after
 * the dialog closed, and the result here is the raw token. This hook hands the
 * answer straight back to its caller and keeps nothing; the list refetch reads
 * GET /tokens, which never carries the token.
 */
export function useCreateApiToken() {
  const queryClient = useQueryClient();
  const [isPending, setIsPending] = useState(false);
  const create = useCallback(
    async (body: ApiTokenCreate): Promise<ApiTokenCreated> => {
      setIsPending(true);
      try {
        const created = await createApiToken(body);
        void queryClient.invalidateQueries({ queryKey: API_TOKENS_KEY });
        return created;
      } finally {
        setIsPending(false);
      }
    },
    [queryClient],
  );
  return { create, isPending };
}

/** DELETE /auth/tokens/{id}: revoke (IAM-APITOK-7), then refetch the list. */
export function useRevokeApiToken() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: revokeApiToken,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: API_TOKENS_KEY }),
  });
}
