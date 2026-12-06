import { http, HttpResponse } from "msw";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import { useApiTokens, useCreateApiToken, useRevokeApiToken } from "@/api/apiTokens";

const SECRET = "raw-api-token-from-the-create-answer";

const TOKEN = {
  id: "11111111-1111-1111-1111-111111111111",
  name: "ci-pipeline",
  principal_id: "22222222-2222-2222-2222-222222222222",
  role: "user",
  is_active: true,
  expires_at: null,
  last_used_at: null,
  created_at: "2030-01-01T00:00:00Z",
};

function setup() {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
}

// Everything the query client holds, queries and mutations alike.
function cacheText(client: QueryClient): string {
  const queries = client.getQueryCache().getAll().map((q) => q.state);
  const mutations = client.getMutationCache().getAll().map((m) => m.state);
  return JSON.stringify({ queries, mutations });
}

describe("api tokens client", () => {
  it("useApiTokens reads GET /auth/tokens as a plain list", async () => {
    let calls = 0;
    server.use(
      http.get("/api/auth/tokens", () => {
        calls += 1;
        return HttpResponse.json([TOKEN]);
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => useApiTokens(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([TOKEN]);
    expect(calls).toBe(1);
  });

  it("create posts the body as given, returns the answer with the token, and refetches the list", async () => {
    let posted: unknown = null;
    let listCalls = 0;
    server.use(
      http.get("/api/auth/tokens", () => {
        listCalls += 1;
        return HttpResponse.json([TOKEN]);
      }),
      http.post("/api/auth/tokens", async ({ request }) => {
        posted = await request.json();
        return HttpResponse.json(
          {
            id: TOKEN.id,
            name: TOKEN.name,
            principal_id: TOKEN.principal_id,
            role: "user",
            expires_at: null,
            token: SECRET,
          },
          { status: 201 },
        );
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => ({ list: useApiTokens(), create: useCreateApiToken() }), {
      wrapper,
    });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    expect(listCalls).toBe(1);

    let answer: { token: string } | undefined;
    await act(async () => {
      answer = await result.current.create.create({
        name: "ci-pipeline",
        principal_id: TOKEN.principal_id,
        role: "user",
      });
    });
    expect(answer?.token).toBe(SECRET);
    expect(posted).toEqual({ name: "ci-pipeline", principal_id: TOKEN.principal_id, role: "user" });
    await waitFor(() => expect(listCalls).toBe(2));
    expect(result.current.create.isPending).toBe(false);
  });

  it("create keeps the raw token out of the query client entirely (IAM-APITOK-13)", async () => {
    server.use(
      http.get("/api/auth/tokens", () => HttpResponse.json([TOKEN])),
      http.post("/api/auth/tokens", () =>
        HttpResponse.json({ ...TOKEN, token: SECRET }, { status: 201 }),
      ),
    );
    const { client, wrapper } = setup();
    const { result } = renderHook(() => ({ list: useApiTokens(), create: useCreateApiToken() }), {
      wrapper,
    });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.create.create({ name: "x", principal_id: TOKEN.principal_id, role: "user" });
    });
    // Right after the answer, while a caller would be showing it: neither the
    // query cache nor the mutation cache holds it.
    expect(cacheText(client)).not.toContain(SECRET);
    expect(client.getMutationCache().getAll()).toHaveLength(0);
  });

  it("create reports pending while the request is in flight", async () => {
    let release: () => void = () => {};
    server.use(
      http.post("/api/auth/tokens", async () => {
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        return HttpResponse.json({ ...TOKEN, token: SECRET }, { status: 201 });
      }),
      http.get("/api/auth/tokens", () => HttpResponse.json([])),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => useCreateApiToken(), { wrapper });
    let done: Promise<unknown> = Promise.resolve();
    act(() => {
      done = result.current.create({ name: "x", principal_id: TOKEN.principal_id, role: "user" });
    });
    await waitFor(() => expect(result.current.isPending).toBe(true));
    await act(async () => {
      release();
      await done;
    });
    expect(result.current.isPending).toBe(false);
  });

  it("create rejects with the server's error and clears pending", async () => {
    server.use(
      http.post("/api/auth/tokens", () =>
        HttpResponse.json({ detail: "Principal user not found" }, { status: 404 }),
      ),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => useCreateApiToken(), { wrapper });
    let caught: unknown = null;
    await act(async () => {
      try {
        await result.current.create({ name: "x", principal_id: TOKEN.principal_id, role: "user" });
      } catch (err) {
        caught = err;
      }
    });
    expect((caught as { response?: { status?: number } }).response?.status).toBe(404);
    expect(result.current.isPending).toBe(false);
  });

  it("revoke sends DELETE /auth/tokens/{id} and refetches the list", async () => {
    let deleted = "";
    let listCalls = 0;
    server.use(
      http.get("/api/auth/tokens", () => {
        listCalls += 1;
        return HttpResponse.json([TOKEN]);
      }),
      http.delete("/api/auth/tokens/:id", ({ params }) => {
        deleted = String(params.id);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => ({ list: useApiTokens(), revoke: useRevokeApiToken() }), {
      wrapper,
    });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.revoke.mutateAsync(TOKEN.id);
    });
    expect(deleted).toBe(TOKEN.id);
    await waitFor(() => expect(listCalls).toBe(2));
  });
});
