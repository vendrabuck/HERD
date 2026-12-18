import { describe, expect, it } from "vitest";
import { revealAfterAdd } from "@/lib/canvasReveal";

const SIZE = { width: 160, height: 110 };
const CANVAS = { width: 800, height: 600 };
// At zoom 2 with the origin at the screen's top-left, the visible flow box is
// x 0 to 400 and y 0 to 300.
const ZOOMED = { x: 0, y: 0, zoom: 2 };

describe("revealAfterAdd", () => {
  it("fits the whole drawing while the user has not chosen a view, wherever the node landed", () => {
    expect(revealAfterAdd({ x: 10, y: 10 }, SIZE, ZOOMED, CANVAS, false)).toEqual({ kind: "fit" });
    expect(revealAfterAdd({ x: 5000, y: -900 }, SIZE, ZOOMED, CANVAS, false)).toEqual({ kind: "fit" });
  });

  it("leaves a chosen view alone when the node is wholly inside it, edges included", () => {
    expect(revealAfterAdd({ x: 0, y: 0 }, SIZE, ZOOMED, CANVAS, true)).toEqual({ kind: "none" });
    expect(revealAfterAdd({ x: 240, y: 190 }, SIZE, ZOOMED, CANVAS, true)).toEqual({ kind: "none" });
  });

  it.each([
    ["above", { x: 100, y: -1 }],
    ["left", { x: -1, y: 100 }],
    ["right", { x: 241, y: 100 }],
    ["below", { x: 100, y: 191 }],
    ["far off", { x: 3000, y: 3000 }],
  ])("centres a chosen view on a node that sticks out %s, keeping the zoom", (_side, at) => {
    expect(revealAfterAdd(at, SIZE, ZOOMED, CANVAS, true)).toEqual({
      kind: "centre",
      at: { x: at.x + 80, y: at.y + 55 },
    });
  });

  it("reads the viewport's pan and zoom: a view panned to x 1000 at zoom 0.5 sees flow x 2000 to 3600", () => {
    const panned = { x: -1000, y: 0, zoom: 0.5 };
    expect(revealAfterAdd({ x: 2000, y: 0 }, SIZE, panned, CANVAS, true)).toEqual({ kind: "none" });
    expect(revealAfterAdd({ x: 3440, y: 0 }, SIZE, panned, CANVAS, true)).toEqual({ kind: "none" });
    expect(revealAfterAdd({ x: 3441, y: 0 }, SIZE, panned, CANVAS, true).kind).toBe("centre");
    expect(revealAfterAdd({ x: 1999, y: 0 }, SIZE, panned, CANVAS, true).kind).toBe("centre");
  });
});
