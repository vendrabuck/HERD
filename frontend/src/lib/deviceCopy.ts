import type { SectionDefinition } from "@/types/template.types";
import { untypedFieldKeys, withoutFieldKey } from "@/lib/untypedFieldKeys";

/** The most keys the Duplicate toast names for one device or port before "and N more". */
export const COPY_KEYS_SHOWN = 3;

/** The most devices, ports, or port failures one Duplicate toast list names before "and N more". */
export const COPY_ENTRIES_SHOWN = 3;

/** The most characters (code points) of one list in the Duplicate toast; past it the list is cut with "...". */
export const COPY_LIST_MAX_LENGTH = 300;

/**
 * The `field_data` a copy sends for one device or port, and the keys it leaves
 * out (INV-LIST-20). A create refuses every key the template does not define
 * (INV-FIELD-1, compared exactly), so the copy drops each key
 * `untypedFieldKeys` names against the template's sections, sorted, and keeps
 * every other own entry as stored. `sections` is null when the template could
 * not be read: the copy then drops nothing and sends the values as stored, so
 * inventory's own check judges them and any refusal is reported with its
 * reason, instead of a guess at which keys the template defines.
 */
export function fieldDataForCopy(
  fieldData: Readonly<Record<string, unknown>>,
  sections: readonly SectionDefinition[] | null,
): { fieldData: Record<string, unknown>; dropped: string[] } {
  if (sections === null) return { fieldData: { ...fieldData }, dropped: [] };
  const dropped = untypedFieldKeys(fieldData, sections);
  let kept: Record<string, unknown> = { ...fieldData };
  for (const key of dropped) kept = withoutFieldKey(kept, key);
  return { fieldData: kept, dropped };
}

function cut(text: string, max: number): string {
  const points = Array.from(text);
  return points.length <= max ? text : points.slice(0, max - 3).join("") + "...";
}

function firstOf(items: readonly string[], shown: number, separator: string): string {
  const head = items.slice(0, shown).join(separator);
  const rest = items.length - shown;
  return rest > 0 ? `${head}${separator}and ${rest} more` : head;
}

/** One left-out key list of a device or port: its label and the keys dropped. */
export interface DroppedKeys {
  label: string;
  keys: readonly string[];
}

/** One port the copy could not create: its name and the reason. */
export interface PortCopyFailure {
  name: string;
  reason: string;
}

/**
 * `the device: a, b, c, and 2 more; port eth0: x; and 4 more`: the first
 * COPY_ENTRIES_SHOWN entries, each naming its first COPY_KEYS_SHOWN keys, the
 * whole cut to COPY_LIST_MAX_LENGTH characters.
 */
export function droppedKeysText(entries: readonly DroppedKeys[]): string {
  const named = entries.map(
    (entry) => `${entry.label}: ${firstOf(entry.keys, COPY_KEYS_SHOWN, ", ")}`,
  );
  return cut(firstOf(named, COPY_ENTRIES_SHOWN, "; "), COPY_LIST_MAX_LENGTH);
}

/**
 * `eth0 (Unknown fields: x); eth1 (Required field missing: y); and 2 more`:
 * the first COPY_ENTRIES_SHOWN failures with their reasons, the whole cut to
 * COPY_LIST_MAX_LENGTH characters.
 */
export function portFailuresText(failures: readonly PortCopyFailure[]): string {
  const named = failures.map((failure) => `${failure.name} (${failure.reason})`);
  return cut(firstOf(named, COPY_ENTRIES_SHOWN, "; "), COPY_LIST_MAX_LENGTH);
}

/**
 * The toast text after the copy created the device (INV-LIST-16, INV-LIST-20).
 * With nothing left out and every port copied it is the plain count
 * (`Device duplicated`, `Device duplicated with N port(s)`); otherwise one
 * sentence for the ports refused, naming each with the server's reason, and
 * one for the keys left out, naming each device or port with its keys.
 */
export function copyOutcomeText(outcome: {
  portCount: number;
  failures: readonly PortCopyFailure[];
  dropped: readonly DroppedKeys[];
}): string {
  const { portCount, failures, dropped } = outcome;
  if (failures.length === 0 && dropped.length === 0) {
    return portCount > 0 ? `Device duplicated with ${portCount} port(s)` : "Device duplicated";
  }
  const sentences = [
    failures.length > 0
      ? `Device duplicated, but ${failures.length} of ${portCount} port(s) failed to copy: ${portFailuresText(failures)}.`
      : portCount > 0
        ? `Device duplicated with ${portCount} port(s).`
        : "Device duplicated.",
  ];
  if (dropped.length > 0) {
    sentences.push(`Values with no template field were left out: ${droppedKeysText(dropped)}.`);
  }
  return sentences.join(" ");
}
