import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { CanvasData } from "@/types/topology.types";

// TOPO-UIFORK-19: how one page load numbers the canvases it sends to a reservation's fork.

type Module = typeof import("@/lib/forkWriteOrder");

function canvasAt(x: number, more: object = {}): CanvasData {
  return {
    nodes: [{ id: "n-1", type: "deviceNode", position: { x, y: 0 }, data: { label: "a" }, ...more }],
    edges: [{ id: "e-1", source: "n-1", target: "n-1", data: { layer: "L2" } }],
    selectedEdgeLayer: "L2",
  } as unknown as CanvasData;
}

/** The module as a page that just loaded has it. */
async function load(): Promise<Module> {
  vi.resetModules();
  return import("@/lib/forkWriteOrder");
}

describe("nextForkWriteOrder", () => {
  let page: Module;
  beforeEach(async () => {
    page = await load();
  });
  afterEach(() => vi.unstubAllGlobals());
  const number = (canvas: CanvasData | null, reservation = "r-1") =>
    page.nextForkWriteOrder(reservation, canvas)!.number;

  it("starts at 1, which is the lowest number the server takes", () => {
    expect(number(canvasAt(0))).toBe(1);
  });

  it("gives the same canvas the same number, however often it is sent", () => {
    expect([number(canvasAt(0)), number(canvasAt(0)), number(canvasAt(0))]).toEqual([1, 1, 1]);
  });

  it("does not count what is no edit: a selection, and the path answers the page stores on a line", () => {
    const first = number(canvasAt(0));
    expect(number(canvasAt(0, { selected: true, measured: { width: 9 } }))).toBe(first);
    const answered = canvasAt(0);
    answered.edges[0].data = { layer: "L2", pathValid: true, pathHopCount: 2 } as never;
    expect(number(answered)).toBe(first);
  });

  it("counts the edge layer chosen for the next line, which a draft stores too", () => {
    const first = number(canvasAt(0));
    expect(number({ ...canvasAt(0), selectedEdgeLayer: "L1" })).toBe(first + 1);
  });

  it("counts a line moved to another side of its device", () => {
    const first = number(canvasAt(0));
    const moved = canvasAt(0);
    moved.edges[0].sourceHandle = "right";
    expect(number(moved)).toBe(first + 1);
  });

  it("raises it for every canvas that differs from the last one, an earlier one sent again included", () => {
    expect([0, 5, 0].map((x) => number(canvasAt(x)))).toEqual([1, 2, 3]);
  });

  it("raises it for every restore and for the canvas after one, also when that was sent before", () => {
    const kinds = [canvasAt(0), null, null, canvasAt(0), canvasAt(0)];
    expect(kinds.map((canvas) => number(canvas))).toEqual([1, 2, 3, 4, 4]);
  });

  it("counts for each reservation alone, under one session id", () => {
    const orders = ["r-1", "r-1", "r-2"].map((id, i) => page.nextForkWriteOrder(id, canvasAt(i))!);
    expect(orders.map((o) => o.number)).toEqual([1, 2, 1]);
    expect(new Set(orders.map((o) => o.session_id)).size).toBe(1);
  });

  it("is another session after a reload", async () => {
    const before = page.nextForkWriteOrder("r-1", canvasAt(0))!;
    page = await load();
    const after = page.nextForkWriteOrder("r-1", canvasAt(0))!;
    expect(after.number).toBe(1);
    expect(after.session_id).not.toBe(before.session_id);
  });

  it("names no session in a browser that offers no random id, rather than one the server refuses", async () => {
    vi.stubGlobal("crypto", {});
    page = await load();
    expect(page.nextForkWriteOrder("r-1", canvasAt(0))).toBeUndefined();
  });
});

describe("isForkCanvasSuperseded", () => {
  const failure = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

  it("is that 409 and nothing else", async () => {
    const { isForkCanvasSuperseded } = await load();
    const detail = { error: "fork_canvas_superseded", message: "m" };
    expect(isForkCanvasSuperseded(failure(409, detail))).toBe(true);
    expect(isForkCanvasSuperseded(failure(503, detail))).toBe(false);
    expect(isForkCanvasSuperseded(failure(409, { error: "fork_write_expired" }))).toBe(false);
    expect(isForkCanvasSuperseded(failure(409, "fork_canvas_superseded"))).toBe(false);
    expect(isForkCanvasSuperseded(new Error("network"))).toBe(false);
  });
});
