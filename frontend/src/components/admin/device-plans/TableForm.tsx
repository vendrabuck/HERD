import { useRef } from "react";
import { flushSync } from "react-dom";
import { ColumnsStep } from "@/components/admin/device-plans/ColumnsStep";
import { FieldSources } from "@/components/admin/device-plans/FieldSources";
import { EndNotice } from "@/components/admin/device-plans/PlanText";
import { Button } from "@/components/ui/Button";
import type { TableDrafting } from "@/hooks/useTableDraft";
import {
  counted,
  draftRequest,
  hasPasswordField,
  hasTable,
  plainFields,
  SEPARATOR_LABELS,
  TABLE_FILE_TYPES,
  TABLE_ROWS_MAX,
  type DraftFromTableRequest,
} from "@/lib/devicePlanTables";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlanSeparator, DevicePlanTopologyType } from "@/types/devicePlan.types";
import type { DeviceTemplate } from "@/types/template.types";

/** What a table is for, and what becomes of it, said before one is given (AI-TABLE-14). */
const TABLE_USE_TEXT =
  "Leave passwords out of the table: HERD fills no password field from it. The AI model never gets a cell. It gets the headers of the columns that are not held back, and what kind of text stands under them. The values of the columns you use are stored with the plan, which every administrator can read once it is confirmed.";

/**
 * A plan from a table, in three steps on one form: give the table, see the columns HERD read
 * and say which line holds the headers, say where each field comes from. Nothing of the table
 * is judged here: each refusal is the service's.
 */
export function TableForm({
  table,
  template,
  topologyType,
  onDraft,
  isPending,
  refusal,
  aiOffReason,
}: {
  table: TableDrafting;
  template: DeviceTemplate | null;
  topologyType: DevicePlanTopologyType;
  onDraft: (request: DraftFromTableRequest) => void;
  isPending: boolean;
  refusal: string | null;
  aiOffReason: string | null;
}) {
  const { draft } = table;
  const { columns } = draft;
  const isRead = columns !== null && template !== null;
  // With no provider only a mapping by hand works, and it asks no model.
  const mappedBy = aiOffReason === null ? draft.mappedBy : "person";
  const request = !isRead ? null : draftRequest(draft, template, topologyType, mappedBy);
  const hold = draft.isHeaderNamed
    ? mappedBy === "person" && draft.nameColumn === null
      ? "Choose the column that holds the name of each device first."
      : null
    : "Say first which line holds the headers.";

  return (
    <>
      <GivenTable table={table} template={template} disabled={isPending} />
      {isRead && (
        <>
          <ColumnsStep table={table} columns={columns} templateId={template.id} mappedBy={mappedBy} disabled={isPending} />
          <FieldSources
            draft={draft}
            onChange={table.change}
            columns={columns.columns}
            fields={plainFields(template)}
            hasPassword={hasPasswordField(template)}
            mappedBy={mappedBy}
            aiOffReason={aiOffReason}
            disabled={isPending}
          />
        </>
      )}
      {/* Also when the template is gone by now, and the columns with it: that can be what it says. */}
      {refusal && <EndNotice>{refusal}</EndNotice>}
      {isRead && (
        <div className="flex items-center gap-3">
          <Button
            disabled={request === null || hold !== null || isPending || table.isReading}
            aria-busy={isPending}
            aria-describedby="table-draft-hint"
            onClick={() => request !== null && onDraft(request)}
          >
            {isPending ? "Drafting..." : "Draft plan"}
          </Button>
          <p id="table-draft-hint" role="status" className="text-sm text-gray-600">
            {isPending ? pendingText(mappedBy === "assistant") : (hold ?? "Nothing is created until you confirm the plan.")}
          </p>
        </div>
      )}
    </>
  );
}

const pendingText = (isModelAsked: boolean) =>
  `${isModelAsked ? "The AI model and the check against the inventory" : "The check against the inventory"} can take several minutes. You can look at another plan meanwhile; a plan that is made will be in the list below.`;

/** The table itself: pasted, or a file, which then stands in place of the box. */
function GivenTable({ table, template, disabled }: { table: TableDrafting; template: DeviceTemplate | null; disabled: boolean }) {
  const { draft } = table;
  const input = useRef<HTMLInputElement>(null);
  const box = useRef<HTMLTextAreaElement>(null);
  const removeFile = () => {
    // The button goes with the file, and the box that comes in its place takes the focus.
    flushSync(() => table.give({ file: null }));
    box.current?.focus();
  };
  return (
    <div className="space-y-3">
      <div>
        <label htmlFor="plan-table" className="block text-sm font-medium text-gray-700 mb-1">
          Table
        </label>
        <p id="plan-table-hint" className="text-xs text-gray-600 mb-1">
          Up to {TABLE_ROWS_MAX} devices, one on each line: paste them from a spreadsheet, or choose a CSV file.
        </p>
        <p id="plan-table-use" className="text-xs text-amber-800 mb-1">
          {TABLE_USE_TEXT}
        </p>
        {draft.file === null ? (
          <textarea
            ref={box}
            id="plan-table"
            rows={8}
            value={draft.text}
            disabled={disabled || table.isOpening}
            spellCheck={false}
            autoComplete="off"
            wrap="off"
            aria-describedby="plan-table-use plan-table-hint"
            onChange={(e) => table.give({ text: e.target.value })}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm font-mono focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100"
          />
        ) : (
          <div className="flex flex-wrap items-center gap-3 rounded-lg border border-gray-300 px-3 py-2 text-sm text-gray-900">
            <span className={BREAK_ANYWHERE_CLASS}>
              File: <bdi>{containedText(draft.file.name)}</bdi>, {counted(draft.file.bytes.size, "byte")}
            </span>
            <Button variant="ghost" size="sm" disabled={disabled} onClick={removeFile}>
              Remove the file
            </Button>
          </div>
        )}
      </div>
      {table.fileRefusal && <EndNotice>{table.fileRefusal}</EndNotice>}
      <div className="flex flex-wrap items-end gap-3">
        <input
          ref={input}
          type="file"
          accept={TABLE_FILE_TYPES}
          aria-label="CSV file"
          tabIndex={-1}
          disabled={disabled}
          className="sr-only"
          onChange={(e) => {
            const file = e.target.files?.[0];
            // The box lets go of the file, so the same one can be chosen again after a change.
            e.target.value = "";
            if (file) void table.chooseFile(file);
          }}
        />
        <Button variant="outline" disabled={disabled} onClick={() => input.current?.click()}>
          Choose a file
        </Button>
        <div>
          <label htmlFor="plan-separator" className="block text-sm font-medium text-gray-700 mb-1">
            Separator
          </label>
          <select
            id="plan-separator"
            value={draft.separator ?? ""}
            disabled={disabled}
            onChange={(e) => table.give({ separator: e.target.value === "" ? null : (e.target.value as DevicePlanSeparator) })}
            className="border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100"
          >
            <option value="">HERD finds it</option>
            {Object.entries(SEPARATOR_LABELS).map(([separator, label]) => (
              <option key={separator} value={separator}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <Button
          variant={draft.columns === null ? "primary" : "outline"}
          disabled={disabled || table.isReading || table.isOpening || template === null || !hasTable(draft)}
          aria-busy={table.isReading}
          onClick={() => template !== null && void table.readColumns(template.id, null)}
        >
          {table.isReading ? "Reading..." : draft.columns === null ? "Read the columns" : "Read the columns again"}
        </Button>
        <Button variant="ghost" disabled={disabled} onClick={table.forget}>
          Start over
        </Button>
      </div>
      {table.isOpening && <p role="status" className="text-sm text-gray-600">Opening the file...</p>}
      {template === null && <p className="text-sm text-gray-600">Select a template first: HERD needs its fields to read the columns.</p>}
      {table.refusal && <EndNotice key={table.refusal}>{table.refusal}</EndNotice>}
    </div>
  );
}
