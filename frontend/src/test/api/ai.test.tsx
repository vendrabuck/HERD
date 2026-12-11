import { http, HttpResponse } from "msw";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import { useAIGenerate, useAIStatus } from "@/api/ai";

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
