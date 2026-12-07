import type { FieldType, SectionDefinition } from "@/types/template.types";

/**
 * The field types a template may give a field other than `password`, the same
 * list as inventory's `NON_PASSWORD_FIELD_TYPES` in
 * `services/common/herd_common/field_masking.py` (INV-RED-4). A field whose type
 * is `password`, is missing, or is any other value counts as a password field.
 * `src/test/lib/fieldValueText.test.ts` fails when the two lists differ.
 */
export const NON_PASSWORD_FIELD_TYPES = [
  "string",
  "number",
  "boolean",
  "dropdown",
] as const satisfies readonly Exclude<FieldType, "password">[];

/** What the pages show in place of a value they do not show in clear. */
export const MASKED_FIELD_VALUE = "********";

const NON_PASSWORD: ReadonlySet<unknown> = new Set(NON_PASSWORD_FIELD_TYPES);

/** True unless `fieldType` is one of `NON_PASSWORD_FIELD_TYPES`. */
export function isPasswordType(fieldType: unknown): boolean {
  return !NON_PASSWORD.has(fieldType);
}

/**
 * Each field key the template's sections define, with the field's type, read as
 * inventory's `defined_field_types` reads them: a malformed section or field,
 * and a key that is not a non-empty string, define nothing, and a key defined
 * twice keeps the type of its first definition that counts as `password`
 * (`isPasswordType`), so a second definition cannot unmask it. A Map, so a key
 * named like an inherited member (`constructor`) is only ever its own entry.
 */
export function definedFieldTypes(sections: unknown): Map<string, unknown> {
  const types = new Map<string, unknown>();
  if (!Array.isArray(sections)) return types;
  for (const section of sections) {
    if (!section || typeof section !== "object" || Array.isArray(section)) continue;
    const fields: unknown = (section as { fields?: unknown }).fields;
    if (!Array.isArray(fields)) continue;
    for (const field of fields) {
      if (!field || typeof field !== "object" || Array.isArray(field)) continue;
      const { key, type } = field as { key?: unknown; type?: unknown };
      if (typeof key !== "string" || !key) continue;
      if (types.has(key) && isPasswordType(types.get(key))) continue;
      types.set(key, type);
    }
  }
  return types;
}

/**
 * THE text a page shows for the value stored under `key` of a device's or a
 * port's `field_data`, for every role (INV-DEV-13, INV-PORT-11). `types` is
 * `definedFieldTypes` of the row's template's sections, or null when that
 * template is not loaded (its read failed, is still pending, or it is not in
 * the loaded list).
 *
 * - An empty value (missing, null, or the empty string) shows `-`.
 * - Any other value shows in clear only when `types` defines `key` with one of
 *   `NON_PASSWORD_FIELD_TYPES`: a stored boolean under a `boolean` field as
 *   `Yes` or `No`; every other value as stored, whatever the field's type (a
 *   field retyped from `string` to `boolean` that still holds `"false"` shows
 *   `false`, never `Yes`): an object or a list as `JSON.stringify` of it, any
 *   other value as `String(value)`.
 * - Every other value shows as `MASKED_FIELD_VALUE`: a password field, a field
 *   whose type is missing or unknown, a key the template does not define, and
 *   any value of a row whose template is not loaded.
 *
 * This is inventory's INV-RED-4 classification without its dynamic-template
 * exception (a key a dynamic template does not define is a recipe's returned
 * attribute, answered in clear): the device page lists no such key on a
 * dynamic instance (INV-DEV-17), and a port's template is never dynamic, so
 * the page never shows in clear a value a non-admin read would mask.
 */
export function fieldValueText(
  types: ReadonlyMap<string, unknown> | null,
  key: string,
  value: unknown,
): string {
  if (value === undefined || value === null || value === "") return "-";
  if (types === null || !types.has(key)) return MASKED_FIELD_VALUE;
  const fieldType = types.get(key);
  if (isPasswordType(fieldType)) return MASKED_FIELD_VALUE;
  if (fieldType === "boolean" && typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "object") return JSON.stringify(value);
  return String(value);
}

/**
 * The keys of a device's stored `field_data` that its template does not define
 * as a field, in sorted order: a field renamed, re-cased, or removed after the
 * value was stored, or a key never in any template. Inventory treats such a
 * value as password-typed (INV-RED-4), so the device page shows it masked like a
 * password field and lets an admin remove it (INV-DEV-17).
 */
export function untypedFieldKeys(
  fieldData: Readonly<Record<string, unknown>>,
  sections: readonly SectionDefinition[],
): string[] {
  const defined = new Set<string>();
  for (const section of sections) {
    for (const field of section.fields ?? []) defined.add(field.key);
  }
  return Object.keys(fieldData)
    .filter((key) => !defined.has(key))
    .sort();
}

/** `fieldData` without its own entry under `key`, every other own entry kept. */
export function withoutFieldKey(
  fieldData: Readonly<Record<string, unknown>>,
  key: string,
): Record<string, unknown> {
  return Object.fromEntries(Object.entries(fieldData).filter(([k]) => k !== key));
}
