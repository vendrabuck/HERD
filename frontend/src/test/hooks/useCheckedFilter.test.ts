import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { checkFilter, useCheckedFilter, type FilterCheck } from "@/hooks/useCheckedFilter";

const check: FilterCheck<string[]> = {
  has: (list, value) => list.includes(value),
  isValid: Array.isArray,
  unchecked: ["none"],
};
interface List {
  data: string[] | undefined;
  isError: boolean;
  error: unknown;
}
const loading: List = { data: undefined, isError: false, error: null };
const failed: List = { data: undefined, isError: true, error: "down" };
const loaded = (data: string[], isError = false): List => ({ data, isError, error: null });
const unreadable = { data: { detail: "x" }, isError: false, error: null } as unknown as List;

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
  it("stays failed with its reason while a failed list is read again, until it is read", () => {
    const { result, rerender } = renderHook(
      ({ list }) => useCheckedFilter("a", list, check, () => {}),
      { initialProps: { list: loading } },
    );
    expect(result.current).toMatchObject({ pending: true, listFailed: false });
    const stillFailed = { keep: "a", applied: "", pending: false, listFailed: true };
    rerender({ list: failed });
    expect(result.current).toEqual({ ...stillFailed, listError: "down" });
    rerender({ list: loading });
    expect(result.current).toEqual({ ...stillFailed, listError: "down" });
    rerender({ list: { ...failed, error: "still down" } });
    expect(result.current).toEqual({ ...stillFailed, listError: "still down" });
    rerender({ list: loaded(["a"]) });
    expect(result.current).toMatchObject({ applied: "a", listFailed: false });
    // Read once, so a list that is out again is loading, not failed.
    rerender({ list: loading });
    expect(result.current).toMatchObject({ pending: true, listFailed: false });
  });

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
