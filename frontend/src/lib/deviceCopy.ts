import type { Port } from "@/types/port.types";
import type { SectionDefinition } from "@/types/template.types";
import { isPlainObject } from "@/lib/loadState";
import { isolated } from "@/lib/operatorText";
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

/**
 * A template read's sections, or null when the answer is not of the
 * template's shape: no list of sections, a section that is not an object or
 * whose `fields` is present and not a list, or a field that is not an object
 * with a string `key`. Null is the unreadable template of `fieldDataForCopy`:
 * the copy leaves nothing out of that device or port (INV-LIST-20).
 */
export function copySections(template: unknown): SectionDefinition[] | null {
  const sections: unknown = isPlainObject(template)
    ? (template as { sections?: unknown }).sections
    : undefined;
  if (!Array.isArray(sections)) return null;
  for (const section of sections) {
    if (!isPlainObject(section)) return null;
    const fields: unknown = (section as { fields?: unknown }).fields;
    if (fields === undefined) continue;
    if (!Array.isArray(fields)) return null;
    for (const field of fields) {
      if (!isPlainObject(field) || typeof (field as { key?: unknown }).key !== "string") return null;
    }
  }
  return sections as SectionDefinition[];
}

/** Thrown for a ports answer the copy cannot read; `loadFailureDetail` words it as unreadable. */
export class UnreadablePortsError extends Error {
  constructor() {
    super("The ports answer is not a list of ports.");
    this.name = "UnreadablePortsError";
  }
}

/**
 * The source's ports, checked before anything is written: a list of objects,
 * each with a string `name` and `template_id` and an object `field_data`.
 * Any other answer throws `UnreadablePortsError`, so the copy writes nothing.
 */
export function portsForCopy(answer: unknown): Port[] {
  if (!Array.isArray(answer)) throw new UnreadablePortsError();
  for (const port of answer) {
    if (
      !isPlainObject(port) ||
      typeof (port as { name?: unknown }).name !== "string" ||
      typeof (port as { template_id?: unknown }).template_id !== "string" ||
      !isPlainObject((port as { field_data?: unknown }).field_data)
    ) {
      throw new UnreadablePortsError();
    }
  }
  return answer as Port[];
}

// The isolate initiators (LRI, RLI, FSI) and the one character that closes
// the innermost isolate still open (PDI).
const ISOLATE_OPENERS: ReadonlySet<string> = new Set(["\u2066", "\u2067", "\u2068"]);
const ISOLATE_CLOSER = "\u2069";

/** How many isolates `points` opens and leaves open, counted as the bidi algorithm pairs them. */
function openIsolates(points: readonly string[]): number {
  let open = 0;
  for (const point of points) {
    if (ISOLATE_OPENERS.has(point)) open++;
    else if (point === ISOLATE_CLOSER && open > 0) open--;
  }
  return open;
}

/**
 * `text` when it has at most `max` code points; otherwise its head, one U+2069
 * for each isolate the cut left open, and `...`, at most `max` code points in
 * all, so the cut never leaves operator text's direction running into the
 * rest of the toast.
 */
function cut(text: string, max: number): string {
  const points = Array.from(text);
  if (points.length <= max) return text;
  let shown = max - 3;
  let open = openIsolates(points.slice(0, shown));
  while (shown + open > max - 3) {
    shown--;
    open = openIsolates(points.slice(0, shown));
  }
  return points.slice(0, shown).join("") + ISOLATE_CLOSER.repeat(open) + "...";
}

function firstOf(items: readonly string[], shown: number, separator: string): string {
  const head = items.slice(0, shown).join(separator);
  const rest = items.length - shown;
  return rest > 0 ? `${head}${separator}and ${rest} more` : head;
}

/** One left-out key list: the port's name (null for the device itself) and the keys dropped. */
export interface DroppedKeys {
  port: string | null;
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
 * whole cut to COPY_LIST_MAX_LENGTH characters. Each port name and each key is
 * operator text, so each goes through `isolated` (CONVENTIONS, Toasts).
 */
export function droppedKeysText(entries: readonly DroppedKeys[]): string {
  const named = entries.map((entry) => {
    const label = entry.port === null ? "the device" : `port ${isolated(entry.port)}`;
    const keys = entry.keys.map((key) => isolated(key));
    return `${label}: ${firstOf(keys, COPY_KEYS_SHOWN, ", ")}`;
  });
  return cut(firstOf(named, COPY_ENTRIES_SHOWN, "; "), COPY_LIST_MAX_LENGTH);
}

/**
 * `eth0 (Unknown fields: x); eth1 (Required field missing: y); and 2 more`:
 * the first COPY_ENTRIES_SHOWN failures with their reasons, the whole cut to
 * COPY_LIST_MAX_LENGTH characters. Each port name goes through `isolated`, and
 * so does each reason: it is the server's text (`loadFailureDetail`), which
 * the server may build from operator-written field keys.
 */
export function portFailuresText(failures: readonly PortCopyFailure[]): string {
  const named = failures.map((failure) => `${isolated(failure.name)} (${isolated(failure.reason)})`);
  return cut(firstOf(named, COPY_ENTRIES_SHOWN, "; "), COPY_LIST_MAX_LENGTH);
}

/** The page's own sentence for a source answered with `field_data_withheld` true (INV-LIST-20, INV-DEV-20). */
export const COPY_WITHHELD_TEXT = "Values nested too deeply to show were not copied.";

/**
 * The toast text after the copy created the device (INV-LIST-16, INV-LIST-20).
 * With nothing left out, every port copied, and a source not answered with
 * `field_data_withheld` true, it is the plain count (`Device duplicated`,
 * `Device duplicated with N port(s)`); otherwise one sentence for the ports
 * refused, naming each with the server's reason, one for the keys left out,
 * naming each device or port with its keys, and, when `sourceWithheld` is
 * true, `COPY_WITHHELD_TEXT`: the copy sends the answered `field_data`, which
 * lacks the keys inventory withheld (INV-DEV-19).
 */
export function copyOutcomeText(outcome: {
  portCount: number;
  failures: readonly PortCopyFailure[];
  dropped: readonly DroppedKeys[];
  sourceWithheld: boolean;
}): string {
  const { portCount, failures, dropped, sourceWithheld } = outcome;
  if (failures.length === 0 && dropped.length === 0 && !sourceWithheld) {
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
  if (sourceWithheld) sentences.push(COPY_WITHHELD_TEXT);
  return sentences.join(" ");
}
