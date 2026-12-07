import { ownValue } from "@/lib/ownValue";
import { definedFieldTypes, isPasswordType } from "@/lib/untypedFieldKeys";
import type { SectionDefinition } from "@/types/template.types";

interface DynamicFieldRendererProps {
  sections: SectionDefinition[];
  fieldData: Record<string, unknown>;
  onChange?: (fieldData: Record<string, unknown>) => void;
  readOnly?: boolean;
}

export function DynamicFieldRenderer({
  sections,
  fieldData,
  onChange,
  readOnly,
}: DynamicFieldRendererProps) {
  const update = (key: string, value: unknown) => {
    onChange?.({ ...fieldData, [key]: value });
  };
  // The display rule's classification (INV-DEV-18, `fieldValueText`): a key
  // either of whose definitions counts as `password`, and a field whose type
  // is missing or unknown, gets the password input, never a text input that
  // shows the value in clear and never no input at all.
  const types = definedFieldTypes(sections);

  return (
    <div className="space-y-4">
      {sections.map((section) => (
        <fieldset key={section.name} className="space-y-2">
          <legend className="text-sm font-semibold text-gray-700">
            {section.name}
          </legend>
          {section.fields.map((field) => {
            const value = ownValue(fieldData, field.key) ?? field.default ?? "";
            const kind = isPasswordType(types.get(field.key)) ? "password" : field.type;
            return (
              <div key={field.key}>
                <label
                  htmlFor={`field-${field.key}`}
                  className="block text-sm text-gray-600 mb-0.5"
                >
                  {field.label}
                  {field.required && (
                    <span className="text-red-500 ml-0.5">*</span>
                  )}
                </label>

                {kind === "string" && (
                  <input
                    id={`field-${field.key}`}
                    type="text"
                    value={String(value ?? "")}
                    onChange={(e) => update(field.key, e.target.value)}
                    required={field.required}
                    disabled={readOnly}
                    className="w-full border border-gray-300 rounded px-2 py-1 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-50 disabled:text-gray-500"
                  />
                )}

                {kind === "password" && readOnly && (
                  <span
                    id={`field-${field.key}`}
                    className="block w-full border border-gray-300 rounded px-2 py-1 text-sm bg-gray-50 text-gray-500"
                  >
                    ********
                  </span>
                )}

                {kind === "password" && !readOnly && (
                  <input
                    id={`field-${field.key}`}
                    type="password"
                    value={String(value ?? "")}
                    onChange={(e) => update(field.key, e.target.value)}
                    placeholder="password"
                    required={field.required}
                    className="w-full border border-gray-300 rounded px-2 py-1 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                  />
                )}

                {kind === "number" && (
                  <input
                    id={`field-${field.key}`}
                    type="number"
                    value={value === "" ? "" : Number(value)}
                    onChange={(e) =>
                      update(
                        field.key,
                        e.target.value === "" ? "" : Number(e.target.value),
                      )
                    }
                    required={field.required}
                    disabled={readOnly}
                    className="w-full border border-gray-300 rounded px-2 py-1 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-50 disabled:text-gray-500"
                  />
                )}

                {kind === "boolean" && (
                  <input
                    id={`field-${field.key}`}
                    type="checkbox"
                    checked={Boolean(value)}
                    onChange={(e) => update(field.key, e.target.checked)}
                    disabled={readOnly}
                    className="rounded"
                  />
                )}

                {kind === "dropdown" && (
                  <select
                    id={`field-${field.key}`}
                    value={String(value ?? "")}
                    onChange={(e) => update(field.key, e.target.value)}
                    required={field.required}
                    disabled={readOnly}
                    className="w-full border border-gray-300 rounded px-2 py-1 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-50 disabled:text-gray-500"
                  >
                    <option value="">Select...</option>
                    {field.options?.map((opt) => (
                      <option key={opt} value={opt}>
                        {opt}
                      </option>
                    ))}
                  </select>
                )}
              </div>
            );
          })}
        </fieldset>
      ))}
    </div>
  );
}
