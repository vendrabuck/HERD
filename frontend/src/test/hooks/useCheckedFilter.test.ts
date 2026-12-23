import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { checkFilter, useCheckedFilter, type FilterCheck } from "@/hooks/useCheckedFilter";
import type { LoadableQuery } from "@/lib/loadState";

const check: FilterCheck<string[]> = {
  has: (list, value) => list.includes(value),
  isValid: Array.isArray,
  unchecked: ["none"],
};
const loading: LoadableQuery<string[]> = { data: undefined, isError: false };
const failed: LoadableQuery<string[]> = { data: undefined, isError: true };
const loaded = (data: string[], isError = false): LoadableQuery<string[]> => ({ data, isError });
const unreadable = { data: { detail: "x" }, isError: false } as unknown as LoadableQuery<string[]>;

describe("checkFilter (issue #2226)", () => {
  it.each([
    ["loading", loading, { keep: "a", applied: "", pending: true, listFailed: false }],
    ["failed", failed, { keep: "a", applied: "", pending: false, listFailed: true }],
    ["unreadable", unreadable, { keep: "a", applied: "", pending: false, listFailed: true }],
    ["loaded with it", loaded(["a"]), { keep: "a", applied: "a", pending: false, listFailed: false }],
    ["loaded without it", loaded(["b"]), { keep: "", applied: "", pending: false, listFailed: false }],
    ["loaded empty", loaded([]), { keep: "", applied: "", pending: false, listFailed: false }],
    [
      "loaded with it, then a refresh failed",
      loaded(["a"], true),
      { keep: "a", applied: "a", pending: false, listFailed: false },
    ],
  ])("checks a value against a list that is %s", (_name, list, expected) => {
    expect(checkFilter("a", list, check)).toEqual(expected);
  });

  it.each(["", "none"])("applies %j whatever state the list is in", (value) => {
    for (const list of [loading, failed, unreadable, loaded([]), loaded(["a"])]) {
      expect(checkFilter(value, list, check)).toMatchObject({
        keep: value,
        applied: value,
        pending: false,
      });
    }
  });
});

describe("useCheckedFilter (issue #2226)", () => {
  it("reports each change of the applied value once, and no other change of the list", () => {
    const onAppliedChange = vi.fn();
    const { result, rerender } = renderHook(
      ({ list }) => useCheckedFilter("a", list, check, onAppliedChange),
      { initialProps: { list: failed } },
    );
    act(() => rerender({ list: loading }));
    expect(onAppliedChange).not.toHaveBeenCalled();
    act(() => rerender({ list: loaded(["a"]) }));
    expect(result.current.applied).toBe("a");
    expect(onAppliedChange).toHaveBeenCalledTimes(1);
    act(() => rerender({ list: loaded(["a", "b"]) }));
    expect(onAppliedChange).toHaveBeenCalledTimes(1);
  });
});
