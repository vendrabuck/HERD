import { describe, it, expect, vi } from "vitest";
import { rowsOnScreen } from "@/lib/rowsOnScreen";

const ROWS = [{ id: "a" }, { id: "b" }];

describe("rowsOnScreen (issues #2226, #2252)", () => {
  it("rows that answer the filters applied are live: undimmed, selectable, and all actionable", () => {
    const act = vi.fn();
    const rows = rowsOnScreen({ isPlaceholderData: false }, ROWS);
    expect(rows.outdated).toBe(false);
    expect(rows.dimmed).toBe(false);
    expect(rows.loadingInstead).toBe(false);
    expect(rows.actionable).toEqual(ROWS);
    expect(rows.boxProps["aria-busy"]).toBe(false);
    expect(rows.boxProps.className).not.toContain("opacity-50");
    expect(rows.checkboxProps["aria-disabled"]).toBeUndefined();
    rows.whenCurrent(act);
    expect(act).toHaveBeenCalledTimes(1);
  });

  it("the previous view's rows are dimmed and busy, none is actionable, and nothing acts on them", () => {
    const act = vi.fn();
    const rows = rowsOnScreen({ isPlaceholderData: true }, ROWS);
    expect(rows.outdated).toBe(true);
    expect(rows.dimmed).toBe(true);
    expect(rows.loadingInstead).toBe(false);
    expect(rows.actionable).toEqual([]);
    expect(rows.boxProps["aria-busy"]).toBe(true);
    expect(rows.boxProps.className).toContain("opacity-50");
    expect(rows.checkboxProps["aria-disabled"]).toBe(true);
    rows.whenCurrent(act);
    expect(act).not.toHaveBeenCalled();
  });

  it("an empty previous view is loading, not dimmed; an empty answer to this view is neither", () => {
    const previous = rowsOnScreen({ isPlaceholderData: true }, []);
    expect(previous.loadingInstead).toBe(true);
    expect(previous.dimmed).toBe(false);
    expect(previous.boxProps["aria-busy"]).toBe(false);
    expect(previous.boxProps.className).not.toContain("opacity-50");
    expect(rowsOnScreen({ isPlaceholderData: false }, []).loadingInstead).toBe(false);
  });

  it("no rows at all is not a previous view", () => {
    const rows = rowsOnScreen({ isPlaceholderData: false }, undefined);
    expect(rows.loadingInstead).toBe(false);
    expect(rows.actionable).toEqual([]);
  });
});
