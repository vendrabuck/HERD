import { Fragment, type ReactNode } from "react";
import { Note, Notes, StoredText } from "@/components/admin/device-plans/StoredText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { cn } from "@/lib/cn";
import { isPasswordField, PAGE_WORDS, type CellSource } from "@/lib/devicePlans";
import { counted, namedLines, SEPARATOR_LABELS } from "@/lib/devicePlanTables";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlan, DevicePlanRowSource, DevicePlanSourceColumn, DevicePlanSourceTable } from "@/types/devicePlan.types";

/** What HERD read of a cell where the value does not show it, beside the value. */
export function CellSourceNotes({ source, isTyped }: { source: CellSource | undefined; isTyped: boolean }) {
  if (source === undefined) return null;
  return (
    <>
      {source.written !== null && (
        <Note tone="look">
          <span>{isTyped ? PAGE_WORDS.typedForAll : PAGE_WORDS.written}</span> <StoredText>{source.written}</StoredText>
        </Note>
      )}
      {source.looksLikeCredential && <Note tone="look">{PAGE_WORDS.credential}</Note>}
    </>
  );
}

/** Which line of the table a device stood on, and what is odd about it. `others` is what its cells were held against (`comparedWith`). */
export function RowSourceNotes({ source, others }: { source: DevicePlanRowSource; others: string }) {
  const isOverLines = source.last_line > source.line;
  return (
    <>
      <p className="mt-1 text-xs font-normal text-gray-600">
        {isOverLines ? `Lines ${source.line} to ${source.last_line}` : `Line ${source.line}`} of the table
      </p>
      <Notes>
        {isOverLines && <Note tone="look">a quotation mark carries this row over more than one line</Note>}
        {source.short_line && <Note tone="look">{`fewer cells than ${others}: a value may be missing or in the wrong column`}</Note>}
        {source.extra_cells && <Note tone="look">{`more cells than ${others}, the last ones empty: a value may be in the wrong column`}</Note>}
        {source.long_line && <Note tone="look">too many cells</Note>}
      </Notes>
    </>
  );
}

/** How the table of a plan was read and where each of its columns went, above the devices. */
export function PlanSource({ plan, source }: { plan: DevicePlan; source: DevicePlanSourceTable }) {
  const labels = new Map(plan.fields.map((field) => [field.key, field.label]));
  const filled = Object.entries(source.filled);
  const given = new Set([...filled.map(([key]) => key), ...source.columns.flatMap((column) => column.fields)]);
  const notGiven = plan.fields.filter((field) => !given.has(field.key) && !isPasswordField(field));
  return (
    <Card>
      <CardHeader title="Where the values come from" />
      <div className="p-4 space-y-3 text-sm text-gray-700">
        <p>
          {source.header_line === 0 ? "The table has no headers." : `The headers are on line ${source.header_line} of the table.`}{" "}
          {SEPARATOR_LABELS[source.separator]} between the columns.
          {source.empty_lines > 0 && ` ${counted(source.empty_lines, "empty line")} skipped.`}
          {source.lines_above > 0 && ` ${counted(source.lines_above, "row")} above the headers not read.`}{" "}
          {source.mapped_by === "assistant"
            ? "The AI model said which column is which field; HERD copied the values of these columns from the table."
            : "The columns were matched to the fields by hand; HERD copied the values of these columns from the table."}
        </p>
        <div className="overflow-x-auto">
          <table aria-label="Columns of the table" className="w-full text-left">
            <thead className="bg-gray-50 text-gray-600 text-xs uppercase">
              <tr>
                <th scope="col" className="px-3 py-2">Column</th>
                <th scope="col" className="px-3 py-2">Header</th>
                <th scope="col" className="px-3 py-2">Goes to</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-200">
              {source.columns.map((column) => (
                <tr key={column.number} className="align-top">
                  <th scope="row" className="px-3 py-2 font-normal text-gray-600">{column.number}</th>
                  <td className="px-3 py-2">
                    {column.header === null ? <span className="text-gray-600">not kept</span> : <StoredText>{column.header}</StoredText>}
                  </td>
                  <td className="px-3 py-2">
                    <ColumnUse column={column} labels={labels} isAsked={source.mapped_by === "assistant"} />
                    {column.trimmed > 0 && (
                      <p className="text-xs text-gray-600">Spaces removed at the ends of {counted(column.trimmed, "cell")}.</p>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        {filled.length > 0 && (
          <p className={BREAK_ANYWHERE_CLASS}>
            Typed once, for every device:{" "}
            <Listed>
              {filled.map(([key, value]) => (
                <Fragment key={key}>
                  <FieldName labels={labels} name={key} /> <StoredText>{value}</StoredText>
                </Fragment>
              ))}
            </Listed>
            .
          </p>
        )}
        {notGiven.length > 0 && (
          <p className={BREAK_ANYWHERE_CLASS}>
            No column fills:{" "}
            <Listed>
              {notGiven.map((field) => (
                <Fragment key={field.key}>
                  <FieldName labels={labels} name={field.key} />
                  {field.has_default && " (from the template)"}
                </Fragment>
              ))}
            </Listed>
            .
          </p>
        )}
        {plan.fields.some(isPasswordField) && <p>{NO_PASSWORD_READ_TEXT}</p>}
      </div>
    </Card>
  );
}

/** Beside the columns and beside the password boxes: HERD takes none from a table (AI-TABLE-8). */
export const NO_PASSWORD_READ_TEXT = "HERD fills no password field from a table.";

function ColumnUse({
  column,
  labels,
  isAsked,
}: {
  column: DevicePlanSourceColumn;
  labels: ReadonlyMap<string, string>;
  /** Whether the AI model made this mapping; another draft of the same table may have asked it. */
  isAsked: boolean;
}) {
  if (column.use === "held_back") {
    return <>Held back: used for nothing{isAsked && ", and not in the question to the AI model"}.</>;
  }
  if (column.use === "not_used") return <>Not used</>;
  return (
    <span className={BREAK_ANYWHERE_CLASS}>
      <Listed>
        {[
          ...(column.is_name ? [<Fragment key="the name">Name of the device</Fragment>] : []),
          ...column.fields.map((key) => <FieldName key={`field ${key}`} labels={labels} name={key} />),
        ]}
      </Listed>
    </span>
  );
}

const FieldName = ({ labels, name }: { labels: ReadonlyMap<string, string>; name: string }) => (
  <bdi>{containedText(labels.get(name) ?? name)}</bdi>
);

function Listed({ children }: { children: ReactNode[] }) {
  return children.map((child, index) => (
    <Fragment key={index}>
      {index > 0 && ", "}
      {child}
    </Fragment>
  ));
}

/** In place of Refine on a plan from a table: another mapping of the same table makes another plan. */
export function ChangeMapping({
  onChange,
  isBusy,
  where = "go back to all plans",
}: {
  onChange: (() => void) | null;
  isBusy: boolean;
  /** What to do to come to the form of a table again. */
  where?: string;
}) {
  return (
    <Card>
      <CardHeader title="Change the plan" />
      <div className="p-4 space-y-3 text-sm text-gray-700">
        {onChange === null ? (
          <p>
            A plan made from a table is not refined. Correct the table or its columns and draft again: this page does not hold the table
            of this plan, so {where} and give it again.
          </p>
        ) : (
          <>
            <p>
              Say yourself which column is which field, or correct the table, and draft again. That makes another plan; this one
              stays in the list, not confirmed.
            </p>
            <Button variant="outline" disabled={isBusy} onClick={onChange}>
              Change the columns
            </Button>
          </>
        )}
      </div>
    </Card>
  );
}

/** The lines a plan of the rest leaves out, since HERD could not tell where their values belong. */
export function UnreadLines({ lines }: { lines: readonly number[] }) {
  if (lines.length === 0) return null;
  const words = namedLines(lines);
  return (
    <p className={cn("text-sm text-gray-700", BREAK_ANYWHERE_CLASS)}>
      Not in this plan: {words} of the table, which {lines.length === 1 ? "has" : "have"} too many cells. Correct{" "}
      {lines.length === 1 ? "it" : "them"} in the table and give the table again.
    </p>
  );
}
