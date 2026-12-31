import type { ReactNode } from "react";
import { Card, CardHeader } from "@/components/ui/Card";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { cn } from "@/lib/cn";
import {
  cellOf,
  countedDevices,
  isPasswordField,
  LOST_MARK_TEXT,
  lostMark,
  MARK_LABELS,
  OUTCOME_LABELS,
  planColumns,
  valueBefore,
  type PlanCell,
  type PlanChanges,
} from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlan, DevicePlanField, DevicePlanMark, DevicePlanRow } from "@/types/devicePlan.types";

/**
 * Every row and every value of a stored plan, as text and never cut (AI-PLAN-20): the
 * values all rows hold alike once above the list, the rest in it, each with its marks, and
 * for each row what the rehearsal said or, after the confirm, what became of it. With
 * `changes`, each value and row that the plan before had not is marked, and each value whose
 * mark the refinement took off.
 */
export function PlanRows({ plan, changes }: { plan: DevicePlan; changes: PlanChanges | null }) {
  const { shared, own } = planColumns(plan, changes);
  const passwords = plan.fields.filter(isPasswordField);
  const ended = plan.state === "done";
  return (
    <Card>
      <CardHeader title={countedDevices(plan.devices)} />
      {plan.state === "open" && (
        <p className="px-4 py-3 border-b border-gray-200 text-sm text-gray-700">
          Compare every row with your list. &quot;{MARK_LABELS.not_in_text}&quot; asks you to look at a value: HERD did
          not find it as a word of its own in what you wrote. You may have typed it all the same, inside a longer entry
          such as 10,20. A value without this mark can still be wrong or belong to another device.
        </p>
      )}
      {(shared.length > 0 || passwords.length > 0) && (
        <div className="px-4 py-3 border-b border-gray-200">
          <h4 className="text-xs font-semibold text-gray-600">The same for every device</h4>
          <dl className="mt-1 grid sm:grid-cols-2 lg:grid-cols-3 gap-x-6 gap-y-2 text-sm">
            {shared.map((column) => (
              <div key={column.key}>
                <dt className={cn("text-gray-600", BREAK_ANYWHERE_CLASS)}>
                  <bdi>{containedText(column.label)}</bdi>
                </dt>
                <dd className="text-gray-900">
                  <Cell cell={cellOf(plan.rows[0], column)} />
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
      {/* A focusable region, so a wide list scrolls sideways from the keyboard too. */}
      <div
        role="region"
        aria-label="Devices of this plan"
        tabIndex={0}
        className="overflow-x-auto focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500"
      >
        <table className="w-full text-sm text-left">
          <thead className="bg-gray-50 text-gray-600 text-xs">
            <tr>
              <th scope="col" className="px-4 py-3 uppercase">Row</th>
              <th scope="col" className="px-4 py-3 uppercase">Name</th>
              {own.map((column) => (
                <th key={column.key} scope="col" className={cn("px-4 py-3", BREAK_ANYWHERE_CLASS)}>
                  <bdi>{containedText(column.label)}</bdi>
                </th>
              ))}
              <th scope="col" className="px-4 py-3 uppercase">{ended ? "Result" : "Inventory"}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-100">
            {plan.rows.map((row) => (
              <tr key={row.number} className="align-top">
                <td className="px-4 py-3 text-gray-600">{row.number}</td>
                <th scope="row" className="px-4 py-3 font-medium text-gray-900 min-w-32 max-w-md">
                  {row.name === "" ? (
                    <span className="font-normal text-red-700">no name</span>
                  ) : (
                    <Value text={row.name} marks={row.marks.name} />
                  )}
                  {lostMark(changes, row, null) && <Mark>{LOST_MARK_TEXT}</Mark>}
                  {changes !== null && !changes.before.has(row.number) && <Changed>new row</Changed>}
                </th>
                {own.map((column) => (
                  <td key={column.key} className="px-4 py-3 text-gray-900 min-w-32 max-w-md">
                    <Cell cell={cellOf(row, column)} />
                    <ChangedValue was={valueBefore(changes, row, column.key)} />
                    {lostMark(changes, row, column.key) && <Mark>{LOST_MARK_TEXT}</Mark>}
                  </td>
                ))}
                <td className="px-4 py-3 text-gray-700 min-w-48 max-w-md">
                  <RowEnd row={row} isWriting={plan.state === "confirmed"} />
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </Card>
  );
}

function passwordText(plan: DevicePlan, field: DevicePlanField): string {
  if (!plan.rows.some((row) => row.waits_for.includes(field.key))) {
    return field.has_default ? "from the template" : "not set";
  }
  return plan.state === "open" ? "you type it below" : "typed at the confirm";
}

const INEXACT_TEXT = "the browser cannot show this number exactly";

function Cell({ cell }: { cell: PlanCell }) {
  if (cell.kind === "value") {
    return (
      <>
        <Value text={cell.text} marks={cell.marks} />
        {!cell.isExact && <Mark>{INEXACT_TEXT}</Mark>}
      </>
    );
  }
  if (cell.kind === "missing") return <span className="text-red-700">missing</span>;
  if (cell.kind === "none") return <span className="text-gray-600">not given</span>;
  return (
    <span className="text-gray-600">
      from the template
      {cell.text !== null && (
        <>
          : <Value text={cell.text} marks={[]} />
        </>
      )}
      {!cell.isExact && <Mark>{INEXACT_TEXT}</Mark>}
    </span>
  );
}

/** A name or a value exactly as it is stored: its spaces kept, wrapped, never shortened. */
function Value({ text, marks }: { text: string; marks: readonly DevicePlanMark[] }) {
  return (
    <>
      <bdi className={cn("whitespace-pre-wrap", BREAK_ANYWHERE_CLASS)}>{text}</bdi>
      {marks.map((mark) => (
        <Mark key={mark}>{MARK_LABELS[mark]}</Mark>
      ))}
    </>
  );
}

const NOTE_CLASS = cn("block w-fit mt-1 text-xs font-normal px-1.5 py-0.5 rounded", BREAK_ANYWHERE_CLASS);

function Mark({ children }: { children: ReactNode }) {
  return <span className={cn(NOTE_CLASS, "bg-amber-100 text-amber-800")}>{children}</span>;
}

function Changed({ children }: { children: ReactNode }) {
  return <span className={cn(NOTE_CLASS, "bg-blue-100 text-blue-800")}>{children}</span>;
}

function ChangedValue({ was }: { was: string | null }) {
  if (was === null) return null;
  return (
    <Changed>
      changed, was <bdi className="whitespace-pre-wrap">{was}</bdi>
    </Changed>
  );
}

function RowEnd({ row, isWriting }: { row: DevicePlanRow; isWriting: boolean }) {
  const reason = row.result === null ? row.refused : row.reason;
  const label =
    row.result !== null
      ? OUTCOME_LABELS[row.result]
      : row.refused !== null
        ? "Left out"
        : isWriting
          ? "Being created"
          : "Ready";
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
