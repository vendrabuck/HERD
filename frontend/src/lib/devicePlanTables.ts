import { planFailureText } from "@/lib/devicePlans";
import { hasFields, isListOf, isString, responseDetail, type FieldCheck } from "@/lib/errors";
import { ownValue } from "@/lib/ownValue";
import { definedFieldTypes, isPasswordType } from "@/lib/untypedFieldKeys";
import type {
  DevicePlan,
  DevicePlanSeparator,
  DevicePlanSourceTable,
  DevicePlanTableColumn,
  DevicePlanTableColumns,
  DevicePlanTopologyType,
} from "@/types/devicePlan.types";
import type { DeviceTemplate } from "@/types/template.types";

/**
 * The table a person gives on the Create with AI page (AI-TABLE-14 to AI-TABLE-20): what the
 * page holds of it, what each change of it makes worthless, and what is sent. The service
 * alone reads the table; the page judges nothing of it but its size.
 */

/** The service's limits on a table (`device_plan_table.py`; a test reads them there). */
export const TABLE_BYTES_MAX = 1024 * 1024;
export const TABLE_ROWS_MAX = 500;
export const TABLE_FILE_TYPES = ".csv,.tsv,.txt";

/** A chosen file, read into memory once, so that both requests send the same bytes. */
export interface GivenFile {
  name: string;
  bytes: Blob;
}

/** The file's bytes as they are now: one changed on the disk later changes nothing here. Null when they cannot be read. */
export async function openFile(file: File): Promise<GivenFile | null> {
  try {
    return { name: file.name, bytes: new Blob([await file.arrayBuffer()]) };
  } catch {
    return null;
  }
}

export type Mapper = DevicePlanSourceTable["mapped_by"];

/** Everything the page holds of a table. It lives in the page's memory alone. */
export interface TableDraft {
  text: string;
  /** Sent in place of `text` while there is one. */
  file: GivenFile | null;
  /** Null: HERD finds it. */
  separator: DevicePlanSeparator | null;
  /** What the service read in exactly this table, for the template picked. */
  columns: DevicePlanTableColumns | null;
  /** Whether the person said that `columns.header_line` is the line of the headers. */
  isHeaderNamed: boolean;
  /** Whether `columns` were read with a line HERD took, and not with one the person named. */
  isGuess: boolean;
  /** The columns the person holds back; `columns` names the ones HERD does. */
  heldBack: ReadonlySet<number>;
  mappedBy: Mapper;
  nameColumn: number | null;
  /** The column of each field, by its key, in a mapping by hand. */
  columnOf: ReadonlyMap<string, number>;
  /** One value for every device, by field key. */
  fill: ReadonlyMap<string, string>;
  /** The plans made from `columns`; their mapping can be changed here. */
  plans: ReadonlySet<string>;
}

const NOTHING_MAPPED = { nameColumn: null, columnOf: new Map<string, number>() };
const NOTHING_READ = {
  ...NOTHING_MAPPED,
  columns: null,
  isHeaderNamed: false,
  isGuess: false,
  heldBack: new Set<number>(),
  plans: new Set<string>(),
};

export const NO_TABLE: TableDraft = {
  ...NOTHING_READ,
  text: "",
  file: null,
  separator: null,
  mappedBy: "assistant",
  fill: new Map(),
};

export const hasTable = (draft: TableDraft) => draft.file !== null || draft.text !== "";

/** Another table, or another separator: what was said of the columns before is of other columns. */
export const withTable = (draft: TableDraft, change: Partial<Pick<TableDraft, "text" | "file" | "separator">>): TableDraft => ({
  ...draft,
  ...change,
  ...NOTHING_READ,
});

/** Another template has other fields and holds other columns back; what the person holds back stays so. */
export const withTemplate = (draft: TableDraft): TableDraft => ({
  ...draft,
  ...NOTHING_READ,
  heldBack: draft.heldBack,
  fill: new Map(),
});

/**
 * What the service read. Under another header line a column mapped by hand may turn out to be
 * one that HERD holds back, so the mapping is forgotten; a column the person holds back stays
 * held back, whatever its header.
 */
export function withColumns(draft: TableDraft, columns: DevicePlanTableColumns, isHeaderNamed: boolean): TableDraft {
  const isSame = draft.columns?.header_line === columns.header_line;
  return { ...draft, ...(isSame ? {} : { ...NOTHING_MAPPED, plans: new Set() }), columns, isHeaderNamed, isGuess: !isHeaderNamed };
}

/** A column the person holds back is used for nothing. */
export function withHeldBack(draft: TableDraft, column: number, isHeld: boolean): TableDraft {
  const heldBack = new Set(draft.heldBack);
  if (!isHeld) {
    heldBack.delete(column);
    return { ...draft, heldBack };
  }
  return {
    ...draft,
    heldBack: heldBack.add(column),
    nameColumn: draft.nameColumn === column ? null : draft.nameColumn,
    columnOf: new Map([...draft.columnOf].filter(([, of]) => of !== column)),
  };
}

const withEntry = <V,>(map: ReadonlyMap<string, V>, key: string, value: V | null) => {
  const next = new Map(map);
  if (value === null) next.delete(key);
  else next.set(key, value);
  return next;
};

export const withFieldColumn = (draft: TableDraft, key: string, column: number | null): TableDraft => ({
  ...draft,
  columnOf: withEntry(draft.columnOf, key, column),
});

export const withFieldValue = (draft: TableDraft, key: string, value: string): TableDraft => ({
  ...draft,
  fill: withEntry(draft.fill, key, value === "" ? null : value),
});

/** The mapping of a plan made from `columns`, whose header line the person named, to be corrected by hand. */
export function withMappingOf(draft: TableDraft, source: DevicePlanSourceTable): TableDraft {
  const heldByHerd = new Set(draft.columns?.columns.filter((column) => column.held_back !== null).map(({ number }) => number));
  const isUsed = new Set(source.columns.filter(({ use }) => use === "used").map(({ number }) => number));
  const heldBack = [
    ...source.columns.filter(({ use, number }) => use === "held_back" && !heldByHerd.has(number)).map(({ number }) => number),
    // The plan does not say that the person held one of these back too.
    ...[...draft.heldBack].filter((number) => heldByHerd.has(number) && !isUsed.has(number)),
  ];
  return {
    ...draft,
    isHeaderNamed: true,
    mappedBy: "person",
    nameColumn: source.columns.find((column) => column.is_name)?.number ?? null,
    columnOf: new Map(source.columns.flatMap(({ number, fields }) => fields.map((key) => [key, number] as const))),
    fill: new Map(Object.entries(source.filled)),
    heldBack: new Set(heldBack),
  };
}

// --- What is sent -----------------------------------------------------------------------

/** The table as both requests carry it. Pasted text goes as a file part too. */
export const tableBytes = (draft: TableDraft): Blob => draft.file?.bytes ?? new Blob([draft.text]);

/** What a table is read for: a stored template, or the one an open plan creates (AI-NEW-19). */
export type DraftedOn = { template_id: string; plan_id?: undefined } | { plan_id: string; template_id?: undefined };

/** A template devices are drafted on. One that a plan creates has no id of its own yet: `id` is the plan's. */
export type DraftTemplate = Pick<DeviceTemplate, "id" | "sections"> & { isPlanned?: true };

export const draftedOn = ({ id, isPlanned }: Pick<DraftTemplate, "id" | "isPlanned">): DraftedOn =>
  isPlanned === true ? { plan_id: id } : { template_id: id };

/** The template `plan` creates, for a draft of devices on it, or null when it creates none. */
export const templateOfPlan = (plan: DevicePlan): DraftTemplate | null =>
  plan.new_template === undefined
    ? null
    : {
        id: plan.id,
        isPlanned: true,
        sections: plan.new_template.sections.map(({ name, fields }) => ({
          name,
          fields: fields.map((field) => ({ ...field, options: field.options ?? undefined })),
        })),
      };

export type ReadColumnsRequest = DraftedOn & {
  file: Blob;
  separator: DevicePlanSeparator | null;
  /** The line the person named, 0 for none; null while they have named none. */
  header_line: number | null;
};

/** The `mapping` part, as the service reads it (`MappingAnswer`). */
export interface ColumnMapping {
  name_column: number | null;
  fields: { column: number; field: string }[];
}

export type DraftFromTableRequest = DraftedOn & {
  topology_type: DevicePlanTopologyType;
  file: Blob;
  separator: DevicePlanSeparator;
  header_line: number;
  held_back: number[];
  /** Null asks the assistant. */
  mapping: ColumnMapping | null;
  fill: Record<string, string>;
};

export interface PlainField {
  key: string;
  label: string;
}

/**
 * The fields a column or a typed value can fill, in the template's order: all but the password
 * fields, a key two sections define once, with its last label, as the service reads them.
 */
export function plainFields({ sections }: Pick<DeviceTemplate, "sections">): PlainField[] {
  const labels = new Map(
    (Array.isArray(sections) ? sections : []).flatMap((section) =>
      (section?.fields ?? []).map((field) => [field?.key, field?.label] as const),
    ),
  );
  return [...definedFieldTypes(sections)]
    .filter(([, type]) => !isPasswordType(type))
    .map(([key]) => ({ key, label: labels.get(key) || key }));
}

export const hasPasswordField = ({ sections }: Pick<DeviceTemplate, "sections">) =>
  [...definedFieldTypes(sections).values()].some(isPasswordType);

/**
 * The draft as it stands on screen, or null while the person has not named the header line:
 * the line, the separator, and the columns are the ones shown, and a field the template has
 * no more is not sent.
 */
export function draftRequest(
  draft: TableDraft,
  template: DraftTemplate,
  topologyType: DevicePlanTopologyType,
  mappedBy: Mapper,
): DraftFromTableRequest | null {
  const { columns } = draft;
  if (columns === null || !draft.isHeaderNamed) return null;
  const keys = plainFields(template).map((field) => field.key);
  const columnOf = mappedBy === "person" ? draft.columnOf : new Map<string, number>();
  return {
    ...draftedOn(template),
    topology_type: topologyType,
    file: tableBytes(draft),
    separator: columns.separator,
    header_line: columns.header_line,
    held_back: columns.columns.map(({ number }) => number).filter((number) => draft.heldBack.has(number)),
    mapping:
      mappedBy === "person"
        ? {
            name_column: draft.nameColumn,
            fields: keys.flatMap((field) => {
              const column = columnOf.get(field);
              return column === undefined ? [] : [{ column, field }];
            }),
          }
        : null,
    fill: Object.fromEntries(
      keys.flatMap((key) => {
        const value = draft.fill.get(key);
        return value === undefined || columnOf.has(key) ? [] : [[key, value]];
      }),
    ),
  };
}

// --- Whether an answer can be shown --------------------------------------------------------

export const SEPARATOR_LABELS: Record<DevicePlanSeparator, string> = { comma: "Comma", tab: "Tab", semicolon: "Semicolon" };

/** Why HERD or the person keeps a column from the assistant. */
export const HELD_BACK_LABELS: Record<NonNullable<DevicePlanTableColumn["held_back"]>, string> = {
  password_field: "its header is a password field of the template",
  credential_name: "its header reads like the name of a password or a key",
  marked: "you hold it back",
};

const isNumber: FieldCheck = (value) => typeof value === "number";
const isBoolean: FieldCheck = (value) => typeof value === "boolean";
const isNumbers: FieldCheck = (value) => isListOf(value, isNumber);
const isKeyOf = (labels: object): FieldCheck => (value) => isString(value) && ownValue(labels as Record<string, unknown>, value as string) !== undefined;

const isColumn: FieldCheck = (column) =>
  hasFields(column, {
    number: isNumber,
    header: isString,
    held_back: (why) => why === null || isKeyOf(HELD_BACK_LABELS)(why),
    shapes: (shapes) => hasFields(shapes, {}) && Object.values(shapes as object).every(isNumber),
    trimmed: isNumber,
  });

/** Whether an answer holds everything the page shows of a table, and is about the request sent. */
export const isColumnsAnswerTo =
  ({ separator, header_line }: Pick<ReadColumnsRequest, "separator" | "header_line">) =>
  (answer: unknown): boolean =>
    hasFields(answer, {
      separator: (found) => isKeyOf(SEPARATOR_LABELS)(found) && (separator === null || found === separator),
      header_line: (line) => isNumber(line) && (header_line === null || line === header_line),
      header_looks_like_device: isBoolean,
      lines_like_headers: isNumbers,
      rows: isNumber,
      empty_lines: isNumber,
      lines_above: isNumber,
      short_lines: isNumbers,
      long_lines: isNumbers,
      extra_lines: isNumbers,
      rows_over_lines: isNumbers,
      columns: (columns) => isListOf(columns, isColumn),
    });

// --- What the page says ---------------------------------------------------------------------

export const TABLE_TOO_LARGE_TEXT = `This file is larger than ${TABLE_BYTES_MAX / 1024 / 1024} MiB, the most HERD reads of a table. Split it, or leave out the columns that are not needed.`;
export const FILE_NOT_READ_TEXT = "The browser could not read this file. Choose it again.";

/** Reading the columns stores nothing, so an answer that was lost is asked for again. */
export const COLUMNS_LOST_TEXT =
  "No usable answer came back, so the columns are not known. Nothing is stored by reading them: read them again.";

/**
 * After the service's sentence for a list that inventory did not check, whatever the reason: the
 * sign-in ended, inventory refused, its answer could not be read, or none came. It is read in a
 * toast too, by a person who left the page and the table with it.
 */
export const NOT_CHECKED_ADVICE =
  "No device was created. If the inventory did not answer, another check of the same new names at the same moment can be the cause, above all with a long list: then draft again in a few minutes.";

/** Every failed draft of a table: the service's words, and what else is known when inventory did not check the list. */
export function tableFailureText(err: unknown, lostText: string): string {
  const isNotChecked = hasFields(responseDetail(err), { code: (code) => code === "list_not_checked" });
  return [planFailureText(err, lostText), ...(isNotChecked ? [NOT_CHECKED_ADVICE] : [])].join(" ");
}

/** "line 3", "lines 3, 7 to 9": every line, in order. */
export function namedLines(lines: readonly number[]): string {
  const runs: [number, number][] = [];
  for (const line of lines) {
    const last = runs[runs.length - 1];
    if (last !== undefined && line === last[1] + 1) last[1] = line;
    else runs.push([line, line]);
  }
  const words = runs.map(([from, to]) => (from === to ? `${from}` : `${from} to ${to}`)).join(", ");
  return `${lines.length === 1 ? "line" : "lines"} ${words}`;
}

export const counted = (count: number, one: string, many = `${one}s`) => `${count} ${count === 1 ? one : many}`;

const sentence = (text: string) => text[0].toUpperCase() + text.slice(1);

/**
 * What the service held the cells of a line against, for one with fewer and for one with more of
 * them where the last are empty: the header or most lines, and without headers most lines alone.
 */
export const comparedWith = (headerLine: number) => (headerLine === 0 ? "most lines" : "the header or most lines");

/** What the service said of the whole table, one sentence for each fact, warnings apart. */
export function tableFacts(table: DevicePlanTableColumns): { facts: string[]; warnings: string[] } {
  const others = comparedWith(table.header_line);
  const facts = [
    `${SEPARATOR_LABELS[table.separator]} between the columns.`,
    `${counted(table.rows, "row")} of devices.`,
    ...(table.empty_lines > 0 ? [`${counted(table.empty_lines, "empty line")} skipped.`] : []),
    ...(table.lines_above > 0 ? [`${counted(table.lines_above, "row")} above the headers not read.`] : []),
  ];
  const warnings: string[] = [];
  const warn = (lines: readonly number[], text: string) => {
    if (lines.length > 0) warnings.push(`${sentence(namedLines(lines))}: ${text}`);
  };
  if (table.header_looks_like_device) {
    warnings.push(
      `${sentence(namedLines([table.header_line]))} reads like one of the devices. If the table has no headers, say so below, or that device is left out.`,
    );
  }
  warn(table.lines_like_headers, "a cell reads like the name of a password or a key, so the real headers may be there.");
  warn(table.long_lines, `more cells than ${table.header_line === 0 ? "most lines have" : "the header has"}. HERD leaves ${table.long_lines.length === 1 ? "this device" : "these devices"} out.`);
  warn(table.short_lines, `fewer cells than ${others} have. A value may be missing or stand in the wrong column.`);
  warn(table.extra_lines, `more cells than ${others} have, the last ones empty. A value may stand in the wrong column.`);
  warn(
    table.rows_over_lines,
    "a quotation mark carries the row over more than one line. If the mark was left open by mistake, the devices on the next lines are not in the plan.",
  );
  return { facts, warnings };
}

/** "IPv4 address (4), empty (1)": the service's own words for the kinds of text. */
export const shapesText = (shapes: DevicePlanTableColumn["shapes"]) =>
  Object.entries(shapes)
    .map(([shape, count]) => `${shape} (${count})`)
    .join(", ");
