import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CanvasData } from "@/types/topology.types";

const { hydrateCanvasNodesMock } = vi.hoisted(() => ({
  hydrateCanvasNodesMock: vi.fn(),
}));
vi.mock("@/api/inventory", () => ({ hydrateCanvasNodes: hydrateCanvasNodesMock }));

import { hydrateAndLoadCanvas } from "@/lib/canvasHydration";

const canvas: CanvasData = { nodes: [], edges: [] };

describe("hydrateAndLoadCanvas", () => {
  beforeEach(() => {
    hydrateCanvasNodesMock.mockReset();
  });

  it("loads the hydrated canvas returned by hydrateCanvasNodes, not the original", async () => {
    const hydrated: CanvasData = {
      nodes: [
        {
          id: "n0",
          type: "deviceNode",
          position: { x: 0, y: 0 },
          data: { device: { id: "dev-1" }, label: "dev-1", topologyType: "PHYSICAL" },
        },
      ] as unknown as CanvasData["nodes"],
      edges: [],
    };
    hydrateCanvasNodesMock.mockResolvedValue(hydrated);
    const loadCanvas = vi.fn();

    await hydrateAndLoadCanvas(canvas, loadCanvas);

    expect(hydrateCanvasNodesMock).toHaveBeenCalledWith(canvas);
    expect(loadCanvas).toHaveBeenCalledTimes(1);
    expect(loadCanvas).toHaveBeenCalledWith(hydrated);
  });

  it("falls back to loading the original canvas when hydrateCanvasNodes rejects", async () => {
    hydrateCanvasNodesMock.mockRejectedValue(new Error("boom"));
    const loadCanvas = vi.fn();

    await hydrateAndLoadCanvas(canvas, loadCanvas);

    expect(loadCanvas).toHaveBeenCalledTimes(1);
    expect(loadCanvas).toHaveBeenCalledWith(canvas);
  });

  // Issue #1655: a row saved before the persist path dropped React Flow's view
  // state can hold it; the load drops it on both branches, so nothing opens
  // selected, and keeps every other key.
  const viewed: CanvasData = {
    nodes: [
      {
        id: "n0",
        type: "deviceNode",
        position: { x: 4, y: 8 },
        sourcePosition: "right",
        data: { device: { id: "dev-1" }, label: "dev-1", topologyType: "PHYSICAL" },
        selected: true,
        dragging: false,
        resizing: false,
        measured: { width: 120, height: 60 },
        width: 120,
        height: 60,
      },
    ] as unknown as CanvasData["nodes"],
    edges: [
      {
        id: "e0",
        source: "n0",
        target: "n0",
        sourceHandle: "right",
        type: "layerEdge",
        data: { layer: "L1" },
        selected: true,
        animated: true,
        style: { stroke: "red" },
        zIndex: 3,
      },
    ] as unknown as CanvasData["edges"],
    selectedEdgeLayer: "L3",
  };
  const withoutView: CanvasData = {
    nodes: [
      {
        id: "n0",
        type: "deviceNode",
        position: { x: 4, y: 8 },
        sourcePosition: "right",
        data: { device: { id: "dev-1" }, label: "dev-1", topologyType: "PHYSICAL" },
      },
    ] as unknown as CanvasData["nodes"],
    edges: [
      { id: "e0", source: "n0", target: "n0", sourceHandle: "right", type: "layerEdge", data: { layer: "L1" } },
    ] as unknown as CanvasData["edges"],
    selectedEdgeLayer: "L3",
  };

  it("drops React Flow's view state from the hydrated canvas before loading it (issue #1655)", async () => {
    hydrateCanvasNodesMock.mockResolvedValue(viewed);
    const loadCanvas = vi.fn();

    await hydrateAndLoadCanvas(canvas, loadCanvas);

    expect(loadCanvas).toHaveBeenCalledTimes(1);
    expect(loadCanvas.mock.calls[0][0]).toStrictEqual(withoutView);
  });

  it("drops React Flow's view state on the fallback branch too (issue #1655)", async () => {
    hydrateCanvasNodesMock.mockRejectedValue(new Error("boom"));
    const loadCanvas = vi.fn();

    await hydrateAndLoadCanvas(viewed, loadCanvas);

    expect(loadCanvas.mock.calls[0][0]).toStrictEqual(withoutView);
  });

  // Issue #2228: a row saved while a proposal was under review can hold its items.
  it.each(["hydrated", "rejected"])(
    "leaves a stored proposal's items and every line on them out, and asks inventory for none of them (batch %s)",
    async (batch) => {
      const node = (id: string, isProposal?: boolean) => ({
        id,
        type: "deviceNode",
        position: { x: 0, y: 0 },
        data: { device: { id: `dev-${id}` }, ...(isProposal ? { isProposal } : {}) },
      });
      const stored = {
        nodes: [node("own"), node("ai", true)],
        edges: [
          { id: "drawn", source: "own", target: "ai", data: { layer: "L1" } },
          { id: "loop", source: "own", target: "own", data: { layer: "L1" } },
        ],
        selectedEdgeLayer: "L3",
      } as unknown as CanvasData;
      hydrateCanvasNodesMock.mockImplementation((c: CanvasData) =>
        batch === "hydrated" ? Promise.resolve(c) : Promise.reject(new Error("boom")),
      );
      const loadCanvas = vi.fn();
      await hydrateAndLoadCanvas(stored, loadCanvas);
      const kept = { nodes: [stored.nodes[0]], edges: [stored.edges[1]], selectedEdgeLayer: "L3" };
      expect(hydrateCanvasNodesMock).toHaveBeenCalledWith(kept);
      expect(loadCanvas.mock.calls).toEqual([[kept]]);
    },
  );

  it("loads a marked device the reservation holds as an ordinary one, with the line drawn to it (issue #2228)", async () => {
    const node = (id: string, data = {}) => ({
      id,
      type: "deviceNode",
      position: { x: 0, y: 0 },
      data: { device: { id: `dev-${id}` }, ...data },
    });
    const drawn = { id: "drawn", source: "own", target: "ai", data: { layer: "L1" } };
    const stored = { nodes: [node("own"), node("ai", { isProposal: true })], edges: [drawn] } as unknown as CanvasData;
    hydrateCanvasNodesMock.mockImplementation((c: CanvasData) => Promise.resolve(c));
    const loadCanvas = vi.fn();
    await hydrateAndLoadCanvas(stored, loadCanvas, ["dev-own", "dev-ai"]);
    expect(loadCanvas.mock.calls).toEqual([
      [{ nodes: [node("own"), node("ai", { isProposal: false })], edges: [drawn] }],
    ]);
  });

  it("never throws even when hydration rejects", async () => {
    hydrateCanvasNodesMock.mockRejectedValue(new Error("network down"));

    await expect(hydrateAndLoadCanvas(canvas, vi.fn())).resolves.toBeUndefined();
  });
});
