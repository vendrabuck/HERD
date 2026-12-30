import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect, vi } from "vitest";

import { server } from "../mocks/server";
import {
  deleteDeviceErrorMessage,
  useBulkDeleteDevices,
  useDeleteDevice,
  useDevice,
  useUpdateDevice,
  usePaginatedDevices,
  useAllDeviceNames,
  useAllDevices,
  useDevicesByIds,
  fetchDevicesByIds,
  hydrateCanvasNodes,
  HYDRATION_TIMEOUT_MS,
} from "@/api/inventory";
import apiClient, { REFRESH_TIMEOUT_MS } from "@/api/client";
import { useDeviceConnections } from "@/api/connections";
import { useAuthStore } from "@/stores/authStore";
import type { CanvasData, DeviceNodeData } from "@/types/topology.types";

// The real setTimeout, captured before any test fakes the timers (issue #1659).
const realSetTimeout = globalThis.setTimeout;

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

const device = (overrides: Record<string, unknown> = {}) => ({
  id: "dev-1",
  name: "dev-1",
  template_id: "tpl-1",
  template_name: "Alpha",
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
  field_data: {},
  ...overrides,
});

describe("inventory api hooks", () => {
  it("useDevice is disabled without an id", () => {
    const { result } = renderHook(() => useDevice(undefined), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");
  });

  it("useDevice fetches by id", async () => {
    server.use(
      http.get("/api/inventory/devices/dev-1", () => HttpResponse.json(device())),
    );
    const { result } = renderHook(() => useDevice("dev-1"), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.id).toBe("dev-1");
  });

  it("useAllDevices forwards the status filter too", async () => {
    let capturedUrl = "";
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        capturedUrl = request.url;
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 });
      }),
    );
    const { result } = renderHook(
      () => useAllDevices({ template_id: "tpl-1", status: "AVAILABLE", dut_only: true, search: "foo" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(capturedUrl).toMatch(/template_id=tpl-1/);
    expect(capturedUrl).toMatch(/status=AVAILABLE/);
    expect(capturedUrl).toMatch(/dut_only=true/);
    expect(capturedUrl).toMatch(/search=foo/);
  });

  it("usePaginatedDevices returns the raw paginated shape", async () => {
    server.use(
      http.get("/api/inventory/devices", () =>
        HttpResponse.json({ items: [device()], total: 1, skip: 0, limit: 25 }),
      ),
    );
    const { result } = renderHook(() => usePaginatedDevices(undefined, 0, 25), {
      wrapper,
    });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.total).toBe(1);
    expect(result.current.data?.items).toHaveLength(1);
  });

  it("useAllDeviceNames stops paging on a short page", async () => {
    let calls = 0;
    server.use(
      http.get("/api/inventory/devices", () => {
        calls += 1;
        // First page is short so paging halts after one fetch.
        return HttpResponse.json({
          items: [device({ id: "a", name: "aa" }), device({ id: "b", name: "bb" })],
          total: 2,
          skip: 0,
          limit: 500,
        });
      }),
    );
    const { result } = renderHook(() => useAllDeviceNames(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(calls).toBe(1);
    expect(result.current.data?.get("a")).toBe("aa");
    expect(result.current.data?.get("b")).toBe("bb");
  });

  // Issue #703: a full page with total > items.length means more rows exist,
  // so the walker must issue a second request at skip=500 and return all of
  // them rather than silently stopping at the server's page cap.
  it("useAllDevices walks past a full page when total exceeds the page", async () => {
    const requests: Array<{ skip: string | null; limit: string | null }> = [];
    const page0 = Array.from({ length: 500 }, (_, i) => device({ id: `d${i}`, name: `n${i}` }));
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        const url = new URL(request.url);
        const skip = url.searchParams.get("skip");
        requests.push({ skip, limit: url.searchParams.get("limit") });
        const items = skip === "500" ? [device({ id: "d500", name: "oldest" })] : page0;
        return HttpResponse.json({ items, total: 501, skip: Number(skip), limit: 500 });
      }),
    );
    const { result } = renderHook(() => useAllDevices(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(requests).toEqual([
      { skip: "0", limit: "500" },
      { skip: "500", limit: "500" },
    ]);
    expect(result.current.data).toHaveLength(501);
    expect(result.current.data?.[500].name).toBe("oldest");
  });

  it("useAllDevices forwards server-side filters on every page", async () => {
    const urls: string[] = [];
    server.use(
      http.get("/api/inventory/devices", ({ request }) => {
        urls.push(request.url);
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 });
      }),
    );
    const { result } = renderHook(
      () => useAllDevices({ template_id: "tpl-1", topology_type: "CLOUD", dut_only: true, search: "foo" }),
      { wrapper },
    );
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(urls).toHaveLength(1);
    expect(urls[0]).toMatch(/template_id=tpl-1/);
    expect(urls[0]).toMatch(/topology_type=CLOUD/);
    expect(urls[0]).toMatch(/dut_only=true/);
    expect(urls[0]).toMatch(/search=foo/);
    expect(result.current.data).toEqual([]);
  });

  it("useDevicesByIds is disabled with no ids and issues no request", () => {
    const { result } = renderHook(() => useDevicesByIds([]), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");
    expect(result.current.data).toBeUndefined();
  });

  it("useDevicesByIds resolves the requested ids through the batch endpoint", async () => {
    const bodies = mockBatch([device({ id: "x", name: "xx" }), device({ id: "y", name: "yy" })]);
    const { result } = renderHook(() => useDevicesByIds(["y", "x", "y"]), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    // Duplicates collapse before the request goes out.
    expect(bodies).toEqual([["y", "x"]]);
    expect(result.current.data?.map((d) => d.name)).toEqual(["xx", "yy"]);
  });
});

describe("fetchDevicesByIds", () => {
  it.each([[{}], [{ items: null }], [{ items: {} }], [[]], ["text"]])(
    "an answer that holds no list (%j) is a failed read, never \"no such device\"",
    async (answer) => {
      server.use(http.post("/api/inventory/devices/batch", () => HttpResponse.json(answer)));
      await expect(fetchDevicesByIds(["dev-1"])).rejects.toThrow();
    },
  );

  it("chunks past the 500-id server cap into multiple batch requests", async () => {
    const ids = Array.from({ length: 501 }, (_, i) => `dev-${i}`);
    const bodies: string[][] = [];
    server.use(
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        const body = (await request.json()) as { device_ids: string[] };
        bodies.push(body.device_ids);
        return HttpResponse.json({ items: body.device_ids.map((id) => device({ id, name: id })) });
      }),
    );
    const devices = await fetchDevicesByIds(ids);
    expect(bodies.map((b) => b.length)).toEqual([500, 1]);
    expect(bodies[1]).toEqual(["dev-500"]);
    expect(devices).toHaveLength(501);
  });

  it("rejects when any chunk fails rather than returning a partial set", async () => {
    let n = 0;
    server.use(
      http.post("/api/inventory/devices/batch", async ({ request }) => {
        const body = (await request.json()) as { device_ids: string[] };
        n += 1;
        if (n === 2) return new HttpResponse(null, { status: 500 });
        return HttpResponse.json({ items: body.device_ids.map((id) => device({ id, name: id })) });
      }),
    );
    const ids = Array.from({ length: 501 }, (_, i) => `dev-${i}`);
    await expect(fetchDevicesByIds(ids)).rejects.toThrow();
  });

  it("returns an empty list for no ids without a request", async () => {
    const bodies = mockBatch([]);
    await expect(fetchDevicesByIds([])).resolves.toEqual([]);
    expect(bodies).toEqual([]);
  });

  it("passes the caller's signal to every chunk's request, so aborting it aborts them all (issue #1659)", async () => {
    let requests = 0;
    server.use(
      http.post("/api/inventory/devices/batch", () => {
        requests += 1;
        return new Promise<never>(() => {});
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    try {
      const controller = new AbortController();
      const ids = Array.from({ length: 501 }, (_, i) => `dev-${i}`);
      const pending = fetchDevicesByIds(ids, controller.signal);
      await waitFor(() => expect(requests).toBe(2));
      const signals = post.mock.calls.map((call) => (call[2] as { signal: AbortSignal }).signal);
      expect(signals).toEqual([controller.signal, controller.signal]);
      controller.abort();
      // axios gives up on the requests themselves: a cancel, not an answer.
      await expect(pending).rejects.toMatchObject({ code: "ERR_CANCELED" });
    } finally {
      post.mockRestore();
    }
  });

  it("without a signal sends the request exactly as before, with no request config", async () => {
    const bodies = mockBatch([device({ id: "dev-1" })]);
    const post = vi.spyOn(apiClient, "post");
    try {
      await fetchDevicesByIds(["dev-1"]);
      expect(post).toHaveBeenCalledWith("/inventory/devices/batch", { device_ids: ["dev-1"] }, undefined);
      expect(bodies).toEqual([["dev-1"]]);
    } finally {
      post.mockRestore();
    }
  });
});

// Build a canvas with thin nodes ({ device: { id } }), mirroring an old seeded
// or stale persisted topology, to exercise the load-time hydration.
function canvasWith(nodeDevices: Array<Record<string, unknown> | undefined>): CanvasData {
  return {
    nodes: nodeDevices.map((d, i) => ({
      id: `n${i}`,
      type: "deviceNode",
      position: { x: 0, y: 0 },
      data: (d ? { device: d } : {}) as unknown as DeviceNodeData,
    })),
    edges: [],
  } as CanvasData;
}

// Mock the batch endpoint: returns the given devices as {"items": [...]} and
// records each request's device_ids body so tests can pin call count and payload.
function mockBatch(devices: Array<Record<string, unknown>>, capturedBodies: string[][] = []) {
  server.use(
    http.post("/api/inventory/devices/batch", async ({ request }) => {
      const body = (await request.json()) as { device_ids: string[] };
      capturedBodies.push(body.device_ids);
      return HttpResponse.json({ items: devices });
    }),
  );
  return capturedBodies;
}

describe("hydrateCanvasNodes", () => {
  it("fills thin nodes with the fetched name, topology_type, and label", async () => {
    mockBatch([device({ id: "dev-1", name: "L1-Edge-01", topology_type: "CLOUD" })]);

    const hydrated = await hydrateCanvasNodes(canvasWith([{ id: "dev-1" }]));

    const data = hydrated.nodes[0].data as DeviceNodeData;
    expect(data.device.name).toBe("L1-Edge-01");
    expect(data.device.topology_type).toBe("CLOUD");
    // label/topologyType are refreshed so the node reads correctly on the canvas.
    expect(data.label).toBe("L1-Edge-01");
    expect(data.topologyType).toBe("CLOUD");
  });

  it("issues one batch POST for all nodes, with repeated ids deduped", async () => {
    const bodies = mockBatch([
      device({ id: "dev-1", name: "Shared" }),
      device({ id: "dev-2", name: "Other" }),
    ]);

    const hydrated = await hydrateCanvasNodes(
      canvasWith([{ id: "dev-1" }, { id: "dev-1" }, { id: "dev-2" }]),
    );

    // One request total; its body carries each unique id exactly once.
    expect(bodies).toHaveLength(1);
    expect(bodies[0]).toEqual(["dev-1", "dev-2"]);
    expect((hydrated.nodes[0].data as DeviceNodeData).device.name).toBe("Shared");
    expect((hydrated.nodes[1].data as DeviceNodeData).device.name).toBe("Shared");
    expect((hydrated.nodes[2].data as DeviceNodeData).device.name).toBe("Other");
  });

  it("keeps a node whose device is omitted from the batch (deleted or not visible)", async () => {
    // Server omits "gone" entirely; the whole batch still succeeds.
    mockBatch([]);

    const original = canvasWith([{ id: "gone", name: "stale-name" }]);
    const hydrated = await hydrateCanvasNodes(original);

    // Node is retained with its persisted (stale) data, not dropped or blanked.
    expect(hydrated.nodes).toHaveLength(1);
    const data = hydrated.nodes[0].data as DeviceNodeData;
    expect((data.device as unknown as Record<string, unknown>).id).toBe("gone");
    expect((data.device as unknown as Record<string, unknown>).name).toBe("stale-name");
  });

  it("leaves empty (missing-device) nodes untouched and does not fetch", async () => {
    const bodies = mockBatch([device()]);

    const hydrated = await hydrateCanvasNodes(canvasWith([undefined]));

    expect(bodies).toHaveLength(0);
    expect(hydrated.nodes[0].data).toEqual({});
  });

  it("leaves a network element with a stray data.device untouched: not typed deviceNode, not fetched (issue #1653)", async () => {
    const bodies = mockBatch([
      device({ id: "dev-1", name: "A device" }),
      device({ id: "dev-stray", name: "Inventory name" }),
    ]);
    const element = {
      id: "el",
      type: "networkElementNode",
      position: { x: 0, y: 0 },
      data: {
        element: { id: "el-1", element_type: "vlan_segment", label: "VLAN 10", attrs: {} },
        device: { id: "dev-stray" },
      },
    };
    // A device node beside it, so the batch runs and hydration reaches the element.
    const original = {
      nodes: [element, ...canvasWith([{ id: "dev-1" }]).nodes],
      edges: [],
    } as unknown as CanvasData;

    const hydrated = await hydrateCanvasNodes(original);

    expect(bodies).toEqual([["dev-1"]]);
    expect(hydrated.nodes[0]).toBe(original.nodes[0]);
    expect(hydrated.nodes[0].type).toBe("networkElementNode");
    expect((hydrated.nodes[1].data as DeviceNodeData).device.name).toBe("A device");
  });

  it("hydrates surviving nodes even when a sibling device is omitted", async () => {
    mockBatch([device({ id: "ok", name: "Alive" })]);

    const hydrated = await hydrateCanvasNodes(canvasWith([{ id: "ok" }, { id: "gone" }]));

    expect((hydrated.nodes[0].data as DeviceNodeData).device.name).toBe("Alive");
    // The omitted node keeps its thin reference (id only), still present.
    expect((hydrated.nodes[1].data as DeviceNodeData).device.name).toBeUndefined();
  });

  it("keeps every node's existing data when the batch request itself fails", async () => {
    server.use(
      http.post("/api/inventory/devices/batch", () => new HttpResponse(null, { status: 500 })),
    );

    const hydrated = await hydrateCanvasNodes(canvasWith([{ id: "dev-1", name: "stale" }]));

    // Never throws; the node survives with its persisted data and renders as
    // a DeviceNode.
    expect(hydrated.nodes).toHaveLength(1);
    const data = hydrated.nodes[0].data as DeviceNodeData;
    expect((data.device as unknown as Record<string, unknown>).name).toBe("stale");
    expect(hydrated.nodes[0].type).toBe("deviceNode");
  });

  // Issue #1658: cabling judges whether a Save changed the canvas without what the
  // load writes (canvas_save_projection, HYDRATED_DEVICE_KEPT_KEYS,
  // LOAD_DERIVED_DEVICE_NODE_KEYS, and LOAD_DERIVED_DEVICE_NODE_DATA_KEYS in
  // services/cabling/app/services/canvas_nodes.py;
  // tests/unit/test_canvas_save_projection_parity.py reads this function's source
  // against them). This pins what hydration writes when it runs, on every branch: a
  // new key written here must be added to cabling's projection too.
  describe("what hydration writes (issue #1658)", () => {
    const changedKeys = (before: Record<string, unknown>, after: Record<string, unknown>) =>
      [...new Set([...Object.keys(before), ...Object.keys(after)])]
        .filter((key) => JSON.stringify(before[key]) !== JSON.stringify(after[key]))
        .sort();

    // A stored type other than deviceNode: the load types the node deviceNode
    // whatever it held, which is why cabling drops a hydrated node's type.
    const storedNode = () => ({
      id: "n0",
      type: "default",
      position: { x: 5, y: 6 },
      extra: "kept",
      data: {
        device: { id: "dev-1", name: "stale", status: "AVAILABLE", role: "generic-switch-1" },
        label: "stale",
        topologyType: "PHYSICAL",
        l3: { routes: [] },
        isProposal: false,
        note: "kept",
      },
    });

    it("hydration writes type on the node and device, label, and topologyType on its data, and nothing else (issue #1658)", async () => {
      const cases = [
        ["answers", ["data", "type"], ["device", "label", "topologyType"]],
        ["omits the device", ["type"], []],
        ["fails", ["type"], []],
      ] as const;
      for (const [mode, nodeKeys, dataKeys] of cases) {
        if (mode === "fails") {
          server.use(http.post("/api/inventory/devices/batch", () => new HttpResponse(null, { status: 500 })));
        } else {
          mockBatch(
            mode === "answers"
              ? [device({ id: "dev-1", name: "fresh", topology_type: "CLOUD", status: "RESERVED" })]
              : [],
          );
        }
        const stored = storedNode();
        const hydrated = await hydrateCanvasNodes({ nodes: [stored], edges: [] } as unknown as CanvasData);
        const node = hydrated.nodes[0] as unknown as Record<string, unknown>;

        expect({ mode, keys: changedKeys(stored, node) }).toEqual({ mode, keys: nodeKeys });
        expect({ mode, keys: changedKeys(stored.data, node.data as Record<string, unknown>) }).toEqual({
          mode,
          keys: dataKeys,
        });
        expect(node.type).toBe("deviceNode");
        if (mode === "answers") {
          // The stored device is replaced whole: its template role is gone.
          expect((node.data as { device: Record<string, unknown> }).device).not.toHaveProperty("role");
        }
      }
    });
  });

  it("sets type 'deviceNode' on a typeless device node so it renders, not as a blank box", async () => {
    mockBatch([device({ id: "dev-1", name: "Repaired" })]);

    // A topology persisted before the seed fix: device-backed node with type null.
    const canvas = {
      nodes: [
        {
          id: "n0",
          type: null,
          position: { x: 0, y: 0 },
          data: { device: { id: "dev-1" } } as unknown as DeviceNodeData,
        },
      ],
      edges: [],
    } as unknown as CanvasData;

    const hydrated = await hydrateCanvasNodes(canvas);

    expect(hydrated.nodes[0].type).toBe("deviceNode");
    expect((hydrated.nodes[0].data as DeviceNodeData).device.name).toBe("Repaired");
  });

  // Issue #1659: nothing else on the path sets a timeout, and every canvas load
  // waits on this batch.
  it("bounds the batch at 15 seconds, the refresh call's bound", () => {
    expect(HYDRATION_TIMEOUT_MS).toBe(15000);
    expect(HYDRATION_TIMEOUT_MS).toBe(REFRESH_TIMEOUT_MS);
  });

  // Only setTimeout and clearTimeout are faked, and the clock moves only when
  // a test moves it: a clock that also followed real time could pass the
  // bound between a step and the assertion after it.
  async function settleWithoutAdvancing(settled: ReturnType<typeof vi.fn>) {
    for (let i = 0; i < 200 && settled.mock.calls.length === 0; i++) {
      await vi.advanceTimersByTimeAsync(0);
      await new Promise((resolve) => realSetTimeout(resolve, 0));
    }
  }

  it("a batch that never answers is aborted at HYDRATION_TIMEOUT_MS and every node keeps its stored data, typed deviceNode", async () => {
    let arrived: () => void = () => {};
    const reached = new Promise<void>((resolve) => {
      arrived = resolve;
    });
    server.use(
      http.post("/api/inventory/devices/batch", () => {
        arrived();
        return new Promise<never>(() => {});
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const stored = {
        nodes: [
          { id: "n0", type: null, position: { x: 0, y: 0 }, data: { device: { id: "dev-1", name: "stale" } } },
        ],
        edges: [],
      } as unknown as CanvasData;
      const settled = vi.fn();
      void hydrateCanvasNodes(stored).then(settled);
      await reached;
      const signal = (post.mock.calls[0][2] as { signal: AbortSignal }).signal;
      await vi.advanceTimersByTimeAsync(HYDRATION_TIMEOUT_MS - 1);
      await settleWithoutAdvancing(settled);
      expect(settled).not.toHaveBeenCalled();
      expect(signal.aborted).toBe(false);

      await vi.advanceTimersByTimeAsync(1);
      expect(signal.aborted).toBe(true);
      await settleWithoutAdvancing(settled);
      expect(settled).toHaveBeenCalledTimes(1);
      const hydrated = settled.mock.calls[0][0] as CanvasData;
      expect(hydrated.nodes).toHaveLength(1);
      expect(hydrated.nodes[0].type).toBe("deviceNode");
      expect(hydrated.nodes[0].data).toEqual({ device: { id: "dev-1", name: "stale" } });
    } finally {
      vi.useRealTimers();
      post.mockRestore();
    }
  });

  it("a batch that answers just before HYDRATION_TIMEOUT_MS hydrates as usual and is not aborted", async () => {
    let answer: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      answer = resolve;
    });
    let arrived: () => void = () => {};
    const reached = new Promise<void>((resolve) => {
      arrived = resolve;
    });
    server.use(
      http.post("/api/inventory/devices/batch", async () => {
        arrived();
        await held;
        return HttpResponse.json({ items: [device({ id: "dev-1", name: "Fresh" })] });
      }),
    );
    const post = vi.spyOn(apiClient, "post");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const settled = vi.fn();
      void hydrateCanvasNodes(canvasWith([{ id: "dev-1", name: "stale" }])).then(settled);
      await reached;
      const signal = (post.mock.calls[0][2] as { signal: AbortSignal }).signal;
      await vi.advanceTimersByTimeAsync(HYDRATION_TIMEOUT_MS - 1);
      expect(settled).not.toHaveBeenCalled();
      answer();
      await settleWithoutAdvancing(settled);
      expect(settled).toHaveBeenCalledTimes(1);
      // The bound passing after the answer changes nothing.
      await vi.advanceTimersByTimeAsync(HYDRATION_TIMEOUT_MS);
      expect(signal.aborted).toBe(false);
      const hydrated = settled.mock.calls[0][0] as CanvasData;
      expect((hydrated.nodes[0].data as DeviceNodeData).device.name).toBe("Fresh");
      expect((hydrated.nodes[0].data as DeviceNodeData).label).toBe("Fresh");
    } finally {
      vi.useRealTimers();
      post.mockRestore();
    }
  });

  // Issue #1659: a batch that gets a 401 waits on the API client's token
  // refresh, which the batch's signal does not reach (the refresh has its own
  // bound, REFRESH_TIMEOUT_MS, counted from when it is sent). The batch
  // answers 401 five seconds before the bound, so without a bound on the wait
  // itself the load would wait until the refresh gives up, ten seconds past it.
  async function untilWithoutAdvancing(done: () => boolean) {
    for (let i = 0; i < 200 && !done(); i++) {
      await vi.advanceTimersByTimeAsync(0);
      await new Promise((resolve) => realSetTimeout(resolve, 0));
    }
    expect(done()).toBe(true);
  }

  async function drainWithoutAdvancing() {
    for (let i = 0; i < 20; i++) {
      await vi.advanceTimersByTimeAsync(0);
      await new Promise((resolve) => realSetTimeout(resolve, 0));
    }
  }

  function staleCanvas(): CanvasData {
    return {
      nodes: [{ id: "n0", type: null, position: { x: 0, y: 0 }, data: { device: { id: "dev-1", name: "stale" } } }],
      edges: [],
    } as unknown as CanvasData;
  }

  // The batch answers 401 when `answer401` is called; the refresh answers
  // with `refreshAnswer` once it settles, or never.
  function batch401ThenRefresh(refreshAnswer: Promise<void> | null) {
    const seen = { batches: 0, refreshes: 0, answer401: () => {} };
    const held = new Promise<void>((resolve) => {
      seen.answer401 = resolve;
    });
    server.use(
      http.post("/api/inventory/devices/batch", async () => {
        seen.batches += 1;
        await held;
        return HttpResponse.json({ detail: "Token expired" }, { status: 401 });
      }),
      http.post("/api/auth/refresh", async () => {
        seen.refreshes += 1;
        if (!refreshAnswer) return new Promise<never>(() => {});
        await refreshAnswer;
        return HttpResponse.json({ access_token: "access-2", refresh_token: "refresh-2" });
      }),
    );
    return seen;
  }

  // Up to the bound, both cases are the same: a 401 at the bound minus five
  // seconds, a refresh in flight, and nothing settled one millisecond before
  // the bound; at the bound the load goes on with the stored data.
  async function settleAtTheBoundWithARefreshInFlight(seen: { batches: number; refreshes: number; answer401: () => void }) {
    const settled = vi.fn();
    void hydrateCanvasNodes(staleCanvas()).then(settled);
    await untilWithoutAdvancing(() => seen.batches === 1);
    await vi.advanceTimersByTimeAsync(HYDRATION_TIMEOUT_MS - 5000);
    seen.answer401();
    await untilWithoutAdvancing(() => seen.refreshes === 1);
    await vi.advanceTimersByTimeAsync(4999);
    await settleWithoutAdvancing(settled);
    expect(settled).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(1);
    await settleWithoutAdvancing(settled);
    expect(settled).toHaveBeenCalledTimes(1);
    const hydrated = settled.mock.calls[0][0] as CanvasData;
    expect(hydrated.nodes).toHaveLength(1);
    expect(hydrated.nodes[0].type).toBe("deviceNode");
    expect(hydrated.nodes[0].data).toEqual({ device: { id: "dev-1", name: "stale" } });
    return settled;
  }

  it("a batch whose 401 waits on a token refresh that never answers settles at HYDRATION_TIMEOUT_MS with the stored data", async () => {
    const seen = batch401ThenRefresh(null);
    useAuthStore.getState().setTokens("access-1", "refresh-1");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const settled = await settleAtTheBoundWithARefreshInFlight(seen);
      // The refresh gives up at its own bound; the batch then fails late, and
      // that changes nothing: no second batch, no second settle, and the
      // tokens are kept (a refresh timeout is not a refusal).
      await vi.advanceTimersByTimeAsync(REFRESH_TIMEOUT_MS);
      await drainWithoutAdvancing();
      expect(seen.batches).toBe(1);
      expect(seen.refreshes).toBe(1);
      expect(settled).toHaveBeenCalledTimes(1);
      expect(useAuthStore.getState().accessToken).toBe("access-1");
    } finally {
      vi.useRealTimers();
      useAuthStore.getState().clearAuth();
    }
  });

  it("a token refresh that answers after HYDRATION_TIMEOUT_MS sends no second batch", async () => {
    let answerRefresh: () => void = () => {};
    const refreshAnswer = new Promise<void>((resolve) => {
      answerRefresh = resolve;
    });
    const seen = batch401ThenRefresh(refreshAnswer);
    useAuthStore.getState().setTokens("access-1", "refresh-1");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const settled = await settleAtTheBoundWithARefreshInFlight(seen);
      await vi.advanceTimersByTimeAsync(1000);
      answerRefresh();
      // The refresh still lands for the rest of the page; the batch's retry,
      // whose signal has fired, is never sent.
      await untilWithoutAdvancing(() => useAuthStore.getState().accessToken === "access-2");
      await drainWithoutAdvancing();
      expect(seen.refreshes).toBe(1);
      expect(seen.batches).toBe(1);
      expect(settled).toHaveBeenCalledTimes(1);
    } finally {
      vi.useRealTimers();
      useAuthStore.getState().clearAuth();
    }
  });

  it("sets type 'deviceNode' even when the device is omitted (typeless stale node)", async () => {
    mockBatch([]);

    const canvas = {
      nodes: [
        {
          id: "n0",
          type: null,
          position: { x: 0, y: 0 },
          data: { device: { id: "gone" } } as unknown as DeviceNodeData,
        },
      ],
      edges: [],
    } as unknown as CanvasData;

    const hydrated = await hydrateCanvasNodes(canvas);

    // Even with no fresh data, the node must render through DeviceNode, not the
    // blank default renderer, so the discriminator is set regardless.
    expect(hydrated.nodes[0].type).toBe("deviceNode");
  });
});

// The tables that say what a port is cabled to take the far device's name from
// the cable (TOPO-CONN-15), kept for the app's 30 seconds under ["connections"].
describe("a change to a device that the cables' names follow (issue #2154)", () => {
  type Act = { mutateAsync: (variables: never) => Promise<unknown> };
  const noContent = () => new HttpResponse(null, { status: 204 });
  const ROWS: [string, () => Act, unknown, "put" | "delete", () => Response, string[]][] = [
    [
      "useUpdateDevice",
      useUpdateDevice as () => Act,
      { id: "far", data: { name: "new-name" } },
      "put",
      () => HttpResponse.json(device({ id: "far", name: "new-name" })),
      ["new-name"],
    ],
    ["useDeleteDevice", useDeleteDevice as () => Act, "far", "delete", noContent, []],
    [
      "useDeleteDevice, its answer lost,",
      useDeleteDevice as () => Act,
      "far",
      "delete",
      () => HttpResponse.error(),
      [],
    ],
    ["useBulkDeleteDevices", useBulkDeleteDevices as () => Act, ["far"], "delete", noContent, []],
  ];

  it.each(ROWS)(
    "%s has the cables read again, so no table keeps the old name",
    async (_name, useAction, variables, method, answer, after) => {
      let names = ["old-name"];
      server.use(
        http.get("/api/cabling/connections", () =>
          HttpResponse.json({
            items: names.map((name) => ({ id: "c1", device_b_id: "far", device_b_name: name })),
            total: names.length,
            skip: 0,
            limit: 500,
          }),
        ),
        http[method]("/api/inventory/devices/far", () => {
          names = after;
          return answer();
        }),
      );
      const client = createQueryClient({
        defaultOptions: { queries: { retry: false, staleTime: 30_000 } },
      });
      const { result } = renderHook(
        () => ({ cables: useDeviceConnections("near"), action: useAction() }),
        {
          wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
          ),
        },
      );
      const shown = () => result.current.cables.data?.map((c) => c.device_b_name);
      await waitFor(() => expect(shown()).toEqual(["old-name"]));
      await act(async () => {
        await result.current.action.mutateAsync(variables as never).catch(() => undefined);
      });
      await waitFor(() => expect(shown()).toEqual(after));
    },
  );
});

describe("deleteDeviceErrorMessage text shapes (issue #1314)", () => {
  const err = (detail: unknown) => ({ response: { status: 409, data: { detail } } });

  it("never returns an empty string: a blank detail falls back", () => {
    expect(deleteDeviceErrorMessage(err(""))).toBe("Failed to delete device");
    expect(deleteDeviceErrorMessage(err("   "))).toBe("Failed to delete device");
  });

  it("passes a string detail through, bounded", () => {
    expect(deleteDeviceErrorMessage(err("Device not found"))).toBe("Device not found");
    expect(deleteDeviceErrorMessage(err("x".repeat(5000)))).toHaveLength(1000);
  });

  it("reads a 422 list as its text and falls back for any other shape", () => {
    expect(deleteDeviceErrorMessage(err([{ loc: ["path", "id"], msg: "bad" }]))).toBe("id: bad");
    expect(deleteDeviceErrorMessage(err({ error: "other" }))).toBe("Failed to delete device");
    expect(deleteDeviceErrorMessage(err(42))).toBe("Failed to delete device");
  });
});
