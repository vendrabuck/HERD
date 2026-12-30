import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import type { InternalAxiosRequestConfig } from "axios";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import apiClient from "@/api/client";
import { useAICommit, useAIGenerate, useAIStatus } from "@/api/ai";
import type { AICommitRequest } from "@/types/ai.types";
import { LONGEST_WRITE_LIMIT_MS, WRITE_LIMIT_MS } from "@/api/boundWrites";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe("useAIStatus", () => {
  it("returns enabled=true when the API reports the key is set", async () => {
    server.use(
      http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
    );

    const { result } = renderHook(() => useAIStatus(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ enabled: true });
  });

  it("returns enabled=false when the API reports the key is blank", async () => {
    server.use(
      http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    );

    const { result } = renderHook(() => useAIStatus(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual({ enabled: false });
  });
});

// Issue #2220: a commit that ends in an error may have booked a reservation or left a
// topology, and its message sends the person to the Reservations page.
describe("useAICommit", () => {
  const COMMITTED = { topology_id: "t", reservation_id: "r", config_results: [] };

  // Issue #2358: a commit may take minutes, and the page must not be the first to stop.
  it("waits for a commit longer than for any other write", async () => {
    const sent: InternalAxiosRequestConfig[] = [];
    const limits: unknown[] = [];
    const timers = vi.spyOn(globalThis, "setTimeout");
    const watch = apiClient.interceptors.request.use((config) => {
      sent.push(config);
      return config;
    });
    try {
      server.use(http.post("/api/ai/commit", () => HttpResponse.json(COMMITTED)));
      const { result } = renderHook(() => useAICommit(), { wrapper });
      await act(() => result.current.mutateAsync({} as AICommitRequest));
      limits.push(...timers.mock.calls.map(([, ms]) => ms).filter((ms) => (ms ?? 0) >= WRITE_LIMIT_MS));
    } finally {
      timers.mockRestore();
      apiClient.interceptors.request.eject(watch);
    }
    expect(sent.map(({ url, timeout }) => ({ url, timeout }))).toEqual([{ url: "/ai/commit", timeout: 0 }]);
    expect(limits).toContain(LONGEST_WRITE_LIMIT_MS);
    expect(limits).not.toContain(WRITE_LIMIT_MS);
  });

  it.each([
    ["succeeds", () => HttpResponse.json(COMMITTED)],
    ["fails", () => HttpResponse.json({ detail: "The reservation was booked, but" }, { status: 502 })],
    ["gets no answer", () => HttpResponse.error()],
  ])("reads the topology and reservation lists again after a commit that %s", async (_how, answer) => {
    server.use(http.post("/api/ai/commit", answer));
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const lists = [["topologies", "paginated"], ["reservations", "list"]];
    const other = ["devices"];
    for (const key of [...lists, other]) client.setQueryData(key, []);
    const { result } = renderHook(() => useAICommit(), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    });
    await act(async () => {
      await result.current.mutateAsync({} as AICommitRequest).catch(() => undefined);
    });
    for (const key of lists) expect(client.getQueryState(key)?.isInvalidated).toBe(true);
    expect(client.getQueryState(other)?.isInvalidated).toBe(false);
  });
});

// Issue #1948: the service refuses one time alone (AI-GEN-1), so the client never
// sends one: a request with one time sends neither and is planned without a window.
describe("useAIGenerate window fields", () => {
  const ANSWER = {
    purpose: "p",
    devices: [],
    edges: [],
    elements: [],
    notes: "",
    file_summaries: [],
    window: null,
  };

  async function sentFor(times: { start_time?: string; end_time?: string }): Promise<FormData> {
    let sent: FormData | null = null;
    server.use(
      http.post("/api/ai/generate", async ({ request }) => {
        sent = await request.formData();
        return HttpResponse.json(ANSWER);
      }),
    );
    const { result } = renderHook(() => useAIGenerate(), { wrapper });
    await result.current.mutateAsync({ prompt: "go", ...times });
    await waitFor(() => expect(sent).not.toBeNull());
    return sent as unknown as FormData;
  }

  it.each([
    ["only a start", { start_time: "2030-05-01T10:00:00.000Z" }],
    ["only an end", { end_time: "2030-05-01T14:00:00.000Z" }],
    ["neither", {}],
  ])("sends no time for %s", async (_name, times) => {
    const body = await sentFor(times);
    expect(body.get("prompt")).toBe("go");
    expect(body.has("start_time")).toBe(false);
    expect(body.has("end_time")).toBe(false);
  });

  it("sends both times when both are given", async () => {
    const body = await sentFor({
      start_time: "2030-05-01T10:00:00.000Z",
      end_time: "2030-05-01T14:00:00.000Z",
    });
    expect(body.get("start_time")).toBe("2030-05-01T10:00:00.000Z");
    expect(body.get("end_time")).toBe("2030-05-01T14:00:00.000Z");
  });
});
