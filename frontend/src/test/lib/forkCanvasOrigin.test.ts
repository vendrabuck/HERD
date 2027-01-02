import { afterEach, describe, expect, it, vi } from "vitest";
import { forkCanvasOpened, forkCanvasOrigin, forkVersionSeen } from "@/lib/forkCanvasOrigin";

// What the page says a canvas was made from (TOPO-UIFORK-20). That each write carries it is
// in TopologyEditorForkNewerVersion.test.tsx.

const id = () => crypto.randomUUID();
afterEach(() => vi.unstubAllGlobals());

describe("forkCanvasOrigin", () => {
  it("is nothing for a fork no editor opened, and seeing a version does not open it", () => {
    const fork = id();
    forkVersionSeen(fork, 4);
    expect(forkCanvasOrigin(fork)).toBeUndefined();
    expect(forkCanvasOrigin(fork, 4)).toBeUndefined();
  });

  it("goes up with each version the person has in view, and never down", () => {
    const fork = id();
    forkCanvasOpened(fork, 3);
    const opened = forkCanvasOrigin(fork)!;
    expect(opened).toEqual({ version: 3, canvas_id: expect.any(String) });
    forkVersionSeen(fork, 1);
    expect(forkCanvasOrigin(fork)).toEqual(opened);
    forkVersionSeen(fork, 5);
    expect(forkCanvasOrigin(fork)).toEqual({ ...opened, version: 5 });
  });

  it("names the version the person chose to replace for that one Commit alone", () => {
    const fork = id();
    forkCanvasOpened(fork, 1);
    const own = forkCanvasOrigin(fork)!;
    expect(forkCanvasOrigin(fork, 7)).toEqual({ ...own, version: 7 });
    expect(forkCanvasOrigin(fork)).toEqual(own);
  });

  it("gives a canvas that is opened again an id of its own, and may name an older version", () => {
    const fork = id();
    forkCanvasOpened(fork, 3);
    const first = forkCanvasOrigin(fork)!;
    forkCanvasOpened(fork, 2);
    const second = forkCanvasOrigin(fork)!;
    expect(second.version).toBe(2);
    expect(second.canvas_id).not.toBe(first.canvas_id);
  });

  it("is kept for each fork on its own", () => {
    const [one, other] = [id(), id()];
    forkCanvasOpened(one, 1);
    forkCanvasOpened(other, 2);
    forkVersionSeen(other, 9);
    expect(forkCanvasOrigin(one)!.version).toBe(1);
  });

  it("names the version alone in a browser that makes no random id", () => {
    vi.stubGlobal("crypto", {});
    forkCanvasOpened("plain", 2);
    expect(JSON.parse(JSON.stringify(forkCanvasOrigin("plain")))).toEqual({ version: 2 });
  });
});
