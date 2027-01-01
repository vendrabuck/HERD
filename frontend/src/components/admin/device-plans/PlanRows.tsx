import { memo, useMemo, useState } from "react";
import { CellSourceNotes, RowSourceNotes } from "@/components/admin/device-plans/PlanSource";
import { HiddenRows, RowFilter } from "@/components/admin/device-plans/RowFilter";
import { Note, Notes, StoredText } from "@/components/admin/device-plans/StoredText";
import { Card, CardHeader } from "@/components/ui/Card";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { cn } from "@/lib/cn";
import {
  acceptedRows,
  cellOf,
  countedDevices,
  isPasswordField,
  isUnread,
  MARK_LABELS,
  OUTCOME_LABELS,
  PAGE_WORDS,
  planColumns,
  remarkNote,
  valueBefore,
  type PlanCell,
  type PlanChanges,
  type PlanColumn,
} from "@/lib/devicePlans";
import { rowLooks, type RowLook } from "@/lib/devicePlanLooks";
import { comparedWith } from "@/lib/devicePlanTables";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlan, DevicePlanField, DevicePlanRow } from "@/types/devicePlan.types";

/**
 * Every row and every value of a stored plan, as text and never cut (AI-PLAN-20): the
 * values all rows hold alike once above the list, the rest in it, each with its marks, and
 * for each row what the rehearsal said or, after the confirm, what became of it. With
 * `changes`, each value and row that the plan before had not is marked, and each value with no
 * mark that a remark of the person's has says so.
 *
 * Nothing scrolls sideways, whatever the template holds: a row's own values stand in one cell,
 * each under its label, in as many lines as they need, and its name and what inventory said of
 * it stay in view beside them. Every row has the same fields in the same order and width, so
 * a field stands in one place from row to row, as in a column.
 *
 * All rows of a plan are in the page, 500 too: none waits on another page to be read before the
 * confirm, and the browser's own search finds each. A plan from a table can be filtered by what
 * asks for a look (AI-TABLE-18). It is drawn again only when the plan is another, not for each
 * letter typed beside it.
 */
export const PlanRows = memo(function PlanRows({ plan, changes }: { plan: DevicePlan; changes: PlanChanges | null }) {
  const { shared, own } = useMemo(() => planColumns(plan, changes), [plan, changes]);
  const looks = useMemo(() => rowLooks(plan, [...shared, ...own]), [plan, shared, own]);
  const [asked, setAsked] = useState<RowLook | null>(null);
  // What was asked for can be gone once the plan was written: every row shows then.
  const picked = asked !== null && looks.has(asked) ? asked : null;
  const shown = picked === null ? plan.rows : plan.rows.filter((row) => looks.get(picked)?.has(row.number));
  const passwords = plan.fields.filter(isPasswordField);
  const ended = plan.state === "done";
  const source = plan.source_table;
  // The fields the person typed one value for, in place of a column.
  const typed = useMemo(() => new Set(Object.keys(source?.filled ?? {})), [source]);
  const first = plan.rows.find((row) => !isUnread(row)) ?? plan.rows[0];
  return (
    // Not clipped, as a card is: a clipped one would be what the held cells hold on to.
    <Card className="overflow-visible">
      <CardHeader title={countedDevices(plan.devices)} />
      {plan.state === "open" && source !== undefined && (
        <p className="px-4 py-3 border-b border-gray-200 text-sm text-gray-700">
          Compare the rows with your table. HERD copied the values of its columns, so what can be wrong in them is the column a value was
          taken from, and the table itself. A value you typed for every device, and one from the template, is not from the table. A device
          with no note can be wrong too.
        </p>
      )}
      {plan.state === "open" && source === undefined && (
        <p className="px-4 py-3 border-b border-gray-200 text-sm text-gray-700">
          Compare every row with your list. &quot;{MARK_LABELS.not_in_text}&quot; asks you to look at a value: HERD did
          not find it as a word of its own in what you wrote. You may have typed it all the same, inside a longer entry
          such as 10,20. A value without this mark can still be wrong or belong to another device.
          {changes !== null &&
            " A value that came in with a remark of yours carries no such mark, whatever row the assistant put it on. A note says so on each row that holds it, since HERD cannot tell which row you meant."}
        </p>
      )}
      {source !== undefined && (
        <RowFilter
          looks={looks}
          picked={picked}
          onPick={setAsked}
          total={plan.rows.length}
          headerLine={source.header_line}
          hasButton={plan.mine && plan.state === "open" && acceptedRows(plan).length > 0}
        />
      )}
      {(shared.length > 0 || passwords.length > 0) && (
        <div className="px-4 py-3 border-b border-gray-200">
          <h4 className="text-xs font-semibold text-gray-600">
            The same for every device{plan.rows.some(isUnread) && ", but for those with too many cells"}
          </h4>
          <dl className="mt-1 grid sm:grid-cols-2 lg:grid-cols-3 gap-x-6 gap-y-2 text-sm">
            {shared.map((column) => (
              <div key={column.key}>
                <dt className={cn("text-gray-600", BREAK_ANYWHERE_CLASS)}>
                  <bdi>{containedText(column.label)}</bdi>
                </dt>
                <dd className="text-gray-900">
                  <Cell cell={cellOf(first, column)} isTyped={typed.has(column.key)} />
                </dd>
              </div>
            ))}
            {passwords.map((field) => (
              <div key={field.key}>
                <dt className={cn("text-gray-600", BREAK_ANYWHERE_CLASS)}>
                  <bdi>{containedText(field.label)}</bdi>
                </dt>
                <dd className="text-gray-600">{passwordText(plan, field)}</dd>
              </div>
            ))}
          </dl>
        </div>
      )}
      <table aria-label="Devices of this plan" className="w-full table-fixed text-sm text-left">
        <thead className="bg-gray-50 text-gray-600 text-xs uppercase">
          <tr>
            <th scope="col" className="w-14 px-4 py-3">Row</th>
            <th scope="col" className={cn("px-4 py-3", own.length > 0 && "w-1/5")}>Name</th>
            <th scope="col" className={cn("px-4 py-3", own.length > 0 && "w-1/5")}>{ended ? "Result" : "Inventory"}</th>
            {own.length > 0 && <th scope="col" className="px-4 py-3">Values</th>}
          </tr>
        </thead>
        <tbody className="divide-y divide-gray-200">
          {shown.map((row) => (
            <PlanRow
              key={row.number}
              row={row}
              own={own}
              typed={typed}
              headerLine={source?.header_line ?? 0}
              changes={changes}
              isWriting={plan.state === "confirmed"}
            />
          ))}
        </tbody>
      </table>
      {shown.length < plan.rows.length && <HiddenRows hidden={plan.rows.length - shown.length} onShowAll={() => setAsked(null)} />}
    </Card>
  );
});

/** Kept in view while a row is taller than the window: what the values beside it belong to. */
const HELD_CLASS = "sticky top-0 py-3";

const PlanRow = memo(function PlanRow({
  row,
  own,
  typed,
  headerLine,
  changes,
  isWriting,
}: {
  row: DevicePlanRow;
  own: PlanColumn[];
  typed: ReadonlySet<string>;
  /** The line of the headers of the row's table, 0 for none. */
  headerLine: number;
  changes: PlanChanges | null;
  isWriting: boolean;
}) {
  return (
    <tr className="align-top">
      <td className="px-4 text-gray-600">
        <div className={HELD_CLASS}>{row.number}</div>
      </td>
      <th scope="row" className="px-4 font-medium text-gray-900">
        <div className={HELD_CLASS}>
          <RowName row={row} />
          <Notes>
            {row.marks.name.map((mark) => (
              <Note key={mark} tone="look">{MARK_LABELS[mark]}</Note>
            ))}
            {remarkNote(changes, row, null) !== null && <Note tone="look">{remarkNote(changes, row, null)}</Note>}
            {changes !== null && !changes.before.has(row.number) && <Note tone="change">{PAGE_WORDS.newRow}</Note>}
          </Notes>
          {row.source !== undefined && <RowSourceNotes source={row.source} others={comparedWith(headerLine)} />}
        </div>
      </th>
      <td className="px-4 text-gray-700">
        <div className={HELD_CLASS}>
          <RowEnd row={row} isWriting={isWriting} />
        </div>
      </td>
      {own.length > 0 && (
        <td className="px-4 py-3">
          <dl className="grid grid-cols-[repeat(auto-fill,minmax(11rem,1fr))] gap-x-4 gap-y-3">
            {(isUnread(row) ? [] : own).map((column) => (
              <div key={column.key} className="min-w-0">
                <dt className={cn("text-xs text-gray-600", BREAK_ANYWHERE_CLASS)}>
                  <bdi>{containedText(column.label)}</bdi>
                </dt>
                <dd className="text-gray-900">
                  <Cell cell={cellOf(row, column)} isTyped={typed.has(column.key)} was={valueBefore(changes, row, column.key)} note={remarkNote(changes, row, column.key)} />
                </dd>
              </div>
            ))}
          </dl>
        </td>
      )}
    </tr>
  );
});

function RowName({ row }: { row: DevicePlanRow }) {
  if (isUnread(row)) return <span className="font-normal text-gray-600">{PAGE_WORDS.unread}</span>;
  if (row.name === "") return <span className="font-normal text-red-700">{PAGE_WORDS.noName}</span>;
  return <StoredText>{row.name}</StoredText>;
}

function passwordText(plan: DevicePlan, field: DevicePlanField): string {
  if (!plan.rows.some((row) => row.waits_for.includes(field.key))) {
    return field.has_default ? PAGE_WORDS.fromTemplate : PAGE_WORDS.notSet;
  }
  return plan.state === "open" ? PAGE_WORDS.typedBelow : PAGE_WORDS.typedAtConfirm;
}

/** What a device holds under one field, and what the page says of it. */
function Cell({
  cell,
  was = null,
  note = null,
  isTyped = false,
}: {
  cell: PlanCell;
  was?: { text: string | null } | null;
  note?: string | null;
  isTyped?: boolean;
}) {
  return (
    <>
      <Held cell={cell} />
      <Notes>
        {cell.kind === "value" &&
          cell.marks.map((mark) => (
            <Note key={mark} tone="look">{MARK_LABELS[mark]}</Note>
          ))}
        {(cell.kind === "value" || cell.kind === "template") && !cell.isExact && <Note tone="look">{PAGE_WORDS.inexact}</Note>}
        {cell.kind === "value" && <CellSourceNotes source={cell.source} isTyped={isTyped} />}
        {was !== null && (
          <Note tone="change">
            {PAGE_WORDS.changed} {was.text === null ? PAGE_WORDS.noValue : <StoredText>{was.text}</StoredText>}
          </Note>
        )}
        {note !== null && <Note tone="look">{note}</Note>}
      </Notes>
    </>
  );
}

function Held({ cell }: { cell: PlanCell }) {
  if (cell.kind === "value") return <StoredText>{cell.text}</StoredText>;
  if (cell.kind === "missing") return <span className="text-red-700">{PAGE_WORDS.missing}</span>;
  if (cell.kind === "none") return <span className="text-gray-600">{PAGE_WORDS.notGiven}</span>;
  return (
    <span className="text-gray-600">
      {PAGE_WORDS.fromTemplate}
      {cell.text !== null && (
        <>
          : <StoredText>{cell.text}</StoredText>
        </>
      )}
    </span>
  );
}

function RowEnd({ row, isWriting }: { row: DevicePlanRow; isWriting: boolean }) {
  const reason = row.result === null ? row.refused : row.reason;
  const label =
    row.result !== null
      ? OUTCOME_LABELS[row.result]
      : row.refused !== null
        ? PAGE_WORDS.leftOut
        : isWriting
          ? PAGE_WORDS.beingCreated
          : PAGE_WORDS.accepted;
  return (
    <>
      <StatusBadge status={`PLAN_ROW_${row.result ?? (row.refused !== null ? "refused" : "waiting")}`} label={label} />
      {reason !== null && (
        <p className={cn("mt-1", BREAK_ANYWHERE_CLASS)}>
          <bdi>{containedText(reason)}</bdi>
        </p>
      )}
    </>
  );
}
