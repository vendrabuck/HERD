import { cellOf, isUnread, MARK_LABELS, OUTCOME_LABELS, type PlanColumn } from "@/lib/devicePlans";
import type { DevicePlan, DevicePlanMark, DevicePlanOutcome, DevicePlanRow, DevicePlanRowSource } from "@/types/devicePlan.types";

/**
 * What of a plan from a table asks for a look, so that a person finds it among 500 rows
 * (AI-TABLE-18). Each is counted above the list, and its count is a filter. They are made of
 * what the service said of the rows, and a kind of mark without a place here does not compile.
 */

const SOURCE_LOOKS = {
  written: "Read differently than written",
  looks_like_credential: "Looks like a password or a key",
  long_line: "Too many cells",
  short_line: "Fewer cells than the rest",
  extra_cells: "More cells than the rest, the last ones empty",
  last_line: "Runs over several lines",
} satisfies Record<Exclude<keyof DevicePlanRowSource, "line">, string>;

const OTHER_LOOKS = {
  left_out: "Left out",
  missing: "A name or value is missing",
  inexact: "Number the browser cannot show exactly",
};

type SourceLook = keyof typeof SOURCE_LOOKS;
export type RowLook = keyof typeof OTHER_LOOKS | SourceLook | DevicePlanMark | DevicePlanOutcome;

/** In the order they are shown: how the rows ended, then what is wrong, then what is odd. */
export const ROW_LOOKS: Record<RowLook, string> = {
  ...OUTCOME_LABELS,
  ...OTHER_LOOKS,
  ...SOURCE_LOOKS,
  outer_space: "Starts or ends with a space",
  hidden_characters: "Holds characters that do not show",
  not_in_text: MARK_LABELS.not_in_text,
};

const HOLDS: Record<SourceLook, (source: DevicePlanRowSource) => boolean> = {
  written: (source) => Object.keys(source.written).length > 0,
  looks_like_credential: (source) => source.looks_like_credential.length > 0,
  long_line: (source) => source.long_line,
  short_line: (source) => source.short_line,
  extra_cells: (source) => source.extra_cells,
  last_line: (source) => source.last_line > source.line,
};

function looksOf(row: DevicePlanRow, columns: readonly PlanColumn[]): Set<RowLook> {
  const { source, marks } = row;
  const looks = new Set<RowLook>([...marks.name, ...Object.values(marks.values).flat()]);
  if (row.result !== null) looks.add(row.result);
  else if (row.refused !== null) looks.add("left_out");
  if (marks.missing.length > 0 || (row.name === "" && !isUnread(row))) looks.add("missing");
  const isInexact = (column: PlanColumn) => {
    const cell = cellOf(row, column);
    return (cell.kind === "value" || cell.kind === "template") && !cell.isExact;
  };
  if (columns.some(isInexact)) looks.add("inexact");
  if (source !== undefined) for (const look of Object.keys(HOLDS) as SourceLook[]) if (HOLDS[look](source)) looks.add(look);
  return looks;
}

/** The numbers of the rows under each look that a row of the plan has, in the order of `ROW_LOOKS`. */
export function rowLooks(plan: DevicePlan, columns: readonly PlanColumn[]): ReadonlyMap<RowLook, ReadonlySet<number>> {
  const found = new Map<RowLook, Set<number>>();
  for (const row of plan.rows) {
    for (const look of looksOf(row, columns)) found.set(look, (found.get(look) ?? new Set()).add(row.number));
  }
  return new Map((Object.keys(ROW_LOOKS) as RowLook[]).flatMap((look) => (found.has(look) ? [[look, found.get(look) ?? new Set()] as const] : [])));
}
