import { http, HttpResponse } from "msw";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import {
  DELIVERIES_LIMIT,
  useDeleteWebhook,
  useRegisterWebhook,
  useSetWebhookActive,
  useWebhookDeliveries,
  useWebhooks,
} from "@/api/webhooks";

const SECRET = "signing-key-from-the-register-answer";

const WEBHOOK = {
  id: "11111111-1111-1111-1111-111111111111",
  target_url: "https://receiver.example.com/hook",
  event_types: ["reservation.created"],
  is_active: true,
  description: "billing",
  created_by: "22222222-2222-2222-2222-222222222222",
  created_at: "2030-01-01T00:00:00Z",
};

const DELIVERY = {
  id: "33333333-3333-3333-3333-333333333333",
  subscription_id: WEBHOOK.id,
  event_id: "evt-1",
  event_type: "reservation.created",
  status: "delivered",
  attempts: 1,
  response_status: 200,
  last_error: null,
  created_at: "2030-01-01T00:00:00Z",
  delivered_at: "2030-01-01T00:00:01Z",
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

describe("webhooks client", () => {
  it("useWebhooks reads GET /v1/webhooks as a plain list", async () => {
    let calls = 0;
    server.use(
      http.get("/api/v1/webhooks", () => {
        calls += 1;
        return HttpResponse.json([WEBHOOK]);
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => useWebhooks(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([WEBHOOK]);
    expect(calls).toBe(1);
  });

  it("register posts the body as given, returns the answer with the key, and refetches the list", async () => {
    let posted: unknown = null;
    let listCalls = 0;
    server.use(
      http.get("/api/v1/webhooks", () => {
        listCalls += 1;
        return HttpResponse.json([WEBHOOK]);
      }),
      http.post("/api/v1/webhooks", async ({ request }) => {
        posted = await request.json();
        return HttpResponse.json({ ...WEBHOOK, secret: SECRET }, { status: 201 });
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => ({ list: useWebhooks(), reg: useRegisterWebhook() }), { wrapper });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    expect(listCalls).toBe(1);

    let answer: { secret: string } | undefined;
    await act(async () => {
      answer = await result.current.reg.register({
        target_url: WEBHOOK.target_url,
        event_types: ["reservation.created"],
      });
    });
    expect(answer?.secret).toBe(SECRET);
    expect(posted).toEqual({ target_url: WEBHOOK.target_url, event_types: ["reservation.created"] });
    await waitFor(() => expect(listCalls).toBe(2));
    expect(result.current.reg.isPending).toBe(false);
  });

  it("register keeps the signing key out of the query client entirely (INTEG-UI-8)", async () => {
    server.use(
      http.get("/api/v1/webhooks", () => HttpResponse.json([WEBHOOK])),
      http.post("/api/v1/webhooks", () => HttpResponse.json({ ...WEBHOOK, secret: SECRET }, { status: 201 })),
    );
    const { client, wrapper } = setup();
    const { result } = renderHook(() => ({ list: useWebhooks(), reg: useRegisterWebhook() }), { wrapper });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.reg.register({ target_url: "https://x", event_types: ["reservation.created"] });
    });
    expect(cacheText(client)).not.toContain(SECRET);
    expect(client.getMutationCache().getAll()).toHaveLength(0);
  });

  it("register reports pending while the request is in flight, and clears it on a refusal", async () => {
    let release: () => void = () => {};
    server.use(
      http.post("/api/v1/webhooks", async () => {
        await new Promise<void>((resolve) => {
          release = resolve;
        });
        return HttpResponse.json({ detail: "target_url must resolve to a public address" }, { status: 422 });
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => useRegisterWebhook(), { wrapper });
    let done: Promise<unknown> = Promise.resolve();
    act(() => {
      done = result.current.register({ target_url: "https://x", event_types: ["reservation.created"] }).catch(
        (err: unknown) => err,
      );
    });
    await waitFor(() => expect(result.current.isPending).toBe(true));
    let caught: unknown = null;
    await act(async () => {
      release();
      caught = await done;
    });
    expect((caught as { response?: { status?: number } }).response?.status).toBe(422);
    expect(result.current.isPending).toBe(false);
  });

  it.each([true, false])("setting active to %s sends exactly {is_active} and refetches the list", async (isActive) => {
    let patched: unknown = null;
    let path = "";
    let listCalls = 0;
    server.use(
      http.get("/api/v1/webhooks", () => {
        listCalls += 1;
        return HttpResponse.json([WEBHOOK]);
      }),
      http.patch("/api/v1/webhooks/:id", async ({ request, params }) => {
        path = String(params.id);
        patched = await request.json();
        return HttpResponse.json({ ...WEBHOOK, is_active: isActive });
      }),
    );
    const { wrapper } = setup();
    const { result } = renderHook(() => ({ list: useWebhooks(), set: useSetWebhookActive() }), { wrapper });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.set.mutateAsync({ id: WEBHOOK.id, isActive });
    });
    expect(path).toBe(WEBHOOK.id);
    expect(patched).toEqual({ is_active: isActive });
    await waitFor(() => expect(listCalls).toBe(2));
  });

  it("delete sends DELETE /v1/webhooks/{id}, drops that webhook's deliveries, and refetches the list", async () => {
    let deleted = "";
    let listCalls = 0;
    let deliveryCalls = 0;
    server.use(
      http.get("/api/v1/webhooks", () => {
        listCalls += 1;
        return HttpResponse.json([WEBHOOK]);
      }),
      http.get("/api/v1/webhooks/:id/deliveries", () => {
        deliveryCalls += 1;
        return HttpResponse.json([DELIVERY]);
      }),
      http.delete("/api/v1/webhooks/:id", ({ params }) => {
        deleted = String(params.id);
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const { client, wrapper } = setup();
    // The ledger was read while its dialog was open, then the dialog closed.
    const ledger = renderHook(() => useWebhookDeliveries(WEBHOOK.id), { wrapper });
    await waitFor(() => expect(ledger.result.current.isSuccess).toBe(true));
    ledger.unmount();
    expect(deliveryCalls).toBe(1);
    const { result } = renderHook(() => ({ list: useWebhooks(), del: useDeleteWebhook() }), { wrapper });
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    await act(async () => {
      await result.current.del.mutateAsync(WEBHOOK.id);
    });
    expect(deleted).toBe(WEBHOOK.id);
    await waitFor(() => expect(listCalls).toBe(2));
    // The deleted webhook's ledger is dropped from the cache, not asked for again.
    await act(flushPending);
    expect(deliveryCalls).toBe(1);
    expect(client.getQueryCache().find({ queryKey: ["webhooks", WEBHOOK.id, "deliveries"] })).toBe(undefined);
  });

  it("deliveries reads the newest rows with the route's default limit, and nothing without an id", async () => {
    const seen: string[] = [];
    server.use(
      http.get("/api/v1/webhooks/:id/deliveries", ({ request }) => {
        seen.push(request.url);
        return HttpResponse.json([DELIVERY]);
      }),
    );
    const { wrapper } = setup();
    const idle = renderHook(() => useWebhookDeliveries(null), { wrapper });
    await act(flushPending);
    expect(idle.result.current.fetchStatus).toBe("idle");
    expect(seen).toEqual([]);

    const { result } = renderHook(() => useWebhookDeliveries(WEBHOOK.id), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual([DELIVERY]);
    expect(seen).toHaveLength(1);
    const url = new URL(seen[0]);
    expect(url.pathname).toBe(`/api/v1/webhooks/${WEBHOOK.id}/deliveries`);
    expect(url.searchParams.get("limit")).toBe(String(DELIVERIES_LIMIT));
    expect(DELIVERIES_LIMIT).toBe(100);
  });
});
