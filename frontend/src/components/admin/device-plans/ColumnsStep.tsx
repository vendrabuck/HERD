import { useEffect, useRef, useState } from "react";
import { PlanNotice } from "@/components/admin/device-plans/PlanText";
import { StoredText } from "@/components/admin/device-plans/StoredText";
import { Button } from "@/components/ui/Button";
import type { TableDrafting } from "@/hooks/useTableDraft";
import { counted, HELD_BACK_LABELS, shapesText, tableFacts, withHeldBack, type DraftTemplate, type Mapper } from "@/lib/devicePlanTables";
import type { DevicePlanTableColumn, DevicePlanTableColumns } from "@/types/devicePlan.types";

/**
 * What HERD read in the table, before the assistant is asked: each column with what the
 * assistant would get of it, and the line HERD took for the headers, which is a guess until
 * the person says which line holds them (AI-TABLE-15, AI-TABLE-16).
 */
export function ColumnsStep({
  table,
  columns,
  template,
  mappedBy,
  disabled,
}: {
  table: TableDrafting;
  columns: DevicePlanTableColumns;
  template: DraftTemplate;
  mappedBy: Mapper;
  disabled: boolean;
}) {
  const heading = useRef<HTMLHeadingElement>(null);
  const { takeFocus } = table;
  useEffect(() => {
    if (takeFocus()) heading.current?.focus();
  }, [takeFocus, columns]);
  const { facts, warnings } = tableFacts(columns);
  return (
    <section aria-labelledby="plan-columns" className="border-t border-gray-200 pt-4 space-y-4">
      <div>
        <h3 id="plan-columns" ref={heading} tabIndex={-1} className="text-sm font-semibold text-gray-900 focus:outline-none">
          Columns HERD read
        </h3>
        <p className="text-sm text-gray-700">{facts.join(" ")}</p>
      </div>
      {warnings.length > 0 && (
        <PlanNotice tone="warning">
          <ul role="list" className="space-y-1">
            {warnings.map((warning) => (
              <li key={warning}>{warning}</li>
            ))}
          </ul>
        </PlanNotice>
      )}
      <HeaderLine table={table} columns={columns} template={template} disabled={disabled} />
      <p className="text-sm text-gray-700">
        {mappedBy === "assistant"
          ? "The assistant gets the names of the template's fields, and of each column its number and what the last column here says. It gets nothing else of the table."
          : "You say below which column is which field, so no AI model is asked for this plan."}
      </p>
      <div className="overflow-x-auto">
        <table aria-label="Columns HERD read" className="w-full text-sm text-left">
          <thead className="bg-gray-50 text-gray-600 text-xs uppercase">
            <tr>
              <th scope="col" className="px-3 py-2">Column</th>
              <th scope="col" className="px-3 py-2">Header</th>
              <th scope="col" className="px-3 py-2">Hold back</th>
              <th scope="col" className="px-3 py-2">{mappedBy === "assistant" ? "What the assistant gets" : "Kinds of text in its first cells"}</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-200">
            {columns.columns.map((column) => (
              <ColumnRow
                key={column.number}
                column={column}
                isMarked={table.draft.heldBack.has(column.number)}
                onMark={(isHeld) => table.change((draft) => withHeldBack(draft, column.number, isHeld))}
                isAsked={mappedBy === "assistant"}
                disabled={disabled}
              />
            ))}
          </tbody>
        </table>
      </div>
    </section>
  );
}

function ColumnRow({
  column,
  isMarked,
  onMark,
  isAsked,
  disabled,
}: {
  column: DevicePlanTableColumn;
  isMarked: boolean;
  onMark: (isHeld: boolean) => void;
  isAsked: boolean;
  disabled: boolean;
}) {
  const why = isMarked ? "marked" : column.held_back;
  return (
    <tr className="align-top">
      <th scope="row" className="px-3 py-2 font-normal text-gray-600">{column.number}</th>
      <td className="px-3 py-2">
        <StoredText>{column.header}</StoredText>
        {column.trimmed > 0 && <p className="mt-1 text-xs text-gray-600">Spaces removed at the ends of {counted(column.trimmed, "cell")}.</p>}
      </td>
      <td className="px-3 py-2">
        {/* One that HERD holds back has no box to open it with: only a mapping by hand can use it. */}
        {(isMarked || column.held_back === null) && (
          <label className="inline-flex items-center gap-2 text-gray-700">
            <input type="checkbox" checked={isMarked} disabled={disabled} onChange={(e) => onMark(e.target.checked)} />
            <span>
              Hold back<span className="sr-only"> column {column.number}</span>
            </span>
          </label>
        )}
        {!isMarked && column.held_back !== null && <span className="text-gray-700">By HERD</span>}
      </td>
      <td className="px-3 py-2 text-gray-700">
        {why !== null ? (
          <>{isAsked ? "Nothing" : "Not shown"}: {HELD_BACK_LABELS[why]}.</>
        ) : isAsked ? (
          <>
            The header, and the kinds of text in its first cells: {shapesText(column.shapes)}
          </>
        ) : (
          shapesText(column.shapes)
        )}
      </td>
    </tr>
  );
}

type Answer = "shown" | "other" | "none";

/**
 * Which line holds the headers, in the person's word alone (AI-TABLE-13). Another line, or
 * none, is read before it counts, since it changes what every column is.
 */
function HeaderLine({
  table,
  columns,
  template,
  disabled,
}: {
  table: TableDrafting;
  columns: DevicePlanTableColumns;
  template: DraftTemplate;
  disabled: boolean;
}) {
  const [asked, setAsked] = useState<"other" | "none" | null>(null);
  const [line, setLine] = useState("");
  // The line asked for was read, so it is the one shown now.
  const [read, setRead] = useState(columns);
  if (read !== columns) {
    setRead(columns);
    setAsked(null);
    setLine("");
  }
  const shown = columns.header_line;
  const picked: Answer | null = asked ?? (table.draft.isHeaderNamed ? "shown" : null);
  const isOff = disabled || table.isReading;
  const named = asked === "none" ? 0 : Number(line);
  const isLine = asked === "none" || (/^[0-9]+$/.test(line) && named > 0 && Number.isSafeInteger(named));
  const radio = (answer: Answer, label: string, onPick: () => void) => (
    <label className="flex items-center gap-2">
      <input type="radio" name="plan-header-line" checked={picked === answer} disabled={isOff} onChange={onPick} />
      {label}
    </label>
  );
  const other = (answer: "other" | "none") => () => {
    setAsked(answer);
    // Until that line was read, no draft is made with the one shown.
    table.change((draft) => ({ ...draft, isHeaderNamed: false }));
  };
  return (
    <fieldset className="text-sm text-gray-700 space-y-2">
      <legend className="font-medium text-gray-900">Which line of the table holds the headers?</legend>
      <p>
        {table.draft.isHeaderNamed
          ? shown === 0
            ? "You said that the table has no headers."
            : `You said that line ${shown} holds them.`
          : shown === 0
            ? "The columns below are shown without headers."
            : !table.draft.isGuess
              ? `The headers below are the cells of line ${shown}, which you named before.`
              : `HERD took line ${shown}, the first that is not empty, and shows its cells as the headers below. That is a guess: HERD cannot know it.`}
      </p>
      {radio("shown", shown === 0 ? "None: every line is a device, as shown below" : `Line ${shown}, as shown below`, () => {
        setAsked(null);
        table.change((draft) => ({ ...draft, isHeaderNamed: true }));
      })}
      {radio("other", "Another line", other("other"))}
      {shown !== 0 && radio("none", "None: every line is a device", other("none"))}
      {asked !== null && (
        <div className="flex flex-wrap items-center gap-2">
          {asked === "other" && (
            <input
              inputMode="numeric"
              aria-label="Number of the line that holds the headers"
              value={line}
              disabled={isOff}
              onChange={(e) => setLine(e.target.value.trim())}
              className="w-24 border border-gray-300 rounded-lg px-3 py-1.5 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100"
            />
          )}
          <Button
            variant="outline"
            size="sm"
            disabled={isOff || !isLine}
            aria-busy={table.isReading}
            onClick={() => void table.readColumns(template, named)}
          >
            {asked === "none" ? "Read the table without headers" : "Read the columns with this line"}
          </Button>
        </div>
      )}
    </fieldset>
  );
}
