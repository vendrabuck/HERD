import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { useHeldFailure } from "@/hooks/useHeldFailure";

type Read = {
  data: string[] | undefined;
  isError: boolean;
  error: unknown;
  fetchStatus?: "fetching" | "paused" | "idle";
};
const OUT: Read = { data: undefined, isError: false, error: null };
const failed = (error: string): Read => ({ data: undefined, isError: true, error });
const read = (...data: string[]): Read => ({ data, isError: false, error: null });

function held(first: Read, isValid?: (data: string[]) => boolean) {
  const hook = renderHook(({ query, of }) => useHeldFailure(query, isValid, of), {
    initialProps: { query: first, of: "a" },
  });
  return {
    now: () => hook.result.current,
    next: (query: Read, of = "a") => {
      hook.rerender({ query, of });
      return hook.result.current;
    },
  };
}

describe("useHeldFailure", () => {
  it("a read that is out for the first time is out", () => {
    expect(held(OUT).now()).toEqual(OUT);
  });

  it("a failure stays, with its reason, through each new attempt until one reads it", () => {
    const { now, next } = held(failed("first"));
    expect(now()).toEqual(failed("first"));
    expect(next(OUT)).toEqual(failed("first"));
    expect(next(failed("second"))).toEqual(failed("second"));
    expect(next(OUT)).toEqual(failed("second"));
    expect(next(read("x"))).toEqual(read("x"));
    expect(next(OUT)).toEqual(OUT);
  });

  it("an answer of another shape is a failure too, and is held", () => {
    const { next } = held(read("bad"), (data) => data[0] !== "bad");
    expect(next(OUT)).toEqual({ data: undefined, isError: true, error: null });
    expect(next(read("good"))).toEqual(read("good"));
    expect(next(OUT)).toEqual(OUT);
  });

  it("a failure is held for the thing it was a failure of only", () => {
    const { next } = held(failed("of a"));
    expect(next(OUT, "b")).toEqual(OUT);
    expect(next(failed("of b"), "b")).toEqual(failed("of b"));
    expect(next(OUT, "a")).toEqual(OUT);
  });

  it("a read that is switched off is no failure any more, also when it is switched on again", () => {
    const { next } = held(failed("first"));
    expect(next({ ...OUT, fetchStatus: "fetching" })).toMatchObject({ isError: true, error: "first" });
    expect(next({ ...OUT, fetchStatus: "paused" })).toMatchObject({ isError: true, error: "first" });
    expect(next({ ...OUT, fetchStatus: "idle" })).toMatchObject({ isError: false });
    expect(next({ ...OUT, fetchStatus: "fetching" })).toMatchObject({ isError: false });
  });

  it("data that stays beside a later failure is handed on as it is", () => {
    const { next } = held(read("x"));
    const stale: Read = { data: ["x"], isError: true, error: "later" };
    expect(next(stale)).toEqual(stale);
  });
});
