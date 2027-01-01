import { act, renderHook } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import type { DevicePlanTableColumns } from "@/types/devicePlan.types";
import { columnsAnswer } from "../fixtures/planTables";

// An answer that is there already when the table changes: nothing can take its request back any more.
const waiting: ((answer: DevicePlanTableColumns) => void)[] = [];
const refuse: ((error: Error) => void)[] = [];
const signals: AbortSignal[] = [];
vi.mock("@/api/devicePlans", () => ({
  readTableColumns: (_request: unknown, signal: AbortSignal) =>
    new Promise((resolve, reject) => {
      waiting.push(resolve);
      refuse.push(reject);
      signals.push(signal);
    }),
}));
import { useTableDraft } from "@/hooks/useTableDraft";
import { NO_TABLE } from "@/lib/devicePlanTables";

beforeEach(() => void [waiting, refuse, signals].forEach((each) => (each.length = 0)));

/** A table whose columns were read, with a typed value, a separator, and a plan made of it. */
async function read() {
  const rendered = renderHook(() => useTableDraft());
  const table = () => rendered.result.current;
  act(() => table().give({ text: "a,b", separator: "comma" }));
  await act(async () => void table().readColumns("t", 1));
  await act(async () => waiting[0](columnsAnswer()));
  act(() => table().change((draft) => ({ ...draft, fill: new Map([["login", "root"]]) })));
  act(() => table().planMade("p"));
  return { table, ...rendered };
}

it("the columns of the table before are gone while a file is still being opened (AI-TABLE-16)", async () => {
  const { table } = await read();
  const file = new File(["c"], "c.csv");
  let open = () => {};
  file.arrayBuffer = () => new Promise((resolve) => (open = () => resolve(new TextEncoder().encode("c").buffer as ArrayBuffer)));
  await act(async () => void table().chooseFile(file));
  expect([table().isOpening, table().draft.columns, table().draft.isHeaderNamed, table().draft.plans.size]).toEqual([true, null, false, 0]);
  await act(async () => open());
  expect([table().isOpening, table().draft.file?.name]).toEqual([false, "c.csv"]);
});

it("a refusal of the columns goes with its table, and a start over leaves nothing of it (AI-TABLE-16, AI-TABLE-20)", async () => {
  const { table } = await read();
  await act(async () => void table().readColumns("t", 2));
  await act(async () => refuse[1](new Error("lost")));
  expect(table().refusal).not.toBeNull();
  act(() => table().give({ text: "c" }));
  expect(table().refusal).toBeNull();
  act(() => table().forget());
  expect(table().draft).toEqual(NO_TABLE);
});

it("every plan made of the same columns can be changed, not the newest alone (AI-TABLE-19)", async () => {
  const { table } = await read();
  act(() => table().planMade("q"));
  expect([...table().draft.plans]).toEqual(["p", "q"]);
});

it("a plan written while a draft is out takes neither the table nor the other plans made of it (AI-TABLE-20)", async () => {
  const { table } = await read();
  act(() => table().planMade("q"));
  act(() => table().planWritten("p", true));
  expect([...table().draft.plans]).toEqual(["q"]);
  expect([table().draft.text, table().draft.columns === null]).toEqual(["a,b", false]);
  act(() => table().planWritten("q", false));
  expect(table().draft).toEqual(NO_TABLE);
});

it("a read that is out ends when the page is left (AI-TABLE-20)", async () => {
  const { table, unmount } = await read();
  await act(async () => void table().readColumns("t", 2));
  expect(signals[1].aborted).toBe(false);
  unmount();
  expect(signals[1].aborted).toBe(true);
});

it("an answer that came with the change of its table is dropped, and the next read counts (AI-TABLE-16)", async () => {
  const { result } = renderHook(() => useTableDraft());
  act(() => result.current.give({ text: "a,b" }));
  await act(async () => void result.current.readColumns("t", null));
  await act(async () => {
    result.current.give({ text: "c,d" });
    waiting[0](columnsAnswer());
  });
  expect([result.current.draft.columns, result.current.isReading]).toEqual([null, false]);
  await act(async () => void result.current.readColumns("t", null));
  await act(async () => waiting[1](columnsAnswer({ rows: 9 })));
  expect(result.current.draft.columns?.rows).toBe(9);
});
