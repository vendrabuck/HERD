import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider, onlineManager } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError, dismiss: vi.fn() } }));

// Identity stub (same pattern as TopologyEditorForkMode.test.tsx): the real
// hydrateCanvasNodes fetches devices from inventory, which these tests don't
// stand up. Stubbed as identity so hydration is observable (call assertions)
// without changing any test's canvas-shape expectations.
const { hydrateCanvasNodesMock } = vi.hoisted(() => ({
  hydrateCanvasNodesMock: vi.fn((data: unknown) => Promise.resolve(data)),
}));
vi.mock("@/api/inventory", () => ({ hydrateCanvasNodes: hydrateCanvasNodesMock }));

import { server } from "../mocks/server";
import { useForkVersionPreview } from "@/hooks/useForkVersionPreview";
import { FORK_RESTORE_TIMEOUT_MS, useReservationFork } from "@/api/reservations";
import { toastText } from "../toastText";
import type { CanvasData } from "@/types/topology.types";
import type { ForkVersionSummary } from "@/types/reservation.types";

// The real setTimeout, captured before any test fakes the timers (issue #1659).
const realSetTimeout = globalThis.setTimeout;

const RES_ID = "res-1";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

function canvasWithNode(id: string, edges: CanvasData["edges"] = []): CanvasData {
  return {
    nodes: [
      {
        id,
        type: "deviceNode",
        position: { x: 0, y: 0 },
        data: { device: { id: `dev-${id}` }, label: id, topologyType: "PHYSICAL" },
      },
    ] as unknown as CanvasData["nodes"],
    edges,
    selectedEdgeLayer: "L1",
  };
}

const V1: ForkVersionSummary = {
  id: "v1",
  fork_id: "f1",
  version_number: 1,
  restored_from_id: null,
  created_at: "2026-08-28T00:00:00Z",
};
const V2: ForkVersionSummary = {
  id: "v2",
  fork_id: "f1",
  version_number: 2,
  restored_from_id: null,
  created_at: "2026-08-28T01:00:00Z",
};

function mockVersionDetail(version: ForkVersionSummary, canvas: CanvasData) {
  server.use(
    http.get(`/api/reservations/${RES_ID}/fork/versions/${version.id}`, () =>
      HttpResponse.json({ ...version, canvas_data: canvas }),
    ),
  );
}

beforeEach(() => {
  hydrateCanvasNodesMock.mockClear();
  toastError.mockClear();
});

describe("useForkVersionPreview", () => {
  it("starts idle and inactive", () => {
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas: vi.fn(),
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );
    expect(result.current.mode).toBe("idle");
    expect(result.current.isActive).toBe(false);
  });

  it("preview loads the fetched version's canvas, ghosted as a preview, hydrated first", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    result.current.startPreview(V1);
    await waitFor(() => expect(result.current.mode).toBe("preview"));
    await waitFor(() => expect(loadCanvas).toHaveBeenCalled());

    // Hydration runs before the canvas ever reaches loadCanvas (issue #622
    // review): a version's canvas_data is server-fetched and can carry thin
    // nodes, exactly like the normal fork/topology load path.
    expect(hydrateCanvasNodesMock).toHaveBeenCalled();
    const hydratedArg = hydrateCanvasNodesMock.mock.calls[0][0] as CanvasData;
    expect(hydratedArg.nodes[0].id).toBe("n1");

    const loaded = loadCanvas.mock.calls[loadCanvas.mock.calls.length - 1][0] as CanvasData;
    expect(loaded.nodes[0].id).toBe("n1");
    expect(loaded.nodes[0].data).toMatchObject({ isPreview: true });
    expect(loaded.nodes[0].data).not.toHaveProperty("isProposal");
    expect(result.current.previewVersion).toEqual(V1);
  });

  it("startPreview flushes the autosave before hijacking the canvas store", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    const loadCanvas = vi.fn();
    const flushAutosave = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas,
          flushAutosave,
        }),
      { wrapper },
    );

    expect(flushAutosave).not.toHaveBeenCalled();
    result.current.startPreview(V1);
    expect(flushAutosave).toHaveBeenCalledTimes(1);
    await waitFor(() => expect(loadCanvas).toHaveBeenCalled());
  });

  it("exit restores the preserved live draft and resets to idle", async () => {
    const live = canvasWithNode("current");
    mockVersionDetail(V1, canvasWithNode("n1"));
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: live,
          liveCanvas: live,
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    result.current.startPreview(V1);
    await waitFor(() => expect(loadCanvas).toHaveBeenCalled());
    loadCanvas.mockClear();

    result.current.exit();
    await waitFor(() => expect(result.current.mode).toBe("idle"));
    expect(loadCanvas).toHaveBeenCalledWith(live);
    expect(result.current.previewVersion).toBeNull();
  });

  // Issue #2228: the canvas on screen holds a proposal's ghosts, the draft does not.
  it("exit puts the canvas on screen back, and a diff against 'current' reads the draft of it", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    const draft = canvasWithNode("n1");
    const live = { ...draft, nodes: [...draft.nodes, ...canvasWithNode("ghost").nodes] };
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: draft,
          liveCanvas: live,
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );
    result.current.startDiff(V1, { kind: "current" });
    await waitFor(() => expect(result.current.diffResult).not.toBeNull());
    expect(result.current.diffResult!.addedNodes).toEqual([]);
    expect(result.current.diffResult!.removedNodes).toEqual([]);
    await waitFor(() => expect(loadCanvas).toHaveBeenCalled());
    loadCanvas.mockClear();
    result.current.exit();
    expect(loadCanvas.mock.calls).toEqual([[live]]);
  });

  it("a restored version that holds a proposal's items loads without them and says so (issue #2228)", async () => {
    const kept = canvasWithNode("n1");
    const ghost = canvasWithNode("ghost").nodes[0];
    mockVersionDetail(V1, { ...kept, nodes: [...kept.nodes, { ...ghost, data: { ...ghost.data, isProposal: true } }] });
    server.use(
      http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () =>
        HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }),
      ),
    );
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: kept,
          liveCanvas: kept,
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );
    await result.current.restoreVersion(V1);
    expect(loadCanvas.mock.calls.map(([c]) => (c as CanvasData).nodes.map((n) => n.id))).toEqual([["n1"]]);
    expect(toastError.mock.calls.map(([m]) => toastText(m))).toEqual([expect.stringContaining("Left off the canvas")]);
  });

  // Issue #2228: device `ghost` is marked in version 1, and the reservation holds it.
  describe("a version with a proposed device the reservation holds", () => {
    const own = canvasWithNode("n1").nodes[0];
    const ghost = canvasWithNode("ghost").nodes[0];
    const drawn = { id: "e", source: "n1", target: "ghost", data: { layer: "L1" } } as CanvasData["edges"][number];
    const ordinary: CanvasData = { nodes: [own, ghost], edges: [drawn], selectedEdgeLayer: "L1" };
    const held = ["dev-n1", "dev-ghost"];

    function renderWith(extra: Partial<Parameters<typeof useForkVersionPreview>[0]>) {
      mockVersionDetail(V1, { ...ordinary, nodes: [own, { ...ghost, data: { ...ghost.data, isProposal: true } }] });
      const restores = vi.fn();
      server.use(
        http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () => {
          restores();
          return HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id });
        }),
      );
      const loadCanvas = vi.fn<(canvas: CanvasData) => void>();
      const view = renderHook(
        () =>
          useForkVersionPreview({
            reservationId: RES_ID,
            currentCanvas: ordinary,
            liveCanvas: ordinary,
            loadCanvas,
            flushAutosave: vi.fn(),
            ...extra,
          }),
        { wrapper },
      );
      return { ...view, loadCanvas, restores };
    }
    const shown = (loadCanvas: ReturnType<typeof vi.fn>) => {
      const canvas = loadCanvas.mock.calls[loadCanvas.mock.calls.length - 1][0] as CanvasData;
      return [canvas.nodes.map((n) => [n.id, !!n.data.isProposal]), canvas.edges.map((e) => e.id)];
    };
    const WHOLE = [[["n1", false], ["ghost", false]], ["e"]];

    it("previews with it, as an ordinary device", async () => {
      const { result, loadCanvas } = renderWith({ heldDeviceIds: held });
      act(() => result.current.startPreview(V1));
      await waitFor(() => expect(loadCanvas).toHaveBeenCalled());
      expect(shown(loadCanvas)).toEqual(WHOLE);
    });

    it("compares as holding it, and shows it", async () => {
      const { result, loadCanvas } = renderWith({ heldDeviceIds: held });
      act(() => result.current.startDiff(V1, { kind: "version", version: V1 }));
      await waitFor(() => expect(loadCanvas).toHaveBeenCalled());
      expect(shown(loadCanvas)).toEqual(WHOLE);
      act(() => result.current.exit());
      act(() => result.current.startDiff(V1, { kind: "current" }));
      await waitFor(() => expect(result.current.diffResult).not.toBeNull());
      expect(result.current.diffResult!.addedNodes).toEqual([]);
      expect(result.current.diffResult!.addedEdges).toEqual([]);
    });

    it("restores with it, by the set read for that restore, and says nothing", async () => {
      const readHeldDeviceIds = vi.fn(() => Promise.resolve(held));
      const { result, loadCanvas } = renderWith({ heldDeviceIds: ["dev-n1"], readHeldDeviceIds });
      await act(() => result.current.restoreVersion(V1));
      expect(readHeldDeviceIds).toHaveBeenCalledTimes(1);
      expect(shown(loadCanvas)).toEqual(WHOLE);
      expect(toastError).not.toHaveBeenCalled();
    });

    it("a restore is not sent when the set cannot be read", async () => {
      const { result, loadCanvas, restores } = renderWith({
        readHeldDeviceIds: () => Promise.reject(new Error("no answer")),
      });
      await act(() => result.current.restoreVersion(V1));
      expect(restores).not.toHaveBeenCalled();
      expect(loadCanvas).not.toHaveBeenCalled();
      expect(toastError).toHaveBeenCalledWith("Failed to restore version");
    });

    it("a restore whose canvas lands after the editor is gone says nothing", async () => {
      let answer = () => {};
      hydrateCanvasNodesMock.mockImplementationOnce(
        (canvas) => new Promise((resolve) => (answer = () => resolve(canvas))),
      );
      const { result, unmount, loadCanvas } = renderWith({});
      const restored = result.current.restoreVersion(V1);
      await waitFor(() => expect(hydrateCanvasNodesMock).toHaveBeenCalled());
      unmount();
      answer();
      await restored;
      expect(loadCanvas).toHaveBeenCalledTimes(1);
      expect(toastError).not.toHaveBeenCalled();
    });
  });

  it("diff against 'current' computes the diff from the captured live draft", async () => {
    const live = canvasWithNode("n1", [
      {
        id: "e1",
        source: "n1",
        target: "n1",
        type: "layerEdge",
        data: { layer: "L1", source_port_name: "eth1", target_port_name: "eth2" },
      } as unknown as CanvasData["edges"][number],
    ]);
    mockVersionDetail(V1, canvasWithNode("n1")); // no edges: v1 had none
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: live,
          liveCanvas: live,
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    result.current.startDiff(V1, { kind: "current" });
    await waitFor(() => expect(result.current.diffResult).not.toBeNull());
    expect(result.current.diffResult!.addedEdges).toHaveLength(1);
    expect(result.current.diffCompareLabel).toBe("current draft");
  });

  // Issue #1653: the version's canvas comes off the server as stored (a switch
  // saved with no `type`), the current draft is the loaded one (the load typed
  // it `deviceNode`). The same routes on both must not list as changed.
  it("diff against 'current' lists no routing change for a stored untyped switch and its loaded, typed twin", async () => {
    const route = { destination: "10.0.0.0/24", interface: "eth1", next_hop: null, virtual_router: null };
    const typed = canvasWithNode("sw");
    const swData = { ...(typed.nodes[0].data as object), l3: { routes: [route] } };
    const live: CanvasData = { ...typed, nodes: [{ ...typed.nodes[0], data: swData }] as CanvasData["nodes"] };
    const { type: _type, ...untypedNode } = live.nodes[0];
    mockVersionDetail(V1, { ...live, nodes: [untypedNode] as CanvasData["nodes"] });
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: live,
          liveCanvas: live,
          loadCanvas: vi.fn(),
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    result.current.startDiff(V1, { kind: "current" });
    await waitFor(() => expect(result.current.diffResult).not.toBeNull());
    expect(result.current.diffResult!.routingChangedNodes).toEqual([]);
    expect(result.current.diffResult!.addedNodes).toEqual([]);
    expect(result.current.diffResult!.removedNodes).toEqual([]);
  });

  it("diff between two versions computes added/removed independent of the live draft", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    mockVersionDetail(V2, canvasWithNode("n2"));
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    result.current.startDiff(V1, { kind: "version", version: V2 });
    await waitFor(() => expect(result.current.diffResult).not.toBeNull());
    expect(result.current.diffResult!.addedNodes.map((n) => n.id)).toEqual(["n2"]);
    expect(result.current.diffResult!.removedNodes.map((n) => n.id)).toEqual(["n1"]);
    expect(result.current.diffCompareLabel).toBe("v2");
  });

  it("restoreVersion fetches the version's canvas, calls restore, then loads the restored (hydrated) canvas", async () => {
    const restoredCanvas = canvasWithNode("n1");
    mockVersionDetail(V1, restoredCanvas);
    let restoreCalled = false;
    server.use(
      http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () => {
        restoreCalled = true;
        // Contract (revised 2026-08-28): restore appends no version; it only
        // echoes back which version was restored.
        return HttpResponse.json({
          id: "f1",
          valid: true,
          invalid_edges: [],
          draft_restored_from_id: V1.id,
        });
      }),
    );
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    await result.current.restoreVersion(V1);

    expect(restoreCalled).toBe(true);
    expect(toastSuccess).toHaveBeenCalled();
    // Hydration runs before the restored canvas reaches loadCanvas (issue
    // #622 review), the same as the preview path.
    expect(hydrateCanvasNodesMock).toHaveBeenCalled();
    const hydrateCalls = hydrateCanvasNodesMock.mock.calls;
    const hydratedArg = hydrateCalls[hydrateCalls.length - 1][0] as CanvasData;
    expect(hydratedArg.nodes[0].id).toBe("n1");

    const loaded = loadCanvas.mock.calls[loadCanvas.mock.calls.length - 1][0] as CanvasData;
    expect(loaded.nodes[0].id).toBe("n1");
    await waitFor(() => expect(result.current.mode).toBe("idle"));
  });

  it("a restore keeps the view and reads as restoring until its canvas lands, then ends both in one render (issue #2241)", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    server.use(
      http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () =>
        HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }),
      ),
    );
    const own = canvasWithNode("current");
    const seen: string[] = [];
    const landed = vi.fn();
    const onDraftReplaced = vi.fn();
    const { result } = renderHook(
      () => {
        const preview = useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: own,
          liveCanvas: own,
          loadCanvas: landed,
          flushAutosave: vi.fn(),
          onDraftReplaced,
        });
        seen.push(`${preview.mode} ${preview.isRestoring}`);
        return preview;
      },
      { wrapper },
    );
    expect(result.current.keptDraft).toBeNull();
    act(() => result.current.startPreview(V1));
    await waitFor(() => expect(landed).toHaveBeenCalledTimes(1));
    expect(result.current.keptDraft).toEqual(own);

    let answerInventory!: (canvas: unknown) => void;
    hydrateCanvasNodesMock.mockImplementationOnce(() => new Promise((resolve) => (answerInventory = resolve)));
    let restored!: Promise<unknown>;
    act(() => {
      restored = result.current.restoreVersion(V1);
    });
    expect(result.current.isRestoring).toBe(true);
    await waitFor(() => expect(hydrateCanvasNodesMock).toHaveBeenCalledTimes(2));
    expect(onDraftReplaced).toHaveBeenCalledTimes(1);
    expect(result.current).toMatchObject({ mode: "preview", isRestoring: true, keptDraft: own });

    await act(async () => {
      answerInventory(canvasWithNode("n1"));
      await restored;
    });
    expect(result.current).toMatchObject({ mode: "idle", isRestoring: false, keptDraft: null });
    expect(new Set(seen)).toEqual(new Set(["idle false", "preview false", "preview true"]));
  });

  it("restoreVersion with a null canvas_data ends on an empty canvas, never the stale preserved draft", async () => {
    const live = canvasWithNode("current");
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, () =>
        HttpResponse.json({ ...V1, canvas_data: null }),
      ),
      http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () =>
        HttpResponse.json({
          id: "f1",
          valid: true,
          invalid_edges: [],
          draft_restored_from_id: V1.id,
        }),
      ),
    );
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: live,
          liveCanvas: live,
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    // Issue #1142: restore from INSIDE a preview, the only state in which a
    // live draft is preserved. Restoring from idle preserves nothing, so a
    // restore that wrongly routed through exit() (which reloads the preserved
    // draft) would look identical there.
    result.current.startPreview(V1);
    await waitFor(() => expect(result.current.mode).toBe("preview"));
    await waitFor(() => expect(result.current.previewLoading).toBe(false));
    // A null canvas_data previews nothing onto the store; clear any call so
    // the assertions below see only what the restore loaded.
    loadCanvas.mockClear();

    await result.current.restoreVersion(V1);

    // loadCanvas's LAST call must be the empty restored canvas, not the
    // preserved live draft: a null canvas_data must still replace the stale
    // draft rather than leaving it on screen, and no call in between may
    // flash the live draft back either.
    const lastCall = loadCanvas.mock.calls[loadCanvas.mock.calls.length - 1][0] as CanvasData;
    expect(lastCall).toEqual({ nodes: [], edges: [] });
    expect(loadCanvas.mock.calls.every((call) => call[0] !== live)).toBe(true);
    await waitFor(() => expect(result.current.mode).toBe("idle"));
  });

  it("a failed preview fetch exits back to idle and shows an error toast", async () => {
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, () =>
        HttpResponse.json({ error: "not found" }, { status: 500 }),
      ),
    );
    const live = canvasWithNode("current");
    const loadCanvas = vi.fn();
    const { result } = renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: live,
          liveCanvas: live,
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );

    result.current.startPreview(V1);
    await waitFor(() => expect(toastError).toHaveBeenCalled());
    expect(toastError).toHaveBeenCalledTimes(1);
    expect(toastError).toHaveBeenCalledWith("Could not load that version");
    // The toast and the exit run in one effect; the render that shows idle
    // comes after it.
    await waitFor(() => expect(result.current.mode).toBe("idle"));
    expect(result.current.previewVersion).toBeNull();
  });
});

// Issue #1659: the fork history's preview, diff, and restore put their canvas
// on screen through the same hydration as every other load, so an inventory
// batch that never answers holds each of them only until the hydration bound.
// These run the real hydrateCanvasNodes.
describe("useForkVersionPreview when the inventory batch never answers (issue #1659)", () => {
  type LoadCanvas = ReturnType<typeof vi.fn<(canvas: CanvasData) => void>>;
  let batchRequests = 0;

  async function realHydration() {
    const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
    hydrateCanvasNodesMock.mockImplementation(actual.hydrateCanvasNodes as (data: unknown) => Promise<unknown>);
    batchRequests = 0;
    server.use(
      http.post("/api/inventory/devices/batch", () => {
        batchRequests += 1;
        return new Promise<never>(() => {});
      }),
    );
    return actual.HYDRATION_TIMEOUT_MS;
  }

  // Only setTimeout and clearTimeout are faked, and the clock moves only when
  // the test moves it, so nothing but the bound can end the wait.
  async function flushUntil(done: () => boolean) {
    for (let i = 0; i < 500 && !done(); i++) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
        await new Promise((resolve) => realSetTimeout(resolve, 0));
      });
    }
    expect(done()).toBe(true);
  }

  function renderPreview(loadCanvas: LoadCanvas) {
    return renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );
  }

  const loadedIds = (loadCanvas: LoadCanvas) =>
    loadCanvas.mock.calls.map(([canvas]) => (canvas as CanvasData).nodes.map((n) => n.id));

  async function holdsUntilTheBound(bound: number, loadCanvas: LoadCanvas, expected: string[]) {
    await flushUntil(() => batchRequests === 1);
    await act(() => vi.advanceTimersByTimeAsync(bound - 1));
    expect(loadedIds(loadCanvas)).not.toContainEqual(expected);
    await act(() => vi.advanceTimersByTimeAsync(1));
    await flushUntil(() => loadedIds(loadCanvas).some((ids) => ids.join() === expected.join()));
    // The stored data: the batch counted as failed.
    const loaded = loadCanvas.mock.calls[loadCanvas.mock.calls.length - 1][0] as CanvasData;
    expect(loaded.nodes[0].data).toMatchObject({ device: { id: `dev-${expected[0]}` }, label: expected[0] });
  }

  it("a preview lands at the bound with the version's stored data", async () => {
    const bound = await realHydration();
    mockVersionDetail(V1, canvasWithNode("n1"));
    const loadCanvas = vi.fn<(canvas: CanvasData) => void>();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const { result } = renderPreview(loadCanvas);
      act(() => result.current.startPreview(V1));
      await holdsUntilTheBound(bound, loadCanvas, ["n1"]);
      expect(result.current.mode).toBe("preview");
    } finally {
      vi.useRealTimers();
      hydrateCanvasNodesMock.mockImplementation((data: unknown) => Promise.resolve(data));
    }
  });

  it("a diff lands at the bound with the compared version's stored data", async () => {
    const bound = await realHydration();
    mockVersionDetail(V1, canvasWithNode("n1"));
    mockVersionDetail(V2, canvasWithNode("n2"));
    const loadCanvas = vi.fn<(canvas: CanvasData) => void>();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const { result } = renderPreview(loadCanvas);
      act(() => result.current.startDiff(V1, { kind: "version", version: V2 }));
      await flushUntil(() => batchRequests === 1);
      await act(() => vi.advanceTimersByTimeAsync(bound - 1));
      expect(loadCanvas).not.toHaveBeenCalled();
      await act(() => vi.advanceTimersByTimeAsync(1));
      await flushUntil(() => loadCanvas.mock.calls.length > 0);
      const loaded = loadCanvas.mock.calls[0][0] as CanvasData;
      expect(loaded.nodes.map((n) => n.id)).toContain("n2");
      expect(result.current.mode).toBe("diff");
    } finally {
      vi.useRealTimers();
      hydrateCanvasNodesMock.mockImplementation((data: unknown) => Promise.resolve(data));
    }
  });

  it("a restore loads the restored canvas at the bound and settles", async () => {
    const bound = await realHydration();
    mockVersionDetail(V1, canvasWithNode("n1"));
    server.use(
      http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () =>
        HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }),
      ),
    );
    const loadCanvas = vi.fn<(canvas: CanvasData) => void>();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const { result } = renderPreview(loadCanvas);
      const settled = vi.fn();
      void result.current.restoreVersion(V1).then(settled);
      await holdsUntilTheBound(bound, loadCanvas, ["n1"]);
      await flushUntil(() => settled.mock.calls.length === 1);
    } finally {
      vi.useRealTimers();
      hydrateCanvasNodesMock.mockImplementation((data: unknown) => Promise.resolve(data));
    }
  });
});

// TOPO-UIFORK-6: ForkHistoryPanel confirms a Restore and does not wait for
// it, so a failed restore is shown by the hook and never passed on: the
// promise always fulfils, which is what keeps it from being reported as an
// unhandled rejection.
describe("useForkVersionPreview restore that fails", () => {
  type LoadCanvas = (canvas: CanvasData) => void;

  function renderPreview(loadCanvas: LoadCanvas) {
    return renderHook(
      () =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas,
          flushAutosave: vi.fn(),
        }),
      { wrapper },
    );
  }

  let restores = 0;
  beforeEach(() => {
    toastSuccess.mockClear();
    restores = 0;
  });

  function answerRestore(answer: () => Response) {
    server.use(
      http.post(`/api/reservations/${RES_ID}/fork/versions/${V1.id}/restore`, () => {
        restores += 1;
        return answer();
      }),
    );
  }

  it.each([
    ["refused with a 404", () => HttpResponse.json({ detail: "Version not found" }, { status: 404 }), "Version not found"],
    ["answered with a 500", () => new HttpResponse("Internal Server Error", { status: 500 }), "Failed to restore version"],
    ["lost to a network error", () => HttpResponse.error(), "Failed to restore version"],
  ])(
    "a version fetch %s shows the failure once, sends no restore, changes nothing, and fulfils",
    async (_case, fetchAnswer, text) => {
      server.use(http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, fetchAnswer));
      answerRestore(() => HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }));
      const loadCanvas = vi.fn<LoadCanvas>();
      const { result } = renderPreview(loadCanvas);

      await expect(result.current.restoreVersion(V1)).resolves.toBe("not restored");

      expect(toastError.mock.calls).toEqual([[text]]);
      expect(toastSuccess).not.toHaveBeenCalled();
      expect(restores).toBe(0);
      expect(loadCanvas).not.toHaveBeenCalled();
      expect(result.current.mode).toBe("idle");
    },
  );

  const LOST =
    "No usable answer came back, so the draft may have been replaced with the restored version. Reload the page before editing to see the stored draft.";

  // The route's rule is REFUSES_WITH_4XX_ONLY (issue #1782): it answers 503
  // for a cabling 5xx or a lost cabling answer, either of which may follow a
  // restore cabling made, so a 503 says the draft may have been replaced.
  it.each([
    [
      "refused while the reservation is not ACTIVE (409)",
      () => HttpResponse.json({ detail: { error: "reservation_not_active" } }, { status: 409 }),
      { text: "Failed to restore version", untilDismissed: false },
    ],
    [
      "refused with a text of its own",
      () => HttpResponse.json({ detail: "Fork not found" }, { status: 404 }),
      { text: "Fork not found", untilDismissed: false },
    ],
    [
      "answered 503, which may follow a restore",
      () => HttpResponse.json({ detail: "Cabling service is unavailable" }, { status: 503 }),
      { text: LOST, untilDismissed: true },
    ],
    ["answered 500", () => new HttpResponse("Internal Server Error", { status: 500 }), { text: LOST, untilDismissed: true }],
    ["answered a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 }), { text: LOST, untilDismissed: true }],
    ["lost to a network error", () => HttpResponse.error(), { text: LOST, untilDismissed: true }],
  ])("a restore %s shows the failure once, keeps the preview on screen, and fulfils", async (_case, answer, shown) => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    answerRestore(answer);
    const loadCanvas = vi.fn<LoadCanvas>();
    const { result } = renderPreview(loadCanvas);
    act(() => result.current.startPreview(V1));
    await waitFor(() => expect(loadCanvas).toHaveBeenCalledTimes(1));

    await act(async () => {
      await expect(result.current.restoreVersion(V1)).resolves.toBe(shown.untilDismissed ? "unknown" : "not restored");
    });

    expect(restores).toBe(1);
    expect(
      toastError.mock.calls.map(([message, options]) => ({
        text: toastText(message),
        untilDismissed: JSON.stringify(options) === JSON.stringify({ duration: Infinity }),
      })),
    ).toEqual([shown]);
    expect(toastSuccess).not.toHaveBeenCalled();
    // Only the preview's own load: the restore loaded nothing and left the view.
    expect(loadCanvas).toHaveBeenCalledTimes(1);
    expect(result.current.mode).toBe("preview");
    expect(result.current.previewVersion).toEqual(V1);
  });

  it.each([
    ["refused (409)", () => HttpResponse.json({ detail: "Fork is archived" }, { status: 409 }), "not restored"],
    ["lost to a network error", () => HttpResponse.error(), "unknown"],
  ])(
    "a restore %s reads the fork again, and the failure shows while that read is still held (issue #1782)",
    async (_case, answer, outcome) => {
      let forkReads = 0;
      let release: () => void = () => {};
      let holding = false;
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      server.use(
        http.get(`/api/reservations/${RES_ID}/fork`, async () => {
          forkReads += 1;
          if (holding) await held;
          return HttpResponse.json({ id: "f1", status: "ACTIVE", versions: [V1], draft_restored_from_id: null });
        }),
      );
      mockVersionDetail(V1, canvasWithNode("n1"));
      answerRestore(answer);
      const { result } = renderHook(
        () => ({
          preview: useForkVersionPreview({
            reservationId: RES_ID,
            currentCanvas: canvasWithNode("current"),
            liveCanvas: canvasWithNode("current"),
            loadCanvas: vi.fn(),
            flushAutosave: vi.fn(),
          }),
          fork: useReservationFork(RES_ID),
        }),
        { wrapper },
      );
      await waitFor(() => expect(result.current.fork.isSuccess).toBe(true));
      holding = true;
      try {
        await act(async () => {
          await expect(result.current.preview.restoreVersion(V1)).resolves.toBe(outcome);
        });
        expect(toastError).toHaveBeenCalledTimes(1);
        await waitFor(() => expect(forkReads).toBe(2));
        expect(result.current.fork.isFetching).toBe(true);
      } finally {
        release();
      }
    },
  );

  it("a read of the held devices that never answers ends at the bound, with no restore sent (issue #2241)", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    answerRestore(() => HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }));
    const readHeldDeviceIds = vi.fn(() => new Promise<readonly string[]>(() => {}));
    const loadCanvas = vi.fn<LoadCanvas>();
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    try {
      const { result } = renderHook(
        () =>
          useForkVersionPreview({
            reservationId: RES_ID,
            currentCanvas: canvasWithNode("current"),
            liveCanvas: canvasWithNode("current"),
            loadCanvas,
            readHeldDeviceIds,
            flushAutosave: vi.fn(),
          }),
        { wrapper },
      );
      const settled = vi.fn();
      act(() => void result.current.restoreVersion(V1).then(settled));
      for (let i = 0; i < 500 && readHeldDeviceIds.mock.calls.length === 0; i++) {
        await act(async () => {
          await vi.advanceTimersByTimeAsync(0);
          await new Promise((resolve) => realSetTimeout(resolve, 0));
        });
      }
      await act(() => vi.advanceTimersByTimeAsync(FORK_RESTORE_TIMEOUT_MS - 1));
      expect(result.current.isRestoring).toBe(true);
      await act(() => vi.advanceTimersByTimeAsync(1));
      expect(settled).toHaveBeenCalledTimes(1);
      expect(result.current).toMatchObject({ isRestoring: false, unsettledRestore: null });
      expect(toastError.mock.calls.map(([message]) => toastText(message))).toEqual([
        "v1 was not restored, because the server did not answer in time. Your canvas is unchanged. You can try the restore again.",
      ]);
      expect(restores).toBe(0);
      expect(loadCanvas).not.toHaveBeenCalled();
    } finally {
      vi.useRealTimers();
    }
  });

  // Sent, it would fail with no answer, which reads as a restore that may be stored.
  it.each(["and the version is read", "and the version cannot be read"])(
    "a restore while the browser is offline, %s, is never sent and says so (issue #2241)",
    async (how) => {
      if (how.endsWith("cannot be read")) {
        server.use(
          http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, () => HttpResponse.error()),
        );
      } else mockVersionDetail(V1, canvasWithNode("n1"));
      answerRestore(() => HttpResponse.error());
      const { result } = renderPreview(vi.fn<LoadCanvas>());
      onlineManager.setOnline(false);
      try {
        await act(async () => {
          await expect(result.current.restoreVersion(V1)).resolves.toBe("not restored");
        });
      } finally {
        onlineManager.setOnline(true);
      }
      expect(result.current).toMatchObject({ isRestoring: false, unsettledRestore: null });
      expect(toastError.mock.calls.map(([message]) => toastText(message))).toEqual([
        "v1 was not restored, because the browser is offline. Your canvas is unchanged. You can try the restore again once you are back online.",
      ]);
      expect(toastError.mock.calls[0][1]).toMatchObject({ duration: Infinity });
      expect(restores).toBe(0);
    },
  );

  it("sends no restore while a Commit is out, whoever asks (issue #2289)", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    answerRestore(() => HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }));
    const flushAutosave = vi.fn();
    const { result, rerender } = renderHook(
      ({ isCommitting }) =>
        useForkVersionPreview({
          reservationId: RES_ID,
          currentCanvas: canvasWithNode("current"),
          liveCanvas: canvasWithNode("current"),
          loadCanvas: vi.fn(),
          isCommitting,
          flushAutosave,
        }),
      { wrapper, initialProps: { isCommitting: true } },
    );
    await act(() => result.current.restoreVersion(V1));
    expect(restores).toBe(0);
    expect(flushAutosave).not.toHaveBeenCalled();
    expect(result.current.isRestoring).toBe(false);
    rerender({ isCommitting: false });
    await act(() => result.current.restoreVersion(V1));
    expect(restores).toBe(1);
  });

  // The restore reads the version the preview already holds and never
  // refetches it: a failed refetch would put the preview's own query in error,
  // which exits the preview with a second toast.
  it("a restore of the version on preview uses the canvas the preview holds and fetches nothing", async () => {
    mockVersionDetail(V1, canvasWithNode("n1"));
    let fetches = 0;
    // The restore's success refetches the fork's queries afterwards; what
    // counts is that no fetch of the version came before the restore.
    let fetchesBeforeRestore: number | null = null;
    answerRestore(() => {
      fetchesBeforeRestore = fetches;
      return HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id });
    });
    const loadCanvas = vi.fn<LoadCanvas>();
    const { result } = renderPreview(loadCanvas);
    act(() => result.current.startPreview(V1));
    await waitFor(() => expect(loadCanvas).toHaveBeenCalledTimes(1));
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, () => {
        fetches += 1;
        return HttpResponse.json({ detail: "Version not found" }, { status: 404 });
      }),
    );

    await act(async () => {
      await expect(result.current.restoreVersion(V1)).resolves.toBe("restored");
    });

    expect(fetchesBeforeRestore).toBe(0);
    expect(restores).toBe(1);
    expect(toastError).not.toHaveBeenCalled();
    expect(result.current.mode).toBe("idle");
    const loaded = loadCanvas.mock.calls[loadCanvas.mock.calls.length - 1][0] as CanvasData;
    expect(loaded.nodes.map((n) => [n.id, (n.data as { isPreview?: boolean }).isPreview])).toEqual([["n1", undefined]]);
  });

  it("a version fetch that fails while another version is on preview shows one toast and keeps that preview", async () => {
    mockVersionDetail(V2, canvasWithNode("n2"));
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, () =>
        HttpResponse.json({ detail: "Version not found" }, { status: 404 }),
      ),
    );
    answerRestore(() => HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }));
    const loadCanvas = vi.fn<LoadCanvas>();
    const { result } = renderPreview(loadCanvas);
    act(() => result.current.startPreview(V2));
    await waitFor(() => expect(loadCanvas).toHaveBeenCalledTimes(1));

    await act(async () => {
      await expect(result.current.restoreVersion(V1)).resolves.toBe("not restored");
    });

    await waitFor(() => expect(toastError.mock.calls).toEqual([["Version not found"]]));
    expect(restores).toBe(0);
    expect(loadCanvas).toHaveBeenCalledTimes(1);
    expect(result.current.mode).toBe("preview");
    expect(result.current.previewVersion).toEqual(V2);
  });

  it("a restore clicked while the preview's fetch of that version is out sends its own fetch: its failure is one toast, and the preview still lands", async () => {
    // The first request for the version (the preview's) waits for release
    // and then answers the canvas; any later one (the restore's) is refused.
    let release: () => void = () => {};
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    let fetches = 0;
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork/versions/${V1.id}`, async () => {
        fetches += 1;
        if (fetches > 1) return HttpResponse.json({ detail: "Version not found" }, { status: 404 });
        await held;
        return HttpResponse.json({ ...V1, canvas_data: canvasWithNode("n1") });
      }),
    );
    answerRestore(() => HttpResponse.json({ id: "f1", valid: true, invalid_edges: [], draft_restored_from_id: V1.id }));
    const loadCanvas = vi.fn<LoadCanvas>();
    const { result } = renderPreview(loadCanvas);
    act(() => result.current.startPreview(V1));
    await waitFor(() => expect(fetches).toBe(1));

    await act(async () => {
      await expect(result.current.restoreVersion(V1)).resolves.toBe("not restored");
    });
    expect(fetches).toBe(2);
    expect(toastError.mock.calls).toEqual([["Version not found"]]);
    expect(restores).toBe(0);

    await act(async () => {
      release();
    });
    await waitFor(() => expect(loadCanvas).toHaveBeenCalledTimes(1));
    expect(toastError.mock.calls).toEqual([["Version not found"]]);
    expect(result.current.mode).toBe("preview");
    expect(result.current.previewVersion).toEqual(V1);
  });
});
