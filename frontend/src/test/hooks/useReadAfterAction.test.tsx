import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { holdControl, isWaitingForRead, useReadAfterAction } from "@/hooks/useReadAfterAction";

// The rule behind every list page's guard after its own action (issues #1782,
// #1799), at its edges; the pages are driven in src/test/removal/.

describe("isWaitingForRead", () => {
  it.each([
    // [what, isFetching, dataUpdatedAt, succeededAt, waiting]
    ["no success reported: a focus refetch, a page change, another component's invalidation", true, 100, null, false],
    ["no success reported and not fetching", false, 100, null, false],
    ["a success, its read out, the data from before it", true, 100, 200, true],
    ["a success, its read out, the data stored in the same millisecond (counts as before)", true, 200, 200, true],
    ["a success, its read landed (data newer than the success)", false, 201, 200, false],
    ["a success, a later fetch after its read landed", true, 201, 200, false],
    ["a success, its read failed (not fetching, data still old)", false, 100, 200, false],
    ["a success, a later fetch while the data is still from before it", true, 100, 200, true],
    ["a success, a new query with no data of its own yet (dataUpdatedAt 0)", true, 0, 200, true],
  ] as const)("%s", (_what, isFetching, dataUpdatedAt, succeededAt, waiting) => {
    expect(isWaitingForRead({ isFetching, dataUpdatedAt }, succeededAt)).toBe(waiting);
  });
});

describe("useReadAfterAction", () => {
  it("waits from a reported success while the query fetches data from before it, and not after the read lands", () => {
    vi.spyOn(Date, "now").mockReturnValue(1_000);
    try {
      const { result, rerender } = renderHook((query: { isFetching: boolean; dataUpdatedAt: number }) => useReadAfterAction(query), {
        initialProps: { isFetching: false, dataUpdatedAt: 900 },
      });
      expect(result.current.waiting).toBe(false);
      rerender({ isFetching: true, dataUpdatedAt: 900 });
      expect(result.current.waiting).toBe(false);
      act(() => result.current.succeeded());
      expect(result.current.waiting).toBe(true);
      rerender({ isFetching: false, dataUpdatedAt: 1_050 });
      expect(result.current.waiting).toBe(false);
      rerender({ isFetching: true, dataUpdatedAt: 1_050 });
      expect(result.current.waiting).toBe(false);
    } finally {
      vi.restoreAllMocks();
    }
  });
});

describe("holdControl", () => {
  function Row({ held, onAct, onRow }: { held: boolean; onAct: () => void; onRow: () => void }) {
    return (
      <div onClick={onRow}>
        <form onSubmit={(e) => e.preventDefault()}>
          <button type="submit" {...holdControl(held, onAct)}>
            Act
          </button>
        </form>
      </div>
    );
  }

  it("held: aria-disabled, never disabled, and a click reaches neither the handler, nor an ancestor, nor a default action", () => {
    const onAct = vi.fn();
    const onRow = vi.fn();
    render(<Row held onAct={onAct} onRow={onRow} />);
    const button = screen.getByRole("button", { name: "Act" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toBeEnabled();
    const click = new MouseEvent("click", { bubbles: true, cancelable: true });
    fireEvent(button, click);
    expect(onAct).not.toHaveBeenCalled();
    expect(onRow).not.toHaveBeenCalled();
    expect(click.defaultPrevented).toBe(true);
  });

  it("free: no aria-disabled, and a click reaches the handler and bubbles as usual", () => {
    const onAct = vi.fn();
    const onRow = vi.fn();
    render(<Row held={false} onAct={onAct} onRow={onRow} />);
    const button = screen.getByRole("button", { name: "Act" });
    expect(button).not.toHaveAttribute("aria-disabled");
    fireEvent.click(button);
    expect(onAct).toHaveBeenCalledTimes(1);
    expect(onRow).toHaveBeenCalledTimes(1);
  });
});
