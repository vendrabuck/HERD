import { http, HttpResponse } from "msw";
import { renderHook, waitFor, act } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";

const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({
  default: { success: toastSuccess, error: toastError },
}));

import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { server } from "../mocks/server";
import {
  useTopology,
  usePaginatedTopologies,
  useCreateTopology,
  useUpdateTopology,
  useDeleteTopology,
  useCloneTopology,
} from "@/api/topologies";
import { toastText } from "../toastText";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const TOPO = {
  id: "t1",
  name: "spine-leaf",
  description: null,
  topology_type: "PHYSICAL",
  canvas_data: null,
  revision: 1,
  version_number: 1,
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
};

// A Save as the editor sends it.
const SAVE = { id: "t1", canvas_data: { nodes: [], edges: [] }, expected_revision: 1 };

describe("topologies api hooks", () => {
  it("useTopology is disabled without an id", () => {
    const { result } = renderHook(() => useTopology(undefined), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");
  });

  it("usePaginatedTopologies returns total", async () => {
    server.use(
      http.get("/api/cabling/topologies", () =>
        HttpResponse.json({ items: [TOPO], total: 7, skip: 0, limit: 50 }),
      ),
    );
    const { result } = renderHook(() => usePaginatedTopologies(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.total).toBe(7);
  });

  it("useTopology fetches by id", async () => {
    server.use(
      http.get("/api/cabling/topologies/t1", () => HttpResponse.json(TOPO)),
    );
    const { result } = renderHook(() => useTopology("t1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.id).toBe("t1");
  });

  it("useCreateTopology POSTs the body", async () => {
    let captured: unknown = null;
    server.use(
      http.post("/api/cabling/topologies", async ({ request }) => {
        captured = await request.json();
        return HttpResponse.json(TOPO);
      }),
    );
    const { result } = renderHook(() => useCreateTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({
        name: "spine-leaf",
      });
    });
    expect((captured as { name: string }).name).toBe("spine-leaf");
  });

  it("useUpdateTopology PUTs by id without the id in the body path arg", async () => {
    let captured: unknown = null;
    let capturedUrl = "";
    server.use(
      http.put("/api/cabling/topologies/t1", async ({ request }) => {
        capturedUrl = request.url;
        captured = await request.json();
        return HttpResponse.json(TOPO);
      }),
    );
    const { result } = renderHook(() => useUpdateTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({
        ...SAVE,
        description: "now with rationale",
      });
    });
    expect(capturedUrl).toMatch(/\/topologies\/t1$/);
    expect((captured as { id?: string }).id).toBeUndefined();
    expect((captured as { description: string }).description).toBe(
      "now with rationale",
    );
  });

  // Issue #1887 (TOPO-UI-37): a taken Save's answer goes into the topology's
  // cached entry before the Save settles, unless the caller no longer adopts
  // it; the topologies are read again either way, and adoptsAnswer is not sent.
  it.each([
    ["absent", undefined, true],
    ["answering true", () => true, true],
    ["answering false", () => false, false],
  ])(
    "useUpdateTopology with adoptsAnswer %s writes the answer into the cache only when adopted",
    async (_name, adoptsAnswer, written) => {
      const CACHED = { ...TOPO, revision: 7, name: "restored" };
      const ANSWER = { ...TOPO, revision: 5, name: "saved" };
      let body: Record<string, unknown> | null = null;
      server.use(
        http.put("/api/cabling/topologies/t1", async ({ request }) => {
          body = (await request.json()) as Record<string, unknown>;
          return HttpResponse.json(ANSWER);
        }),
      );
      const client = createQueryClient({
        defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
      });
      client.setQueryData(["topologies", "t1"], CACHED);
      client.setQueryData(["topologies", "paginated", 0, 50, null], { items: [], total: 0 });
      const { result } = renderHook(() => useUpdateTopology(), {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      });
      let settledWith: unknown = null;
      await act(async () => {
        const saved = result.current.mutateAsync({
          id: "t1",
          canvas_data: { nodes: [], edges: [] },
          expected_revision: 3,
          ...(adoptsAnswer ? { adoptsAnswer } : {}),
        });
        settledWith = await saved;
        // Read when the Save settles, before any read again could land.
        expect(client.getQueryData(["topologies", "t1"])).toEqual(written ? ANSWER : CACHED);
      });
      expect(settledWith).toEqual(ANSWER);
      expect(body).toEqual({ canvas_data: { nodes: [], edges: [] }, expected_revision: 3 });
      expect(client.getQueryState(["topologies", "paginated", 0, 50, null])?.isInvalidated).toBe(true);
    },
  );

  it("useDeleteTopology DELETEs by id", async () => {
    let capturedUrl = "";
    server.use(
      http.delete("/api/cabling/topologies/t1", ({ request }) => {
        capturedUrl = request.url;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const { result } = renderHook(() => useDeleteTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync("t1");
    });
    expect(capturedUrl).toMatch(/\/topologies\/t1$/);
  });
});

describe("topology mutation error toasts (#135)", () => {
  beforeEach(() => {
    toastSuccess.mockClear();
    toastError.mockClear();
  });

  it("useUpdateTopology toasts the server detail on a failed save", async () => {
    server.use(
      http.put("/api/cabling/topologies/t1", () =>
        HttpResponse.json({ detail: "stale version conflict" }, { status: 409 }),
      ),
    );
    const { result } = renderHook(() => useUpdateTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync(SAVE).catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith("stale version conflict");
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  const REFUSALS: Array<[string, number, object, unknown[]]> = [
    ["the edit lock's sentence", 409, { message: "in use by another user", reservations: [] }, ["in use by another user", { className: BREAK_ANYWHERE_CLASS }]],
    [
      "the edit lock's sentence and the reservations it names",
      409,
      { message: "in use", reservations: [{ status: "ACTIVE", purpose: "Core soak", owner_name: "alice", id: "0123456789" }, { status: "PENDING" }] },
      ["in use: \u2068Core soak\u2069 (\u2068alice\u2069), ACTIVE; another user's reservation, PENDING", { className: BREAK_ANYWHERE_CLASS }],
    ],
    ["the reservations of a lock with no sentence", 409, { reservations: [{ status: "ACTIVE" }] }, ["Failed to save topology: another user's reservation, ACTIVE", { className: BREAK_ANYWHERE_CLASS }]],
    ["the sentence of a 428 revision_required", 428, { error: "revision_required", message: "send expected_revision" }, ["send expected_revision"]],
    ["the sentence of a topology_changed with no revision to overwrite", 409, { error: "topology_changed", message: "changed" }, ["changed"]],
  ];
  it.each(REFUSALS)("useUpdateTopology toasts %s (issues #1865, #2344)", async (_name, status, detail, shown) => {
    server.use(http.put("/api/cabling/topologies/t1", () => HttpResponse.json({ detail }, { status })));
    const { result } = renderHook(() => useUpdateTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync(SAVE).catch(() => {});
    });
    expect(toastError.mock.calls).toEqual([shown]);
  });

  it("useUpdateTopology falls back to a generic message for a refusal with no text", async () => {
    server.use(http.put("/api/cabling/topologies/t1", () => HttpResponse.json({}, { status: 403 })));
    const { result } = renderHook(() => useUpdateTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync(SAVE).catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError.mock.calls).toEqual([["Failed to save topology"]]);
  });

  it("useCreateTopology toasts on failure", async () => {
    server.use(
      http.post("/api/cabling/topologies", () =>
        HttpResponse.json({ detail: "name already exists" }, { status: 409 }),
      ),
    );
    const { result } = renderHook(() => useCreateTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ name: "dup" }).catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith("name already exists");
  });

  it("useDeleteTopology toasts on failure", async () => {
    server.use(
      http.delete("/api/cabling/topologies/t1", () =>
        HttpResponse.json({}, { status: 403 }),
      ),
    );
    const { result } = renderHook(() => useDeleteTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync("t1").catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith("Failed to delete topology");
  });

  it("useDeleteTopology toasts the in-use reason for the structured 409 (#977)", async () => {
    server.use(
      http.delete("/api/cabling/topologies/t1", () =>
        HttpResponse.json(
          { detail: { error: "topology_in_use", reservation_ids: ["r-1", "r-2"] } },
          { status: 409 },
        ),
      ),
    );
    const { result } = renderHook(() => useDeleteTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync("t1").catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith(
      "Topology not deleted. In use by 2 reservations. Cancel them or wait for them to end, then delete again.",
    );
  });

  it("useDeleteTopology toasts the plain-string 503 detail (#977)", async () => {
    server.use(
      http.delete("/api/cabling/topologies/t1", () =>
        HttpResponse.json({ detail: "Could not verify topology is not in use" }, { status: 503 }),
      ),
    );
    const { result } = renderHook(() => useDeleteTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync("t1").catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError).toHaveBeenCalledWith("Could not verify topology is not in use");
  });

  it("useCloneTopology toasts on failure", async () => {
    server.use(
      http.post("/api/cabling/topologies/t1/clone", () =>
        HttpResponse.json({}, { status: 500 }),
      ),
    );
    const { result } = renderHook(() => useCloneTopology(), { wrapper });
    await act(async () => {
      await result.current.mutateAsync({ id: "t1", name: "copy" }).catch(() => {});
    });
    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(toastError.mock.calls.map(([m]) => toastText(m))).toContain(
        "No usable answer came back, so the copy may have been created. Check the Topologies page before trying again.",
      );
  });
});
