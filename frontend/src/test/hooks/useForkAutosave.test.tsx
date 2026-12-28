import { act, renderHook } from "@testing-library/react";
import { AxiosError, AxiosHeaders } from "axios";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { CanvasData } from "@/types/topology.types";

const { putForkCanvasMock } = vi.hoisted(() => ({ putForkCanvasMock: vi.fn() }));
vi.mock("@/api/reservations", async (original) => ({
  ...(await original<typeof import("@/api/reservations")>()),
  putForkCanvas: putForkCanvasMock,
}));

import { useForkAutosave } from "@/hooks/useForkAutosave";

const RES_ID = "res-1";

function canvasWith(label: string): CanvasData {
  return {
    nodes: [
      {
        id: "n-1",
        type: "deviceNode",
        position: { x: 0, y: 0 },
        data: { device: { id: "d-1" }, label, topologyType: "PHYSICAL" },
      },
    ] as unknown as CanvasData["nodes"],
    edges: [],
    selectedEdgeLayer: "L2",
  };
}

describe("useForkAutosave", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    putForkCanvasMock.mockReset();
    putForkCanvasMock.mockResolvedValue({ id: "f-1", valid: true, invalid_edges: [] });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("does not autosave the freshly loaded canvas (baseline is not an edit)", async () => {
    const { result } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );
    await vi.advanceTimersByTimeAsync(3000);
    expect(putForkCanvasMock).not.toHaveBeenCalled();
    expect(result.current.status).toBe("idle");
  });

  it("PUTs the draft after the debounce interval elapses following an edit", async () => {
    const { rerender } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );

    rerender({ canvas: canvasWith("edited") });
    // Before the interval elapses, nothing is sent.
    await vi.advanceTimersByTimeAsync(1000);
    expect(putForkCanvasMock).not.toHaveBeenCalled();
    // After it elapses, the latest canvas is PUT once.
    await vi.advanceTimersByTimeAsync(1000);
    expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    expect(putForkCanvasMock).toHaveBeenCalledWith(RES_ID, canvasWith("edited"));
  });

  it("debounces rapid edits into a single PUT of the final canvas", async () => {
    const { rerender } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );

    rerender({ canvas: canvasWith("b") });
    await vi.advanceTimersByTimeAsync(1500);
    rerender({ canvas: canvasWith("c") });
    await vi.advanceTimersByTimeAsync(1500);
    // The first edit's timer was reset by the second edit: no PUT yet.
    expect(putForkCanvasMock).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(600);
    expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    expect(putForkCanvasMock).toHaveBeenCalledWith(RES_ID, canvasWith("c"));
  });

  it("flushes an unsaved draft on unmount (navigate-away)", async () => {
    const { rerender, unmount } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );

    rerender({ canvas: canvasWith("dirty") });
    // Unmount before the debounce timer fires; the flush must still send it.
    unmount();
    expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    expect(putForkCanvasMock).toHaveBeenCalledWith(RES_ID, canvasWith("dirty"));
  });

  it("does not flush on unmount when there is no unsaved edit", () => {
    const { unmount } = renderHook(() =>
      useForkAutosave({ reservationId: RES_ID, canvas: canvasWith("a"), enabled: true, delay: 2000 }),
    );
    unmount();
    expect(putForkCanvasMock).not.toHaveBeenCalled();
  });

  it("stays inert when disabled (read-only fork)", async () => {
    const { rerender } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: false, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );
    rerender({ canvas: canvasWith("edited") });
    await vi.advanceTimersByTimeAsync(3000);
    expect(putForkCanvasMock).not.toHaveBeenCalled();
  });

  // An explicit save names the canvas it carried (issue #2288): an edit made since is
  // unsaved, whether or not a draft of it went out before the save was stored.
  describe("markClean with a canvas other than the one held now", () => {
    async function editedSince() {
      const hook = renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas: canvasWith("committed") } },
      );
      hook.rerender({ canvas: canvasWith("edited") });
      return hook;
    }
    const DRAFT = [RES_ID, canvasWith("edited")];

    it("leaves the current one unsaved: leaving sends it", async () => {
      const { result, unmount } = await editedSince();
      act(() => result.current.markClean(canvasWith("committed")));
      unmount();
      expect(putForkCanvasMock.mock.calls).toEqual([DRAFT]);
    });

    it("leaves the current one unsaved: a flush sends it, and then leaving sends nothing", async () => {
      const { result, unmount } = await editedSince();
      act(() => result.current.markClean(canvasWith("committed")));
      await act(async () => void (await result.current.flush()));
      unmount();
      expect(putForkCanvasMock.mock.calls).toEqual([DRAFT]);
    });

    it("a draft of the edit stored before the save is sent again by the debounce", async () => {
      const { result } = await editedSince();
      await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
      expect(putForkCanvasMock.mock.calls).toEqual([DRAFT]);
      expect(result.current.status).toBe("saved");
      act(() => result.current.markClean(canvasWith("committed")));
      expect(result.current.status).toBe("saving");
      await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
      expect(putForkCanvasMock.mock.calls).toEqual([DRAFT, DRAFT]);
      expect(result.current.status).toBe("saved");
      await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);
    });

    it("the canvas held now, named by the save, is sent neither by its waiting timer nor on leaving", async () => {
      const { result, unmount } = await editedSince();
      act(() => result.current.markClean(canvasWith("edited")));
      await act(async () => void (await vi.advanceTimersByTimeAsync(3000)));
      unmount();
      expect(putForkCanvasMock).not.toHaveBeenCalled();
    });
  });

  it("an older draft answered last is not what is stored now: the current one is sent again", async () => {
    const answers: (() => void)[] = [];
    putForkCanvasMock.mockImplementation(
      () => new Promise((resolve) => answers.push(() => resolve({ id: "f-1", valid: true, invalid_edges: [] }))),
    );
    const { rerender } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );
    for (const label of ["b", "c"]) {
      rerender({ canvas: canvasWith(label) });
      await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    }
    expect(putForkCanvasMock).toHaveBeenCalledTimes(2);
    await act(async () => answers[1]());
    await act(async () => answers[0]());
    await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    expect(putForkCanvasMock).toHaveBeenCalledTimes(3);
    expect(putForkCanvasMock).toHaveBeenLastCalledWith(RES_ID, canvasWith("c"));
  });

  it("an older draft answered last is sent again when its canvas is on screen: the newer one may be stored over it", async () => {
    const answers: (() => void)[] = [];
    putForkCanvasMock.mockImplementation(
      () => new Promise((resolve) => answers.push(() => resolve({ id: "f-1", valid: true, invalid_edges: [] }))),
    );
    const { result, rerender } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );
    for (const label of ["b", "c"]) {
      rerender({ canvas: canvasWith(label) });
      await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    }
    rerender({ canvas: canvasWith("b") });
    await act(async () => answers[1]());
    await act(async () => answers[0]());
    await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    expect(putForkCanvasMock).toHaveBeenCalledTimes(3);
    expect(putForkCanvasMock).toHaveBeenLastCalledWith(RES_ID, canvasWith("b"));
    await act(async () => answers[2]());
    await act(async () => void (await vi.advanceTimersByTimeAsync(5000)));
    expect(result.current.status).toBe("saved");
    expect(putForkCanvasMock).toHaveBeenCalledTimes(3);
  });

  it("an older draft answered while the next edit's timer runs does not put that one off", async () => {
    let answer!: () => void;
    putForkCanvasMock.mockImplementationOnce(
      () => new Promise((resolve) => (answer = () => resolve({ id: "f-1", valid: true, invalid_edges: [] }))),
    );
    const { rerender } = renderHook(
      (props: { canvas: CanvasData }) =>
        useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
      { initialProps: { canvas: canvasWith("a") } },
    );
    rerender({ canvas: canvasWith("b") });
    await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
    rerender({ canvas: canvasWith("c") });
    await act(async () => void (await vi.advanceTimersByTimeAsync(1500)));
    await act(async () => answer());
    await act(async () => void (await vi.advanceTimersByTimeAsync(500)));
    expect(putForkCanvasMock).toHaveBeenLastCalledWith(RES_ID, canvasWith("c"));
  });

  // The editor stores each line's pathfind answer on the line after every
  // load; that is not an edit, so opening live edit writes nothing. Every
  // other line field still counts, and a PUT sent for an edit carries the
  // answer along with the rest of the canvas.
  describe("a draft the server refuses as older than one it has stored (TOPO-ORDER-1)", () => {
    const superseded = () =>
      new AxiosError("409", undefined, undefined, undefined, {
        status: 409,
        statusText: "",
        headers: {},
        config: { headers: new AxiosHeaders() },
        data: { detail: { error: "fork_canvas_superseded", message: "a newer one is stored" } },
      });
    function autosaving() {
      return renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas: canvasWith("a") } },
      );
    }
    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

    it("is dropped with no failure, and the status is the one of the canvas held now", async () => {
      let refuse!: (err: unknown) => void;
      putForkCanvasMock.mockReturnValueOnce(new Promise((_resolve, reject) => (refuse = reject)));
      const { result, rerender } = autosaving();
      rerender({ canvas: canvasWith("b") });
      await pass(2000);
      expect(result.current.status).toBe("saving");
      // Undone while it was out.
      rerender({ canvas: canvasWith("a") });
      refuse(superseded());
      await pass(0);
      expect(result.current).toMatchObject({ status: "saved", refusal: null });
      await pass(5000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    });

    it("leaves the failure of a newer draft standing, and sends nothing again", async () => {
      let refuse!: (err: unknown) => void;
      putForkCanvasMock.mockReturnValueOnce(new Promise((_resolve, reject) => (refuse = reject)));
      const { result, rerender } = autosaving();
      rerender({ canvas: canvasWith("b") });
      await pass(2000);
      putForkCanvasMock.mockRejectedValueOnce(new Error("no answer"));
      rerender({ canvas: canvasWith("c") });
      await pass(2000);
      expect(result.current.status).toBe("error");
      refuse(superseded());
      await pass(5000);
      expect(result.current.status).toBe("error");
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);
    });
  });

  describe("a draft that may be stored though no answer said so", () => {
    // What the server stores, with the canvas the page opened on.
    let stored: CanvasData;
    beforeEach(() => {
      stored = canvasWith("a");
      putForkCanvasMock.mockImplementation(async (_id: string, canvas: CanvasData) => {
        stored = canvas;
        return { id: "f-1", valid: true, invalid_edges: [] };
      });
    });
    const open = () =>
      renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas: canvasWith("a") } },
      );
    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

    it("and whose edit is undone afterwards is replaced by the canvas on screen", async () => {
      putForkCanvasMock.mockImplementationOnce(async (_id: string, canvas: CanvasData) => {
        stored = canvas;
        throw new Error("Network Error");
      });
      const { result, rerender } = open();
      rerender({ canvas: canvasWith("b") });
      await pass(2000);
      expect(result.current.status).toBe("error");
      rerender({ canvas: canvasWith("a") });
      await pass(2000);
      expect(result.current.status).toBe("saved");
      expect(stored).toEqual(canvasWith("a"));
    });

    it("and whose edit was undone while it was out is replaced without another edit", async () => {
      let lose!: () => void;
      putForkCanvasMock.mockImplementationOnce(
        (_id: string, canvas: CanvasData) =>
          new Promise((_resolve, reject) => {
            lose = () => {
              stored = canvas;
              reject(new Error("Network Error"));
            };
          }),
      );
      const { result, rerender } = open();
      rerender({ canvas: canvasWith("b") });
      await pass(2000);
      rerender({ canvas: canvasWith("a") });
      lose();
      await pass(0);
      await pass(2000);
      expect(result.current.status).toBe("saved");
      expect(stored).toEqual(canvasWith("a"));
    });

    it("and is still out when the page is left on an earlier canvas is followed by that one", async () => {
      putForkCanvasMock.mockImplementationOnce(() => new Promise(() => {}));
      const { rerender, unmount } = open();
      rerender({ canvas: canvasWith("b") });
      await pass(2000);
      rerender({ canvas: canvasWith("a") });
      unmount();
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);
      expect(stored).toEqual(canvasWith("a"));
    });

    it("is sent again by nothing but an edit or leaving, and one the server refused owes nothing", async () => {
      putForkCanvasMock.mockRejectedValueOnce(new Error("Network Error"));
      const lost = open();
      lost.rerender({ canvas: canvasWith("b") });
      await pass(10_000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
      lost.unmount();
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);

      putForkCanvasMock.mockRejectedValueOnce(
        new AxiosError("503", undefined, undefined, undefined, {
          status: 503,
          statusText: "",
          headers: {},
          config: { headers: new AxiosHeaders() },
          data: { detail: { error: "fork_write_expired", message: "too late" } },
        }),
      );
      const refused = open();
      refused.rerender({ canvas: canvasWith("b") });
      await pass(2000);
      refused.rerender({ canvas: canvasWith("a") });
      await pass(10_000);
      expect(refused.result.current.status).toBe("saved");
      refused.unmount();
      expect(putForkCanvasMock).toHaveBeenCalledTimes(3);
    });

    // Sends a draft of each label, none answered yet: the ends come back in that order.
    async function outInOrder(...sent: string[]) {
      const ends: { take: () => void; lose: () => void }[] = [];
      const hook = open();
      for (const label of sent) {
        putForkCanvasMock.mockImplementationOnce(
          () =>
            new Promise((resolve, reject) => {
              ends.push({
                take: () => resolve({ id: "f-1", valid: true, invalid_edges: [] }),
                lose: () => reject(new Error("Network Error")),
              });
            }),
        );
        hook.rerender({ canvas: canvasWith(label) });
        await act(async () => void hook.result.current.flush());
      }
      expect(putForkCanvasMock).toHaveBeenCalledTimes(sent.length);
      const last = () => putForkCanvasMock.mock.lastCall?.[1] as CanvasData;
      return { ...hook, ends, last };
    }

    it("and is answered after a newer one, a still older one before it: it is sent again", async () => {
      const { result, rerender, ends, last } = await outInOrder("b", "c", "d");
      ends[2].take();
      await pass(0);
      rerender({ canvas: canvasWith("c") });
      ends[0].lose();
      await pass(0);
      ends[1].take();
      await pass(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(4);
      expect(last()).toEqual(canvasWith("c"));
      expect(result.current.status).toBe("saved");
    });

    it("and was sent twice, the second one lost: the answer to the first one sends it again", async () => {
      const { result, ends } = await outInOrder("b", "b");
      ends[1].lose();
      await pass(0);
      expect(result.current.status).toBe("error");
      ends[0].take();
      await pass(0);
      await pass(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(3);
      expect(result.current.status).toBe("saved");
    });

    it("and is taken after a newer edit was made and undone at once: the canvas on screen is sent", async () => {
      const { rerender, ends, last } = await outInOrder("b");
      rerender({ canvas: canvasWith("c") });
      await pass(1000);
      rerender({ canvas: canvasWith("a") });
      ends[0].take();
      await pass(0);
      await pass(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);
      expect(last()).toEqual(canvasWith("a"));
    });

    it("and is committed then, and stored: the failure no longer stands", async () => {
      const { result, ends } = await outInOrder("b");
      ends[0].lose();
      await pass(0);
      expect(result.current.status).toBe("error");
      act(() => result.current.markClean(canvasWith("b")));
      expect(result.current.status).toBe("saved");
    });

    // The draft of "b" is out and its edit is undone to "a". Then a Commit ends first.
    describe("and a Commit that ends before it", () => {
      const labels = () =>
        putForkCanvasMock.mock.calls.map(([, canvas]) => (canvas as CanvasData).nodes[0].data.label);
      async function draftOut() {
        let end!: { take: () => void; refuse: (err: unknown) => void };
        putForkCanvasMock.mockImplementationOnce(
          () =>
            new Promise((resolve, reject) => {
              end = { take: () => resolve({ id: "f-1", valid: true, invalid_edges: [] }), refuse: reject };
            }),
        );
        const hook = open();
        hook.rerender({ canvas: canvasWith("b") });
        await pass(2000);
        hook.rerender({ canvas: canvasWith("a") });
        await pass(2000);
        expect(labels()).toEqual(["b"]);
        return { ...hook, end };
      }
      const superseded = new AxiosError("409", undefined, undefined, undefined, {
        status: 409,
        statusText: "",
        headers: {},
        config: { headers: new AxiosHeaders() },
        data: { detail: { error: "fork_canvas_superseded", message: "a newer one is stored" } },
      });

      it("with no usable answer: the draft refused as older does not leave the status at saving", async () => {
        const { result, end } = await draftOut();
        act(() => result.current.storedIsUnknown());
        end.refuse(superseded);
        await pass(0);
        await pass(2000);
        expect(result.current.status).toBe("saved");
        expect(labels()).toEqual(["b", "a"]);
      });

      it("with no usable answer: the draft taken does not say that it is still stored", async () => {
        const { result, rerender, end } = await draftOut();
        act(() => result.current.storedIsUnknown());
        rerender({ canvas: canvasWith("b") });
        end.take();
        await pass(0);
        await pass(2000);
        expect(result.current.status).toBe("saved");
        expect(labels()).toEqual(["b", "b"]);
      });

      it("that was stored: the draft taken before it is sent again when it is on screen", async () => {
        const { result, rerender, end } = await draftOut();
        act(() => result.current.markClean(canvasWith("a")));
        rerender({ canvas: canvasWith("b") });
        end.take();
        await pass(0);
        await pass(2000);
        expect(labels()).toEqual(["b", "b"]);
      });

      it("that was stored: leaving sends nothing, since the draft out is the older one", async () => {
        const { result, unmount } = await draftOut();
        act(() => result.current.markClean(canvasWith("a")));
        await act(async () => void result.current.flush());
        unmount();
        expect(labels()).toEqual(["b"]);
      });

      it("of the draft's own canvas that was stored: nothing is sent again", async () => {
        const { result, rerender, unmount, end } = await draftOut();
        rerender({ canvas: canvasWith("b") });
        act(() => result.current.markClean(canvasWith("b")));
        end.take();
        await pass(10_000);
        unmount();
        expect(result.current.status).toBe("saved");
        expect(labels()).toEqual(["b"]);
      });

      it("with no usable answer and no draft out: the canvas is sent on leaving, not before", async () => {
        const { result, unmount } = open();
        act(() => result.current.storedIsUnknown());
        await pass(10_000);
        expect(labels()).toEqual([]);
        unmount();
        expect(labels()).toEqual(["a"]);
      });
    });
  });

  // "Draft saved" is said of the canvas on screen and of no other (TOPO-UIFORK-19).
  describe("the status when a draft ends that is not the only one", () => {
    const refusal = (status: number, error: string) =>
      new AxiosError(String(status), undefined, undefined, undefined, {
        status,
        statusText: "",
        headers: {},
        config: { headers: new AxiosHeaders() },
        data: { detail: { error, message: "not stored" } },
      });
    const superseded = refusal(409, "fork_canvas_superseded");
    const expired = refusal(503, "fork_write_expired");
    const pass = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    const labels = () =>
      putForkCanvasMock.mock.calls.map(([, canvas]) => (canvas as CanvasData).nodes[0].data.label);

    // Sends a draft of each label and answers none of them.
    async function draftsOut(...sent: string[]) {
      const ends: { take: () => Promise<void>; refuse: (err: unknown) => Promise<void> }[] = [];
      const hook = renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas: canvasWith("a") } },
      );
      const show = (label: string) => hook.rerender({ canvas: canvasWith(label) });
      for (const label of sent) {
        putForkCanvasMock.mockImplementationOnce(
          () =>
            new Promise((resolve, reject) => {
              ends.push({
                take: async () => {
                  resolve({ id: "f-1", valid: true, invalid_edges: [] });
                  await pass(0);
                },
                refuse: async (err) => {
                  reject(err);
                  await pass(0);
                },
              });
            }),
        );
        show(label);
        await pass(2000);
      }
      expect(labels()).toEqual(sent);
      return { ends, show, status: () => hook.result.current.status };
    }

    it("the older one refused as older: not saved while the newer one is out", async () => {
      const { ends, show, status } = await draftsOut("b", "c");
      show("a");
      await ends[0].refuse(superseded);
      expect(status()).toBe("saving");
      await ends[1].take();
      expect(status()).toBe("saving");
      await pass(2000);
      expect(labels()).toEqual(["b", "c", "a"]);
      expect(status()).toBe("saved");
    });

    it("the older one refused for good, then undone: not saved while the newer one is out", async () => {
      const { ends, show, status } = await draftsOut("b", "c");
      await ends[0].refuse(expired);
      show("a");
      await pass(5000);
      expect(status()).not.toBe("saved");
      await ends[1].refuse(expired);
      expect(status()).toBe("saved");
      expect(labels()).toEqual(["b", "c"]);
    });

    it("the older one taken: not saved while the newer one, on screen, is out", async () => {
      const { ends, status } = await draftsOut("b", "c");
      await ends[0].take();
      expect(status()).toBe("saving");
      await ends[1].take();
      expect(status()).toBe("saved");
    });

    it("taken while a newer edit waits, which is then undone: saved, and nothing is sent", async () => {
      const { ends, show, status } = await draftsOut("b");
      show("c");
      await ends[0].take();
      expect(status()).toBe("saving");
      show("b");
      await pass(5000);
      expect(status()).toBe("saved");
      expect(labels()).toEqual(["b"]);
    });

    it("refused for good after its edit was undone: the stored canvas is on screen, so it is saved", async () => {
      const { ends, show, status } = await draftsOut("b");
      show("a");
      await ends[0].refuse(expired);
      expect(status()).toBe("saved");
      await pass(5000);
      expect(labels()).toEqual(["b"]);
    });

    it("refused as older while a newer edit waits: that one is still to be sent, so no failure", async () => {
      const { ends, show, status } = await draftsOut("b");
      show("c");
      await ends[0].refuse(superseded);
      expect(status()).toBe("saving");
      await pass(2000);
      expect(labels()).toEqual(["b", "c"]);
      expect(status()).toBe("saved");
    });

    it("refused as older though it is the newest: a failure, not saving for good", async () => {
      const { ends, status } = await draftsOut("b");
      await ends[0].refuse(superseded);
      expect(status()).toBe("error");
    });
  });

  describe("a line's path answer", () => {
    function withLine(data: Record<string, unknown>, label = "a"): CanvasData {
      return {
        ...canvasWith(label),
        edges: [{ id: "e-1", source: "n-1", target: "n-2", type: "layerEdge", data }] as CanvasData["edges"],
      };
    }
    const LINE = { layer: "L1", source_port_name: "eth1", target_port_name: "eth2" };

    function renderWith(canvas: CanvasData) {
      return renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas } },
      );
    }

    it("landing after the load is not an edit: no PUT, no flush on unmount", async () => {
      const { rerender, unmount } = renderWith(withLine(LINE));
      rerender({ canvas: withLine({ ...LINE, pathValid: true, pathHopCount: 3 }) });
      await vi.advanceTimersByTimeAsync(3000);
      rerender({ canvas: withLine({ ...LINE, pathValid: false, pathHopCount: 0 }) });
      await vi.advanceTimersByTimeAsync(3000);
      expect(putForkCanvasMock).not.toHaveBeenCalled();
      unmount();
      expect(putForkCanvasMock).not.toHaveBeenCalled();
    });

    // The stored line is what the draft was last saved with, not a line the editor
    // just drew: the seed stores an unresolved `pathValid: null` and no hop count,
    // and an editor-saved fork stores the answer of an earlier load. In both the
    // answer of this load differs, and still opening live edit writes nothing.
    it.each([
      ["the seed's unresolved answer", { ...LINE, pathValid: null }, { pathValid: true, pathHopCount: 3 }],
      [
        "a stale stored answer",
        { ...LINE, pathValid: true, pathHopCount: 2 },
        { pathValid: false, pathHopCount: 0 },
      ],
      ["a stored answer with no hop count", { ...LINE, pathValid: true }, { pathValid: true, pathHopCount: 3 }],
    ])("a stored line with %s answered on load: no PUT, no flush on unmount", async (_what, stored, answer) => {
      const { rerender, unmount } = renderWith(withLine(stored));
      rerender({ canvas: withLine({ ...LINE, ...answer }) });
      await vi.advanceTimersByTimeAsync(3000);
      expect(putForkCanvasMock).not.toHaveBeenCalled();
      unmount();
      expect(putForkCanvasMock).not.toHaveBeenCalled();
    });

    it("an edit after it sends one PUT carrying the answer", async () => {
      const { rerender } = renderWith(withLine(LINE));
      const answered = withLine({ ...LINE, pathValid: true, pathHopCount: 3 });
      rerender({ canvas: answered });
      const edited = withLine({ ...LINE, pathValid: true, pathHopCount: 3 }, "moved");
      rerender({ canvas: edited });
      await vi.advanceTimersByTimeAsync(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
      expect(putForkCanvasMock).toHaveBeenCalledWith(RES_ID, edited);
    });

    it.each([
      ["its layer", { ...LINE, layer: "L2" }],
      ["a port", { ...LINE, source_port_name: "eth9" }],
      ["whether its ports are cabled", { ...LINE, portsCabled: true }],
    ])("a change to %s is still an edit", async (_what, data) => {
      const { rerender } = renderWith(withLine(LINE));
      rerender({ canvas: withLine({ ...data, pathValid: true, pathHopCount: 3 }) });
      await vi.advanceTimersByTimeAsync(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    });

    it("an edit undone before the delay sends nothing", async () => {
      const { rerender } = renderWith(withLine(LINE));
      rerender({ canvas: withLine(LINE, "moved") });
      await vi.advanceTimersByTimeAsync(1000);
      rerender({ canvas: withLine({ ...LINE, pathValid: true, pathHopCount: 3 }) });
      await vi.advanceTimersByTimeAsync(3000);
      expect(putForkCanvasMock).not.toHaveBeenCalled();
    });
  });

  // flush() (issue #622 review): entering a fork-history preview/diff disables
  // autosave via `enabled`, and the debounce effect's own cleanup only CANCELS
  // a pending timer on that transition, it never sends one. flush() is the fix:
  // callers invoke it themselves, before anything hijacks the canvas.
  describe("flush", () => {
    it("PUTs a pending edit immediately and cancels the debounce timer", async () => {
      const { result, rerender } = renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas: canvasWith("a") } },
      );

      rerender({ canvas: canvasWith("edited") });
      // Before the debounce interval elapses, flush sends it right away.
      result.current.flush();
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
      expect(putForkCanvasMock).toHaveBeenCalledWith(RES_ID, canvasWith("edited"));

      // The cancelled debounce timer must not ALSO fire a second PUT later.
      await vi.advanceTimersByTimeAsync(3000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    });

    it("is a no-op when there is no unsaved edit", () => {
      const { result } = renderHook(() =>
        useForkAutosave({ reservationId: RES_ID, canvas: canvasWith("a"), enabled: true, delay: 2000 }),
      );
      result.current.flush();
      expect(putForkCanvasMock).not.toHaveBeenCalled();
    });

    it("is a no-op while disabled (no baseline seeded)", () => {
      const { result } = renderHook(() =>
        useForkAutosave({ reservationId: RES_ID, canvas: canvasWith("a"), enabled: false, delay: 2000 }),
      );
      result.current.flush();
      expect(putForkCanvasMock).not.toHaveBeenCalled();
    });
  });

  // Issue #2241: a restore replaces the stored draft while autosave is off.
  describe("around a restore", () => {
    const mount = () =>
      renderHook(
        (props: { canvas: CanvasData; enabled: boolean }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: props.enabled, delay: 2000 }),
        { initialProps: { canvas: canvasWith("a"), enabled: true } },
      );

    it("flush settles only once every draft PUT is answered, a refused one included", async () => {
      const { result, rerender } = mount();
      let refuse!: (err: Error) => void;
      putForkCanvasMock.mockReturnValueOnce(new Promise((_resolve, reject) => (refuse = reject)));
      rerender({ canvas: canvasWith("edited"), enabled: true });
      await vi.advanceTimersByTimeAsync(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);

      const settled = vi.fn();
      // The debounce's PUT is the one out: the flush sends the same draft again, and
      // waits for both.
      void result.current.flush().then(settled);
      await vi.advanceTimersByTimeAsync(100);
      expect(settled).not.toHaveBeenCalled();
      await act(async () => {
        refuse(new Error("network"));
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(settled).toHaveBeenCalledTimes(1);
    });

    it("while disabled, a draft that failed is sent neither by flush nor on leaving", async () => {
      const { result, rerender, unmount } = mount();
      putForkCanvasMock.mockRejectedValueOnce(new Error("network"));
      rerender({ canvas: canvasWith("edited"), enabled: true });
      await act(async () => void (await result.current.flush()));
      rerender({ canvas: canvasWith("edited"), enabled: false });
      await act(async () => void (await result.current.flush()));
      unmount();
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    });

    it("enabled again with nothing restored, a draft that failed is sent again", async () => {
      const { result, rerender } = mount();
      putForkCanvasMock.mockRejectedValueOnce(new Error("network"));
      rerender({ canvas: canvasWith("edited"), enabled: true });
      await act(async () => void (await result.current.flush()));
      rerender({ canvas: canvasWith("edited"), enabled: false });
      rerender({ canvas: canvasWith("edited"), enabled: true });
      expect(result.current.status).toBe("error");
      await act(async () => void (await vi.advanceTimersByTimeAsync(2000)));
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);
      expect(putForkCanvasMock).toHaveBeenLastCalledWith(RES_ID, canvasWith("edited"));
    });

    it("after forgetBaseline the canvas shown when enabled again is the baseline, a late Commit's markClean aside", async () => {
      const { result, rerender, unmount } = mount();
      rerender({ canvas: canvasWith("a"), enabled: false });
      result.current.forgetBaseline();
      act(() => result.current.markClean(canvasWith("a")));
      rerender({ canvas: canvasWith("restored"), enabled: true });
      await act(async () => void (await vi.advanceTimersByTimeAsync(3000)));
      expect(putForkCanvasMock).not.toHaveBeenCalled();
      rerender({ canvas: canvasWith("edited"), enabled: true });
      unmount();
      expect(putForkCanvasMock.mock.calls).toEqual([[RES_ID, canvasWith("edited")]]);
    });
  });

  // Issue #1066: a draft PUT's answer (its invalid_edges) reaches the editor
  // only when it is the newest PUT's and the canvas on screen is still the
  // one it judged; never after unmount.
  describe("onDraftValidated", () => {
    type Props = { canvas: CanvasData; onDraftValidated: (r: unknown) => void };

    function renderWithCallback(onDraftValidated: (r: unknown) => void) {
      return renderHook(
        (props: Props) =>
          useForkAutosave({
            reservationId: RES_ID,
            canvas: props.canvas,
            enabled: true,
            delay: 2000,
            onDraftValidated: props.onDraftValidated,
          }),
        { initialProps: { canvas: canvasWith("a"), onDraftValidated } },
      );
    }

    function deferred<T>() {
      let resolve: (value: T) => void = () => {};
      const promise = new Promise<T>((r) => {
        resolve = r;
      });
      return { promise, resolve };
    }

    it("hands the debounced PUT's answer to the callback", async () => {
      const answer = {
        id: "f-1",
        valid: false,
        invalid_edges: [{ edge_id: "e1", reason: "no_port_path" }],
      };
      putForkCanvasMock.mockResolvedValue(answer);
      const onDraftValidated = vi.fn();
      const { rerender } = renderWithCallback(onDraftValidated);

      rerender({ canvas: canvasWith("edited"), onDraftValidated });
      await vi.advanceTimersByTimeAsync(2000);
      expect(onDraftValidated).toHaveBeenCalledTimes(1);
      expect(onDraftValidated).toHaveBeenCalledWith(answer);
    });

    it("hands a flush's answer to the callback too", async () => {
      const onDraftValidated = vi.fn();
      const { result, rerender } = renderWithCallback(onDraftValidated);
      rerender({ canvas: canvasWith("edited"), onDraftValidated });
      await act(async () => {
        result.current.flush();
      });
      expect(onDraftValidated).toHaveBeenCalledWith({ id: "f-1", valid: true, invalid_edges: [] });
    });

    it("drops an older PUT's answer that settles after a newer PUT was sent", async () => {
      const first = deferred<unknown>();
      const second = deferred<unknown>();
      putForkCanvasMock.mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
      const onDraftValidated = vi.fn();
      const { rerender } = renderWithCallback(onDraftValidated);

      rerender({ canvas: canvasWith("b"), onDraftValidated });
      await vi.advanceTimersByTimeAsync(2000);
      rerender({ canvas: canvasWith("c"), onDraftValidated });
      await vi.advanceTimersByTimeAsync(2000);
      expect(putForkCanvasMock).toHaveBeenCalledTimes(2);

      const newer = { id: "f-1", valid: true, invalid_edges: [] };
      await act(async () => {
        second.resolve(newer);
      });
      await act(async () => {
        first.resolve({ id: "f-1", valid: false, invalid_edges: [{ edge_id: "old", reason: "no_path" }] });
      });
      expect(onDraftValidated).toHaveBeenCalledTimes(1);
      expect(onDraftValidated).toHaveBeenCalledWith(newer);
    });

    it("drops an answer for a canvas that changed while the PUT was in flight", async () => {
      const pending = deferred<unknown>();
      putForkCanvasMock.mockReturnValueOnce(pending.promise);
      const onDraftValidated = vi.fn();
      const { rerender } = renderWithCallback(onDraftValidated);

      rerender({ canvas: canvasWith("b"), onDraftValidated });
      await vi.advanceTimersByTimeAsync(2000);
      // The canvas is replaced (or edited) before the answer arrives.
      rerender({ canvas: canvasWith("replaced"), onDraftValidated });
      await act(async () => {
        pending.resolve({ id: "f-1", valid: false, invalid_edges: [{ edge_id: "e1", reason: "no_path" }] });
      });
      expect(onDraftValidated).not.toHaveBeenCalled();
    });

    it("never calls back after unmount", async () => {
      const pending = deferred<unknown>();
      putForkCanvasMock.mockReturnValueOnce(pending.promise);
      const onDraftValidated = vi.fn();
      const { rerender, unmount } = renderWithCallback(onDraftValidated);

      rerender({ canvas: canvasWith("b"), onDraftValidated });
      await vi.advanceTimersByTimeAsync(2000);
      unmount();
      await act(async () => {
        pending.resolve({ id: "f-1", valid: true, invalid_edges: [] });
      });
      expect(onDraftValidated).not.toHaveBeenCalled();
    });

    it("does not call back when the PUT fails", async () => {
      putForkCanvasMock.mockRejectedValueOnce(new Error("boom"));
      const onDraftValidated = vi.fn();
      const { result, rerender } = renderWithCallback(onDraftValidated);
      rerender({ canvas: canvasWith("b"), onDraftValidated });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(result.current.status).toBe("error");
      expect(onDraftValidated).not.toHaveBeenCalled();
    });
  });

  describe("a draft the server refuses with 403 (RES-FORK-4)", () => {
    const OWNER_TEXT =
      "The reservation's owner does not have access to one or more of the devices being added";

    function answered(status: number, detail: unknown): AxiosError {
      const config = { headers: new AxiosHeaders() };
      return new AxiosError("refused", "ERR_BAD_REQUEST", config, null, {
        status,
        statusText: "",
        headers: {},
        config,
        data: { detail },
      });
    }

    function render() {
      return renderHook(
        (props: { canvas: CanvasData }) =>
          useForkAutosave({ reservationId: RES_ID, canvas: props.canvas, enabled: true, delay: 2000 }),
        { initialProps: { canvas: canvasWith("a") } },
      );
    }

    it("holds the server's sentence for the refused canvas and sends no second PUT", async () => {
      putForkCanvasMock.mockRejectedValueOnce(answered(403, OWNER_TEXT));
      const { result, rerender } = render();
      rerender({ canvas: canvasWith("hidden-device") });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(result.current.status).toBe("error");
      expect(result.current.refusal).toBe(OWNER_TEXT);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(60_000);
      });
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
      expect(result.current.refusal).toBe(OWNER_TEXT);
    });

    it("drops the sentence once the canvas changes, and a return to the stored draft is saved", async () => {
      putForkCanvasMock.mockRejectedValueOnce(answered(403, OWNER_TEXT));
      const { result, rerender } = render();
      rerender({ canvas: canvasWith("hidden-device") });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(result.current.refusal).toBe(OWNER_TEXT);
      // The refused device removed: the canvas is the stored draft again.
      rerender({ canvas: canvasWith("a") });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(result.current.refusal).toBeNull();
      expect(result.current.status).toBe("saved");
      expect(putForkCanvasMock).toHaveBeenCalledTimes(1);
    });

    it("names no refusal for a failure that is not a 403", async () => {
      putForkCanvasMock.mockRejectedValueOnce(answered(503, "Could not verify"));
      const { result, rerender } = render();
      rerender({ canvas: canvasWith("b") });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(2000);
      });
      expect(result.current.status).toBe("error");
      expect(result.current.refusal).toBeNull();
    });
  });
});
