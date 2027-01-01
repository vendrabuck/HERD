import { useId } from "react";
import { NO_PASSWORD_READ_TEXT } from "@/components/admin/device-plans/PlanSource";
import { withFieldColumn, withFieldValue, type Mapper, type PlainField, type TableDraft } from "@/lib/devicePlanTables";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import { cn } from "@/lib/cn";
import type { DevicePlanTableColumn } from "@/types/devicePlan.types";

const BOX_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100";

/**
 * Where each field of the template comes from: a column the assistant finds or the person
 * picks, or one value typed for every device (AI-TABLE-17). A password field has no place
 * here. A field has one column at most, by the shape of the form.
 */
export function FieldSources({
  draft,
  onChange,
  columns,
  fields,
  hasPassword,
  mappedBy,
  aiOffReason,
  disabled,
}: {
  draft: TableDraft;
  onChange: (draft: TableDraft) => void;
  columns: readonly DevicePlanTableColumn[];
  fields: readonly PlainField[];
  hasPassword: boolean;
  mappedBy: Mapper;
  aiOffReason: string | null;
  disabled: boolean;
}) {
  const usable = columns.filter((column) => !draft.heldBack.has(column.number));
  const mapper = (who: Mapper, label: string, isOff = false) => (
    <label className="flex items-center gap-2">
      <input
        type="radio"
        name="plan-mapper"
        checked={mappedBy === who}
        disabled={disabled || isOff}
        onChange={() => onChange({ ...draft, mappedBy: who })}
      />
      {label}
    </label>
  );
  return (
    <section aria-labelledby="plan-fields" className="border-t border-gray-200 pt-4 space-y-3 text-sm text-gray-700">
      <h3 id="plan-fields" className="text-sm font-semibold text-gray-900">
        Fields of the template
      </h3>
      <fieldset className="space-y-2">
        <legend className="font-medium text-gray-900">Who says which column is which field?</legend>
        {mapper("assistant", "The AI model. You read its answer before anything is created.", aiOffReason !== null)}
        {mapper("person", "I do. No AI model is asked.")}
        {aiOffReason && <p className="text-gray-600">{aiOffReason}</p>}
      </fieldset>
      {mappedBy === "person" && (
        <ColumnPicker
          label="Name of the device"
          none="Select a column..."
          columns={usable}
          value={draft.nameColumn}
          onPick={(nameColumn) => onChange({ ...draft, nameColumn })}
          disabled={disabled}
        />
      )}
      {fields.length > 0 && (
        <p>
          Type a value below only where every device has the same one and no column holds it. It is stored as plain text, so never type a
          password here.
        </p>
      )}
      <div className="grid sm:grid-cols-2 gap-4">
        {fields.map((field) => {
          const column = mappedBy === "person" ? (draft.columnOf.get(field.key) ?? null) : null;
          return (
            <div key={field.key} className="space-y-2">
              {mappedBy === "person" && (
                <ColumnPicker
                  label={field.label}
                  none="No column"
                  columns={usable}
                  value={column}
                  onPick={(picked) => onChange(withFieldColumn(draft, field.key, picked))}
                  disabled={disabled}
                />
              )}
              {column === null && (
                <FieldValue
                  label={field.label}
                  value={draft.fill.get(field.key) ?? ""}
                  onChange={(value) => onChange(withFieldValue(draft, field.key, value))}
                  disabled={disabled}
                />
              )}
            </div>
          );
        })}
      </div>
      {hasPassword && <p>{NO_PASSWORD_READ_TEXT} You type the passwords of the template when you review the plan.</p>}
    </section>
  );
}

const LABEL_CLASS = cn("block text-sm font-medium text-gray-700 mb-1", BREAK_ANYWHERE_CLASS);

function FieldValue({ label, value, onChange, disabled }: { label: string; value: string; onChange: (value: string) => void; disabled: boolean }) {
  const id = useId();
  return (
    <div>
      <label htmlFor={id} className={LABEL_CLASS}>
        <bdi>{containedText(label)}</bdi>, the same for every device
      </label>
      <input id={id} type="text" autoComplete="off" value={value} disabled={disabled} onChange={(e) => onChange(e.target.value)} className={BOX_CLASS} />
    </div>
  );
}

function ColumnPicker({
  label,
  none,
  columns,
  value,
  onPick,
  disabled,
}: {
  label: string;
  none: string;
  columns: readonly DevicePlanTableColumn[];
  value: number | null;
  onPick: (column: number | null) => void;
  disabled: boolean;
}) {
  const id = useId();
  return (
    <div>
      <label htmlFor={id} className={LABEL_CLASS}>
        <bdi>{containedText(label)}</bdi>, from column
      </label>
      <select
        id={id}
        value={value ?? ""}
        disabled={disabled}
        onChange={(e) => onPick(e.target.value === "" ? null : Number(e.target.value))}
        className={BOX_CLASS}
      >
        <option value="">{none}</option>
        {columns.map((column) => (
          <option key={column.number} value={column.number}>
            {column.number}: {isolated(column.header)}
            {column.held_back !== null && " (HERD holds it back)"}
          </option>
        ))}
      </select>
    </div>
  );
}
