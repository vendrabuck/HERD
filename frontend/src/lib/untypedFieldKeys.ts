import type { SectionDefinition } from "@/types/template.types";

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
