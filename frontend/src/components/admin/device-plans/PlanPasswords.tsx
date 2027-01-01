import { useId, useRef, useState } from "react";
import { NO_PASSWORD_READ_TEXT } from "@/components/admin/device-plans/PlanSource";
import { PASSWORD_MANAGER_OPT_OUT } from "@/components/admin/secretFieldGuards";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { acceptedRows, waitingFields, type TypedPasswords } from "@/lib/devicePlans";
import { cn } from "@/lib/cn";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import type { DevicePlan, DevicePlanField, DevicePlanRow } from "@/types/devicePlan.types";

/**
 * One box for each password field the plan waits for, for every device, and boxes of its
 * own for a device that has another password. No box cuts what is typed or pasted: the service
 * refuses one that is too long. What is typed lives in the state of the
 * review, which hands it to one confirm and forgets it (AI-PLAN-22). No form is around the
 * boxes: Enter in one confirms nothing.
 */
export function PlanPasswords({
  plan,
  typed,
  onChange,
  disabled,
}: {
  plan: DevicePlan;
  typed: TypedPasswords;
  onChange: (typed: TypedPasswords) => void;
  disabled: boolean;
}) {
  const [picked, setPicked] = useState("");
  const chooser = useRef<HTMLSelectElement>(null);
  const fields = waitingFields(plan);
  if (fields.length === 0) return null;
  const rows = acceptedRows(plan);
  const withOwn = rows.filter((row) => typed.own.has(row.number));
  const others = rows.filter((row) => !typed.own.has(row.number));

  const setOwn = (number: number, values: ReadonlyMap<string, string> | null) => {
    const own = new Map(typed.own);
    if (values === null) own.delete(number);
    else own.set(number, values);
    onChange({ ...typed, own });
  };

  return (
    <Card>
      <CardHeader title="Passwords" />
      <div className="p-4 space-y-4">
        <p className="text-sm text-gray-600">
          The template asks for these. They are stored with the devices the confirm creates, and nowhere else: never
          with the plan, and never sent to the AI model. Type them again if the confirm is refused.
          {plan.source_table !== undefined && ` ${NO_PASSWORD_READ_TEXT}`}
        </p>
        {others.length > 0 && (
          <div className="grid sm:grid-cols-2 gap-4">
            {fields.map((field) => (
              <PasswordBox
                key={field.key}
                field={field}
                whose={withOwn.length === 0 ? "every device" : "every other device"}
                value={typed.all.get(field.key) ?? ""}
                disabled={disabled}
                onChange={(value) => onChange({ ...typed, all: new Map(typed.all).set(field.key, value) })}
              />
            ))}
          </div>
        )}
        {withOwn.map((row) => {
          const values = typed.own.get(row.number) ?? new Map<string, string>();
          return (
            <div key={row.number} className="border-t border-gray-200 pt-4 space-y-2">
              <div className="grid sm:grid-cols-2 gap-4">
                {fields.map((field, index) => (
                  <PasswordBox
                    key={field.key}
                    // Mounted by Add, whose button is off again: the box takes the focus.
                    autoFocus={index === 0}
                    field={field}
                    whose={row}
                    value={values.get(field.key) ?? ""}
                    disabled={disabled}
                    onChange={(value) => setOwn(row.number, new Map(values).set(field.key, value))}
                  />
                ))}
              </div>
              <Button
                variant="ghost"
                size="sm"
                disabled={disabled}
                aria-label={`Use the shared password for row ${row.number}: ${row.name}`}
                onClick={() => {
                  setOwn(row.number, null);
                  chooser.current?.focus();
                }}
              >
                Use the shared password
              </Button>
            </div>
          );
        })}
        {rows.length > 1 && (
          <div className="flex flex-wrap items-end gap-2 border-t border-gray-200 pt-4">
            <div>
              <label htmlFor="plan-own-password" className="block text-sm font-medium text-gray-700 mb-1">
                A device with a password of its own
              </label>
              <select
                id="plan-own-password"
                ref={chooser}
                value={picked}
                disabled={disabled}
                onChange={(e) => setPicked(e.target.value)}
                className="border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white max-w-md focus:outline-none focus:ring-2 focus:ring-blue-500"
              >
                <option value="">Select a device...</option>
                {others.map((row) => (
                  <option key={row.number} value={row.number}>
                    {/* Two names can read alike here, where spaces collapse; two rows have two numbers. */}
                    Row {row.number}: {isolated(row.name)}
                  </option>
                ))}
              </select>
            </div>
            <Button
              variant="outline"
              disabled={disabled || picked === ""}
              onClick={() => {
                setOwn(Number(picked), new Map());
                setPicked("");
              }}
            >
              Add
            </Button>
          </div>
        )}
      </div>
    </Card>
  );
}

function PasswordBox({
  field,
  whose,
  value,
  disabled,
  autoFocus,
  onChange,
}: {
  field: DevicePlanField;
  /** A device of its own, by its row, since two names can read alike; or the words for the rest. */
  whose: DevicePlanRow | string;
  value: string;
  disabled: boolean;
  autoFocus?: boolean;
  onChange: (value: string) => void;
}) {
  const id = useId();
  return (
    <div>
      <label htmlFor={id} className={cn("block text-sm font-medium text-gray-700 mb-1", BREAK_ANYWHERE_CLASS)}>
        <bdi>{containedText(field.label)}</bdi> for{" "}
        {typeof whose === "string" ? (
          whose
        ) : (
          <>
            row {whose.number}: <bdi className="whitespace-pre-wrap">{whose.name}</bdi>
          </>
        )}
      </label>
      <input
        id={id}
        type="password"
        placeholder="password"
        value={value}
        disabled={disabled}
        autoFocus={autoFocus}
        onChange={(e) => onChange(e.target.value)}
        {...PASSWORD_MANAGER_OPT_OUT}
        className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100"
      />
    </div>
  );
}
