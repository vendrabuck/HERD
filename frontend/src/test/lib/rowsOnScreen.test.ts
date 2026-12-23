import type { MouseEvent } from "react";
import { describe, it, expect, vi } from "vitest";
import { rowsOnScreen } from "@/lib/rowsOnScreen";

const ROWS = [{ id: "a" }, { id: "b" }];
const APPLIED = { shown: "lab", applied: "lab" };
const click = () => ({ preventDefault: vi.fn(), stopPropagation: vi.fn() }) as unknown as MouseEvent<HTMLElement>;

describe("rowsOnScreen (issues #2226, #2252)", () => {
  it("rows that answer the filters shown are live: undimmed, selectable, and all actionable", () => {
    const act = vi.fn();
    const rows = rowsOnScreen({ isPlaceholderData: false }, ROWS, APPLIED);
    expect(rows.outdated).toBe(false);
    expect(rows.loading).toBe(false);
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
    const rows = rowsOnScreen({ isPlaceholderData: true }, ROWS, APPLIED);
    expect(rows.outdated).toBe(true);
    expect(rows.loading).toBe(true);
    expect(rows.dimmed).toBe(true);
    expect(rows.loadingInstead).toBe(false);
    expect(rows.actionable).toEqual([]);
    expect(rows.boxProps["aria-busy"]).toBe(true);
    expect(rows.boxProps.className).toContain("opacity-50");
    expect(rows.checkboxProps["aria-disabled"]).toBe(true);
    rows.whenCurrent(act);
    expect(act).not.toHaveBeenCalled();
  });

  it.each([
    ["typed", { shown: "labs", applied: "lab" }],
    ["erased", { shown: "", applied: "lab" }],
    ["a space added", { shown: "lab ", applied: "lab" }],
  ])("a search text that is not applied yet (%s) makes the rows inert and leaves them undimmed", (_how, search) => {
    const act = vi.fn();
    const rows = rowsOnScreen({ isPlaceholderData: false }, ROWS, search);
    expect(rows.outdated).toBe(true);
    expect(rows.actionable).toEqual([]);
    expect(rows.checkboxProps["aria-disabled"]).toBe(true);
    rows.whenCurrent(act);
    expect(act).not.toHaveBeenCalled();
    // Nothing is loading yet.
    expect(rows.loading).toBe(false);
    expect(rows.dimmed).toBe(false);
    expect(rows.boxProps["aria-busy"]).toBe(false);
    expect(rows.boxProps.className).not.toContain("opacity-50");
    expect(rowsOnScreen({ isPlaceholderData: false }, [], search).loadingInstead).toBe(false);
  });

  it.each([
    ["current", false, APPLIED, false, false],
    ["current, held by the page", false, APPLIED, true, true],
    ["the previous view's", true, APPLIED, false, true],
    ["not the text's yet", false, { shown: "labs", applied: "lab" }, false, true],
  ])("a destructive row action on rows that are %s", (_what, isPlaceholderData, search, held, inert) => {
    const act = vi.fn();
    const event = click();
    const rows = rowsOnScreen({ isPlaceholderData }, ROWS, search);
    const props = rows.rowAction(held, act);
    expect(props["aria-disabled"]).toBe(inert || undefined);
    props.onClick(event);
    expect(act).toHaveBeenCalledTimes(inert ? 0 : 1);
    // A held control's click does not reach the row, which would open.
    expect(event.stopPropagation).toHaveBeenCalledTimes(inert ? 1 : 0);
  });

  it("a held row action dims itself only while its rows are not outdated", () => {
    const classOf = (isPlaceholderData: boolean, search = APPLIED) =>
      rowsOnScreen({ isPlaceholderData }, ROWS, search).rowActionClass;
    expect(classOf(false)).toContain("aria-disabled:opacity-50");
    expect(classOf(true)).not.toContain("opacity");
    expect(classOf(false, { shown: "labs", applied: "lab" })).not.toContain("opacity");
  });

  it("an empty previous view is loading, not dimmed; an empty answer to this view is neither", () => {
    const previous = rowsOnScreen({ isPlaceholderData: true }, [], APPLIED);
    expect(previous.loadingInstead).toBe(true);
    expect(previous.dimmed).toBe(false);
    expect(previous.boxProps["aria-busy"]).toBe(false);
    expect(previous.boxProps.className).not.toContain("opacity-50");
    expect(rowsOnScreen({ isPlaceholderData: false }, [], APPLIED).loadingInstead).toBe(false);
  });

  it("no rows at all is not a previous view", () => {
    const rows = rowsOnScreen({ isPlaceholderData: false }, undefined, APPLIED);
    expect(rows.loadingInstead).toBe(false);
    expect(rows.actionable).toEqual([]);
  });
});
