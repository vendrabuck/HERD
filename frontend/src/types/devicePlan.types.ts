// Plans of devices drafted by the administrators' assistant (ADR 0020, issues #2592 and
// #2608): the answers and bodies of ai-orchestrator's /admin/plans routes. The rules are
// sections 8.15 and, for a plan from a table, 8.17 of docs/specs/ai-features.md.

export type DevicePlanState = "open" | "confirmed" | "done";

export type DevicePlanTopologyType = "PHYSICAL" | "CLOUD";

export type DevicePlanMark = "not_in_text" | "outer_space" | "hidden_characters";

export type DevicePlanOutcome =
  | "created"
  | "refused"
  // Neither a success nor a failure: reading the plan again looks for the device again.
  | "not_known"
  | "not_tried"
  // Inventory changed a device that existed, which must never happen; the plan's
  // `problem` is set too.
  | "changed_existing";

export type DevicePlanValue = string | number | boolean;

export interface DevicePlanField {
  key: string;
  label: string;
  type: string;
  required: boolean;
  options: string[] | null;
  // Null for a password field whatever the template holds; `has_default` says it fills it.
  default: DevicePlanValue | null;
  has_default: boolean;
}

export interface DevicePlanRowMarks {
  name: DevicePlanMark[];
  // A field with no mark is absent.
  values: Record<string, DevicePlanMark[]>;
  from_template: string[];
  missing: string[];
}

// Where a row of a table came from, and what a person should look at.
export interface DevicePlanRowSource {
  line: number;
  // A later line than `line` where the row runs over more than one: a value with a line break,
  // or a quotation mark left open, and then the devices on the lines after the first have no row.
  last_line: number;
  // Field key to the cell as it is written, where the value is not that cell letter for letter.
  written: Record<string, string>;
  // Fields whose cell looks as if it holds a password; it was copied all the same.
  looks_like_credential: string[];
  short_line: boolean;
  long_line: boolean;
  // More cells than the header or than most lines, the ones past the header's count empty: a
  // value may be in the wrong column.
  extra_cells: boolean;
}

export interface DevicePlanRow {
  number: number;
  name: string;
  values: Record<string, DevicePlanValue>;
  // The password fields the person types before the confirm.
  waits_for: string[];
  marks: DevicePlanRowMarks;
  // Inventory's reason in the rehearsal, or HERD's own for a line of a table with too many
  // cells; such a row is never sent.
  refused: string | null;
  result: DevicePlanOutcome | null;
  reason: string | null;
  // Only in a plan made from a table.
  source?: DevicePlanRowSource;
}

export type DevicePlanSeparator = "comma" | "tab" | "semicolon";

export interface DevicePlanSourceColumn {
  // From 1. A column held back has its number alone; the rest is empty.
  number: number;
  use: "used" | "not_used" | "held_back";
  header: string | null;
  is_name: boolean;
  fields: string[];
  // How many cells, the header among them, lost spaces at an end.
  trimmed: number;
}

// How the table of a plan was read, and where each column went.
export interface DevicePlanSourceTable {
  separator: DevicePlanSeparator;
  // 0 when the table has no header.
  header_line: number;
  empty_lines: number;
  lines_above: number;
  mapped_by: "assistant" | "person";
  // Field key to the value every row was given.
  filled: Record<string, string>;
  columns: DevicePlanSourceColumn[];
}

export interface DevicePlanSummary {
  id: string;
  state: DevicePlanState;
  mine: boolean;
  person: string;
  // Of the stored template, or of the one the plan creates.
  template_name: string;
  // Only in a plan that creates a template.
  creates_template?: true;
  // Null only in such a plan, while it holds no devices.
  topology_type: DevicePlanTopologyType | null;
  devices: number;
  refused: number;
  // Only in a plan that creates device groups: how many.
  groups?: number;
  outcomes: Partial<Record<DevicePlanOutcome, number>>;
  created_at: string;
  confirmed_by: string | null;
  confirmed_at: string | null;
  finished_at: string | null;
  // The plan this one was refined or made again from; if open, it can still be confirmed.
  // Null for a draft.
  from_plan_id: string | null;
}

// A field of a template a plan creates. A password field never has a default.
export interface PlannedTemplateField {
  key: string;
  label: string;
  type: "string" | "number" | "boolean" | "dropdown" | "password";
  required: boolean;
  default: string | number | boolean | null;
  options: string[] | null;
  // What to say beside a field that is named like a credential and was answered as no secret.
  warning: string | null;
}

export interface PlannedTemplateSection {
  name: string;
  fields: PlannedTemplateField[];
}

// The template a plan creates, as it will be stored, and what became of it (issue #2622).
export interface PlannedTemplate {
  name: string;
  driver_id: string;
  driver_name: string;
  exclusive: boolean;
  description: string | null;
  vendor: string;
  model: string;
  part_number: string | null;
  sections: PlannedTemplateSection[];
  // Null until the confirm ended.
  result: DevicePlanOutcome | null;
  // Beside "created": why nothing may be made on the template.
  reason: string | null;
  // The stored template, once HERD has read it back.
  template_id: string | null;
}

// A device of the plan that is to be in a new group, by the number of its row.
export interface PlannedGroupMember {
  row: number;
  // "created" once it is in the group. Null until the confirm ended.
  result: DevicePlanOutcome | null;
  reason: string | null;
}

// A device group a plan creates for its devices, and what became of it (issue #2622). No page
// shows one yet, and `isDevicePlan` refuses a plan that has one.
export interface PlannedGroup {
  name: string;
  description: string | null;
  // What to say of who sees its devices.
  who_sees: string;
  members: PlannedGroupMember[];
  // Null until the confirm ended.
  result: DevicePlanOutcome | null;
  // Beside "created": why no device was put in it. Where a device may be left out, it ends with what to do by hand.
  reason: string | null;
  // The stored group, once HERD knows it.
  group_id: string | null;
}

export interface DevicePlan extends DevicePlanSummary {
  fingerprint: string;
  fields: DevicePlanField[];
  rows: DevicePlanRow[];
  // The assistant's own words, shown as its words. Empty once the plan is confirmed.
  explanation: string;
  // The lines of the text or remark, from 1, that the credential mask cut.
  masked_lines: number[];
  problem: string | null;
  // Only in a plan made from a table; such a plan cannot be refined.
  source_table?: DevicePlanSourceTable;
  // Only in a plan that creates a template.
  new_template?: PlannedTemplate;
  // Only in a plan that creates device groups.
  new_groups?: PlannedGroup[];
}

// What kind of text a cell holds. The assistant is told these and never gets a cell.
export type DevicePlanCellShape =
  | "empty"
  | "IPv4 address"
  | "IPv6 address"
  | "MAC address"
  | "whole number"
  | "number with a point"
  | "yes or no"
  | "date"
  | "host name"
  | "one word"
  | "several words";

// A column of a table before a plan is made, as the assistant would get it.
export interface DevicePlanTableColumn {
  number: number;
  header: string;
  held_back: "password_field" | "credential_name" | "marked" | null;
  // How many of the first cells have each shape. Empty for a column held back.
  shapes: Partial<Record<DevicePlanCellShape, number>>;
  trimmed: number;
}

export interface DevicePlanTableColumns {
  separator: DevicePlanSeparator;
  // The line taken for the headers. A guess until the person names one: every draft has to send
  // the person's answer, and never this number unasked.
  header_line: number;
  // Two warnings to show beside the question. Neither holds anything back.
  header_looks_like_device: boolean;
  lines_like_headers: number[];
  rows: number;
  empty_lines: number;
  lines_above: number;
  short_lines: number[];
  long_lines: number[];
  extra_lines: number[];
  // The first line of each row that runs over more than one.
  rows_over_lines: number[];
  columns: DevicePlanTableColumn[];
}

// A template the assistant proposes from a description (issue #2622, section 8.18). It is no
// plan: HERD has stored nothing of it, and the person corrects it first.
export interface ProposedTemplateRequest {
  text: string;
}

export interface ProposedTemplateChoice {
  value: string;
  marks: DevicePlanMark[];
}

export interface ProposedTemplateField {
  key: string;
  label: string;
  type: "string" | "number" | "boolean" | "dropdown" | "password";
  required: boolean;
  options: ProposedTemplateChoice[] | null;
  // Whether the field holds a secret is the person's to say. True says that its kind or its name
  // points to one, and there is no "no". The page sets its "yes" by it, and says so.
  secret: true | null;
}

export interface ProposedTemplateSection {
  name: string;
  fields: ProposedTemplateField[];
}

export interface ProposedTemplateMarks {
  name: DevicePlanMark[];
  vendor: DevicePlanMark[];
  model: DevicePlanMark[];
  part_number: DevicePlanMark[];
}

export interface ProposedTemplate {
  name: string | null;
  vendor: string | null;
  model: string | null;
  part_number: string | null;
  description: string | null;
  marks: ProposedTemplateMarks;
  sections: ProposedTemplateSection[];
  // The assistant's own words, to be shown as its words.
  explanation: string;
  // Lines of the text, from 1, that the assistant got only in part.
  masked_lines: number[];
}

// The whole template as the person corrected it, for a plan that creates it.
export interface GivenTemplateField {
  key: string;
  label: string;
  type: "string" | "number" | "boolean" | "dropdown" | "password";
  // The person's answer, needed for every type but boolean: does the field hold a secret?
  secret?: boolean | null;
  required?: boolean;
  default?: string | number | boolean | null;
  options?: string[] | null;
}

export interface GivenTemplateSection {
  name: string;
  fields: GivenTemplateField[];
}

export interface PlanTemplateRequest {
  name: string;
  template_type?: "device";
  driver_id: string;
  exclusive?: boolean;
  description?: string | null;
  vendor: string;
  model: string;
  part_number?: string | null;
  sections: GivenTemplateSection[];
}

export interface DevicePlanPage {
  items: DevicePlanSummary[];
  total: number;
  skip: number;
  limit: number;
}

export interface DraftDevicePlanRequest {
  template_id: string;
  topology_type: DevicePlanTopologyType;
  text: string;
}

// Devices on the template the plan of the path creates.
export interface DraftDevicesOnPlanRequest {
  topology_type: DevicePlanTopologyType;
  text: string;
}

export interface RefineDevicePlanRequest {
  remark: string;
}

// How many of each kind of thing a confirm creates, as they were shown.
export interface DevicePlanWrites {
  template: number;
  devices: number;
  groups: number;
}

export interface ConfirmDevicePlanRequest {
  fingerprint: string;
  // Needed for a plan that creates more than devices.
  writes?: DevicePlanWrites;
  // Field key to the password for every row.
  passwords?: Record<string, string>;
  // Row number, as text, to the passwords of that row alone.
  row_passwords?: Record<string, Record<string, string>>;
}
