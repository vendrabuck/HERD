import { http, HttpResponse } from "msw";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import { useAIStatus } from "@/api/ai";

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
