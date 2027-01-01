import { act, renderHook } from "@testing-library/react";
import { beforeEach, expect, it, vi } from "vitest";
import type { DevicePlanTableColumns } from "@/types/devicePlan.types";
import { columnsAnswer } from "../fixtures/planTables";

// An answer that is there already when the table changes: nothing can take its request back any more.
const waiting: ((answer: DevicePlanTableColumns) => void)[] = [];
vi.mock("@/api/devicePlans", () => ({ readTableColumns: () => new Promise((resolve) => waiting.push(resolve)) }));
import { useTableDraft } from "@/hooks/useTableDraft";

beforeEach(() => void (waiting.length = 0));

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
