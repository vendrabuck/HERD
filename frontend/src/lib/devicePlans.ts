import {
  dailyAiLimitText,
  errorDetail,
  hasFields,
  isInstantString,
  isListOf,
  isString,
  isStringList,
  isStringOrNull,
  responseDetail,
  responseStatus,
  type FieldCheck,
} from "@/lib/errors";
import { ownValue } from "@/lib/ownValue";
import { answerLostText, REFUSES_WITH_A_CODE, writeFailureText } from "@/lib/removalOutcome";
import type {
  ConfirmDevicePlanRequest,
  DevicePlan,
  DevicePlanField,
  DevicePlanMark,
  DevicePlanOutcome,
  DevicePlanPage,
  DevicePlanRow,
  DevicePlanSummary,
  DraftDevicePlanRequest,
} from "@/types/devicePlan.types";
import type { DeviceTemplate } from "@/types/template.types";

/**
 * What the Create with AI page (AI-PLAN-18 to AI-PLAN-25) says and decides about a plan
 * of devices, apart from how it draws it.
 */

export const CREATE_WITH_AI_PATH = "/admin/create-with-ai";

/** Whether the browser holds a value as the service wrote it: it rounds a larger whole number when it reads one. */
const isExact = (value: unknown) =>
  typeof value !== "number" || (Number.isFinite(value) && (!Number.isInteger(value) || Number.isSafeInteger(value)));

/** The bounds ai-orchestrator puts on a request (`app/schemas/device_plan.py`). */
export const PLAN_TEXT_MAX = 20_000;
export const PLAN_REMARK_MAX = 4_000;
export const PLAN_DEVICES_MAX = 50;

export const EMPTY_DRAFT: DraftDevicePlanRequest = { template_id: "", topology_type: "PHYSICAL", text: "" };

/**
 * Beside each box whose text the model reads: the mask of AI-PLAN-5 is a heuristic, and what
 * the model repeats in a value stays with a confirmed plan (AI-PLAN-16).
 */
export const NO_SECRETS_TEXT =
  "Do not paste passwords, keys, or other secrets: this text goes to the AI model, HERD cannot recognize every secret to hide it, and each value taken from it is stored with the plan, which every administrator can read once it is confirmed.";

/** Characters as the service counts them, not UTF-16 units. */
export const textLength = (text: string) => Array.from(text).length;

/** Whether a text can be sent: something in it, and no more than the service takes. */
export const isSendable = (text: string, max: number) => text.trim() !== "" && textLength(text) <= max;

// --- Whether an answer can be shown -------------------------------------------------

/** The order a summary names them in: what must never happen first. */
const OUTCOME_ORDER: readonly DevicePlanOutcome[] = [
  "changed_existing",
  "created",
  "refused",
  "not_tried",
  "not_known",
];

const oneOf = (values: readonly string[]): FieldCheck => (value) => isString(value) && values.includes(value as string);
const isNumber: FieldCheck = (value) => typeof value === "number";
const isBoolean: FieldCheck = (value) => typeof value === "boolean";
const isPlainValue: FieldCheck = (value) => isString(value) || isNumber(value) || isBoolean(value);
const isInstantOrNull: FieldCheck = (value) => value === null || isInstantString(value);
const isRecordOf = (entry: FieldCheck): FieldCheck => (value) => hasFields(value, {}) && Object.values(value as object).every(entry);

const isMarks: FieldCheck = (value) => isListOf(value, oneOf(["not_in_text", "outer_space", "hidden_characters"]));
const isOutcome = oneOf(OUTCOME_ORDER);

const isRow: FieldCheck = (row) =>
  hasFields(row, {
    number: isNumber,
    name: isString,
    values: isRecordOf(isPlainValue),
    waits_for: isStringList,
    marks: (marks) =>
      hasFields(marks, { name: isMarks, values: isRecordOf(isMarks), from_template: isStringList, missing: isStringList }),
    refused: isStringOrNull,
    result: (result) => result === null || isOutcome(result),
    reason: isStringOrNull,
  });

const isField: FieldCheck = (field) =>
  hasFields(field, {
    key: isString,
    label: isString,
    type: isString,
    default: (value) => value === null || isPlainValue(value),
    has_default: isBoolean,
  });

const SUMMARY_FIELDS: Record<string, FieldCheck> = {
  id: isString,
  state: oneOf(["open", "confirmed", "done"]),
  mine: isBoolean,
  person: isString,
  template_name: isString,
  topology_type: isString,
  from_plan_id: isStringOrNull,
  devices: isNumber,
  refused: isNumber,
  outcomes: isRecordOf(isNumber),
  created_at: isInstantString,
  confirmed_by: isStringOrNull,
  confirmed_at: isInstantOrNull,
};

/**
 * Whether the page can show all of a plan: as many rows as it counts, and no value under a
 * password field, whose column the page leaves out.
 */
function isWhole({ devices, rows, fields }: DevicePlan): boolean {
  const passwords = fields.filter(isPasswordField).map((field) => field.key);
  return rows.length === devices && !rows.some((row) => passwords.some((key) => ownValue(row.values, key) !== undefined));
}

/** Whether an answer holds everything the page shows and sends of a plan. */
export function isDevicePlan(answer: unknown): boolean {
  const isRead = hasFields(answer, {
    ...SUMMARY_FIELDS,
    fingerprint: isString,
    fields: (fields) => isListOf(fields, isField),
    rows: (rows) => isListOf(rows, isRow),
    explanation: isString,
    masked_lines: (lines) => isListOf(lines, isNumber),
    problem: isStringOrNull,
  });
  return isRead && isWhole(answer as DevicePlan);
}

export function isDevicePlanPage(answer: DevicePlanPage): boolean {
  return hasFields(answer, {
    items: (items) => isListOf(items, (item) => hasFields(item, SUMMARY_FIELDS)),
    total: isNumber,
  });
}

/**
 * Since when a plan is being written, for `pollWhileInFlight`: from its confirm, or from a
 * confirm of this page that got no usable answer while the plan still reads as open, since
 * the service may be about to mark it.
 */
export function planInFlightSince(plan: DevicePlan | undefined, confirmLostAt: number | null): number | null {
  // Not read yet, so what the confirm did is not known yet either.
  if (plan === undefined) return confirmLostAt;
  if (!isDevicePlan(plan)) return null;
  if (plan.state === "confirmed") return Date.parse(plan.confirmed_at ?? "");
  return plan.state === "open" ? confirmLostAt : null;
}

// --- A new plan whose answer was lost ---------------------------------------------------

/** What the person asked for: a draft, a refinement of a plan, or a plan of the rest of one. */
export type NewPlanKind = "draft" | "refinement" | "rest";

/** A request for a new plan that got no usable answer: the service may be making the plan. */
export interface LostPlan {
  kind: NewPlanKind;
  /** The plan it was asked from; null for a draft. */
  from: string | null;
  at: number;
  /** Every plan the page knew by then or was answered since: none of them is this one. */
  known: ReadonlySet<string>;
  /** The plan, once a read of the list held one that can only be it (`withFoundPlans`). */
  found: DevicePlanSummary | null;
}

/**
 * The lost requests with the plan of each that `items`, a read of the list from its newest
 * plan on, holds: the person's own, made from the same plan or, like a draft, from none, and
 * not known to the page before. The requests share the plans out in the order they were made.
 * `lost` itself comes back when nothing new was found. A plan made in another tab
 * meanwhile, from the same plan, cannot be told from the lost one.
 */
export function withFoundPlans(lost: readonly LostPlan[], items: readonly DevicePlanSummary[]): readonly LostPlan[] {
  const taken = new Set(lost.flatMap((each) => (each.found === null ? [] : [each.found.id])));
  const oldestFirst = [...items].reverse();
  let isNew = false;
  const after = lost.map((each) => {
    if (each.found !== null) return each;
    const found = oldestFirst.find(
      (item) => item.mine && item.from_plan_id === each.from && !each.known.has(item.id) && !taken.has(item.id),
    );
    if (found === undefined) return each;
    taken.add(found.id);
    isNew = true;
    return { ...each, found };
  });
  return isNew ? after : lost;
}

// --- What a request that failed says -------------------------------------------------

/** A draft, a refinement, or a plan of the rest: each makes a new plan or none. */
export const NEW_PLAN_LOST_TEXT = answerLostText("the plan may have been made, or may still be made", "the list of plans");

export const LOST_PLAN_KINDS: Record<NewPlanKind, string> = {
  draft: "Draft",
  refinement: "Refinement",
  rest: "Plan of the rest",
};

/** After `NEW_PLAN_LOST_TEXT` where the list is on screen. */
export const LOST_PLAN_READING_TEXT = "This page keeps reading the list, and says so here when the plan is in it.";

/** In place of both once reads of the list have shown no plan for `STATUS_POLL_STALE_THRESHOLD_MS`. */
export const LOST_PLAN_LATE_TEXT =
  "No usable answer came back, and no plan of it was in the list 15 minutes later, so it was probably not made. This page still reads the list now and then.";

export const CONFIRM_LOST_TEXT =
  "No usable answer came back, so the devices may have been created. This page keeps reading the plan and shows what was recorded. Confirming again is safe: a plan is written once.";

/** Beside a failed read of something the page goes on reading by itself (`pollUntilKnown`). */
export const READ_AGAIN_TEXT = "This page tries again by itself, after a longer wait each time.";

/** `CONFIRM_LOST_TEXT` for a person who left the plan meanwhile. */
export const CONFIRM_LOST_ELSEWHERE_TEXT =
  "No usable answer came back, so the devices may have been created. Open the plan under Create with AI to see what was recorded.";

function planRefusalText(err: unknown): string {
  if (responseStatus(err) === 429) return dailyAiLimitText(responseDetail(err));
  return errorDetail(err, "The server refused the request.");
}

/** Every failed request of the page: the service's own sentence, or `lostText`. */
export function planFailureText(err: unknown, lostText: string): string {
  return writeFailureText(err, lostText, planRefusalText, REFUSES_WITH_A_CODE);
}

// --- What a plan shows ---------------------------------------------------------------

export const MARK_LABELS: Record<DevicePlanMark, string> = {
  not_in_text: "not found in the text",
  outer_space: "starts or ends with a space",
  hidden_characters: "holds characters that do not show",
};

/** On a value whose mark a remark took off, in this refinement or an earlier one (`lostMark`). */
export const LOST_MARK_TEXT = "not found in your earlier text, but a remark of yours has the same value";

/**
 * Every other word the review puts where a value or a name could stand, or beside one. A
 * stored text can equal any of them, so it is shown by `StoredText` alone, in a box and
 * announced as a value, and these never are (AI-PLAN-20).
 */
export const PAGE_WORDS = {
  missing: "missing",
  notGiven: "not given",
  fromTemplate: "from the template",
  notSet: "not set",
  typedBelow: "you type it below",
  typedAtConfirm: "typed at the confirm",
  emptyText: "an empty text",
  noName: "no name",
  noValue: "no value",
  changed: "changed, was",
  newRow: "new row",
  inexact: "the browser cannot show this number exactly",
  leftOut: "Left out",
  accepted: "Accepted by inventory",
  beingCreated: "Being created",
} as const;

export const OUTCOME_LABELS: Record<DevicePlanOutcome, string> = {
  created: "Created",
  refused: "Refused",
  not_known: "Not known",
  not_tried: "Not tried",
  changed_existing: "Existing device changed",
};

export const STATE_LABELS: Record<DevicePlanSummary["state"], string> = {
  open: "Not confirmed",
  confirmed: "Being created",
  done: "Done",
};

export const countedDevices = (count: number) => `${count} ${count === 1 ? "device" : "devices"}`;

/** "2 created, 1 refused": how the plan's rows ended; empty before they did. */
export function outcomeSummary(plan: Pick<DevicePlanSummary, "outcomes">): string {
  return OUTCOME_ORDER.filter((outcome) => plan.outcomes[outcome])
    .map((outcome) => `${plan.outcomes[outcome]} ${OUTCOME_LABELS[outcome].toLowerCase()}`)
    .join(", ");
}

export const isPasswordField = (field: Pick<DevicePlanField, "type">) => field.type === "password";

/** The rows a confirm writes: those the rehearsal did not refuse. */
export const acceptedRows = (plan: DevicePlan) => plan.rows.filter((row) => row.refused === null);

export interface PlanColumn {
  key: string;
  label: string;
  /** What the template fills in where a row has no value. */
  fallback: string | null;
  isFallbackExact: boolean;
}

export type PlanCell =
  | { kind: "value"; text: string; marks: DevicePlanMark[]; isExact: boolean }
  | { kind: "template"; text: string | null; isExact: boolean }
  | { kind: "missing" }
  | { kind: "none" };

export function cellOf(row: DevicePlanRow, column: PlanColumn): PlanCell {
  const value = ownValue(row.values, column.key);
  if (value !== undefined) {
    return {
      kind: "value",
      text: String(value),
      marks: ownValue(row.marks.values, column.key) ?? [],
      isExact: isExact(value),
    };
  }
  if (row.marks.from_template.includes(column.key)) return { kind: "template", text: column.fallback, isExact: column.isFallbackExact };
  return { kind: row.marks.missing.includes(column.key) ? "missing" : "none" };
}

/**
 * What a plan changed in the one it was made from. The model answers the whole list again
 * and may change a row the remark did not name. Rows are the same by their name, in order.
 */
export interface PlanChanges {
  /** The row each row was in the earlier plan, by row number; a row not in it is new. */
  before: ReadonlyMap<number, DevicePlanRow>;
  /** The names the earlier plan had and this one has not, but for rows it wrote or may have. */
  removed: string[];
  /** The names and values that carry `LOST_MARK_TEXT`, by `placeOf`. */
  lostMarks: ReadonlySet<string>;
}

/** The plans before one, for what changed and which marks a remark took off (AI-PLAN-20). */
export interface EarlierPlans {
  /** The one it was made from first. */
  plans: DevicePlan[];
  /** Whether the last of them is the first draft; else the ones before it are not told. */
  isWhole: boolean;
}

/** `earlier` holds the plans before `plan`, the one it was made from first. */
export function planChanges(earlier: readonly DevicePlan[], plan: DevicePlan): PlanChanges {
  return { ...rowsBefore(earlier[0], plan), lostMarks: lostMarks(earlier, plan) };
}

function rowsBefore(earlier: DevicePlan, plan: DevicePlan): Pick<PlanChanges, "before" | "removed"> {
  const left = [...earlier.rows];
  const before = new Map<number, DevicePlanRow>();
  for (const row of plan.rows) {
    const at = left.findIndex((candidate) => candidate.name === row.name);
    if (at !== -1) before.set(row.number, left.splice(at, 1)[0]);
  }
  const unwritten = left.filter((row) => row.result === null || row.result === "refused" || row.result === "not_tried");
  return { before, removed: unwritten.map((row) => row.name) };
}

/**
 * What a row held under `key` in the earlier plan, where that is another value; else null.
 * `text` is null where it held none.
 */
export function valueBefore(changes: PlanChanges | null, row: DevicePlanRow, key: string): { text: string | null } | null {
  const earlier = changes?.before.get(row.number);
  if (earlier === undefined) return null;
  const was = ownValue(earlier.values, key);
  if (was === ownValue(row.values, key)) return null;
  return { text: was === undefined ? null : String(was) };
}

/** A place of the list: a row's name (`key` null) or its value under a field's key. */
const placeOf = (row: DevicePlanRow, key: string | null) => JSON.stringify([row.number, key]);
const placesOf = (row: DevicePlanRow) => [null, ...Object.keys(row.values)];

/** What stands at a place, as a text: the service's marks go by it alone, whatever the field. */
const textAt = (row: DevicePlanRow, key: string | null) => {
  const value = key === null ? row.name : ownValue(row.values, key);
  return value === undefined ? undefined : String(value);
};
const isMarkedAt = ({ marks }: DevicePlanRow, key: string | null) =>
  (key === null ? marks.name : ownValue(marks.values, key))?.includes("not_in_text") === true;

/**
 * The places whose value HERD once did not find in the person's text, and that carry no mark
 * now. Since a plan marks a value by the value alone, one that lost its mark stands in the
 * remark of that refinement (AI-PLAN-7), maybe for another device. The service forgets it
 * then, so the marks of every plan before are read here, the newest first.
 *
 * One place is left out: a row that was there before that refinement, held another value, and
 * got this one from it, which is what a remark that gives a device a value does. A new row is
 * not: the assistant may have renamed the one it invented the value for.
 */
function lostMarks(earlier: readonly DevicePlan[], plan: DevicePlan): Set<string> {
  // For each text, the refinement that took its mark off: 0 is `plan`, 1 the plan before.
  const takenOffIn = new Map<string, number>();
  earlier.forEach((each, index) => {
    for (const row of each.rows) {
      for (const key of placesOf(row)) {
        const text = textAt(row, key);
        if (text !== undefined && isMarkedAt(row, key) && !takenOffIn.has(text)) takenOffIn.set(text, index);
      }
    }
  });
  const lost = new Set<string>();
  if (takenOffIn.size === 0) return lost;
  const plans = [plan, ...earlier];
  const steps = earlier.map((each, index) => rowsBefore(each, plans[index]).before);
  /** The refinement that gave a row that was there the text it has now, or null. */
  const givenIn = (row: DevicePlanRow, key: string | null): number | null => {
    const text = textAt(row, key);
    let now = row;
    for (const [index, before] of steps.entries()) {
      const was = before.get(now.number);
      if (was === undefined) return null;
      if (textAt(was, key) !== text) return index;
      now = was;
    }
    return null;
  };
  for (const row of plan.rows) {
    for (const key of placesOf(row)) {
      const step = takenOffIn.get(textAt(row, key) ?? "");
      if (step !== undefined && !isMarkedAt(row, key) && givenIn(row, key) !== step) lost.add(placeOf(row, key));
    }
  }
  return lost;
}

/** Whether the name (`key` null) or value of a row stands without the mark it once had (`lostMarks`). */
export const lostMark = (changes: PlanChanges | null, row: DevicePlanRow, key: string | null): boolean =>
  changes?.lostMarks.has(placeOf(row, key)) === true;

/**
 * The plan's fields but its password fields, in the template's order, in two parts: the
 * ones every row holds alike, marks included, and that differ in no row from the plan
 * before, which are shown once above the list, and the list's own columns. A plan of one row has no shared part.
 */
export function planColumns(plan: DevicePlan, changes: PlanChanges | null = null): { shared: PlanColumn[]; own: PlanColumn[] } {
  const columns: PlanColumn[] = plan.fields
    .filter((field) => !isPasswordField(field))
    .map((field) => ({
      key: field.key,
      label: field.label,
      fallback: field.default === null ? null : String(field.default),
      isFallbackExact: isExact(field.default),
    }));
  // A value whose field the plan does not describe is still a value the write sends.
  const known = new Set(plan.fields.map((field) => field.key));
  for (const key of new Set(plan.rows.flatMap((row) => Object.keys(row.values)))) {
    if (!known.has(key)) columns.push({ key, label: key, fallback: null, isFallbackExact: true });
  }
  const isShared = (column: PlanColumn) => {
    const cells = plan.rows.map((row) => JSON.stringify(cellOf(row, column)));
    // Two whole numbers can read alike here and be stored apart.
    if (plan.rows.some((row) => !isExact(ownValue(row.values, column.key)))) return false;
    const isChanged = plan.rows.some(
      (row) => valueBefore(changes, row, column.key) !== null || lostMark(changes, row, column.key),
    );
    return cells.length > 1 && !isChanged && cells.every((cell) => cell === cells[0]);
  };
  return { shared: columns.filter(isShared), own: columns.filter((column) => !isShared(column)) };
}

/** Names of a plan that differ only in case, group by group: to inventory each is a device of its own. */
export function namesByCaseAlone(plan: DevicePlan): string[][] {
  const groups = new Map<string, Set<string>>();
  for (const { name } of plan.rows) {
    const group = groups.get(name.toLowerCase()) ?? new Set();
    groups.set(name.toLowerCase(), group.add(name));
  }
  return [...groups.values()].filter((names) => names.size > 1).map((names) => [...names]);
}

/** A template inventory lets a device be created from; the service refuses any other. */
export const canBePlanned = (template: DeviceTemplate) =>
  template.vendor !== "unknown" && template.model !== "unknown";

// --- The passwords of one confirm ------------------------------------------------------

/**
 * What the person typed, by field key. `own` holds the devices, by row number, that were
 * given a password of their own; such a device never falls back to the one for all.
 */
export interface TypedPasswords {
  all: ReadonlyMap<string, string>;
  own: ReadonlyMap<number, ReadonlyMap<string, string>>;
}

export const NO_PASSWORDS: TypedPasswords = { all: new Map(), own: new Map() };

/** The password fields the plan waits for, by its rows that will be written. */
export function waitingFields(plan: DevicePlan): DevicePlanField[] {
  const waiting = new Set(acceptedRows(plan).flatMap((row) => row.waits_for));
  return plan.fields.filter((field) => waiting.has(field.key));
}

/** How many passwords are still to be typed: 0 when the confirm has all it needs. */
export function missingPasswords(plan: DevicePlan, typed: TypedPasswords): number {
  const missing = new Set<string>();
  for (const row of acceptedRows(plan)) {
    const own = typed.own.get(row.number);
    for (const key of row.waits_for) {
      if (!(own ?? typed.all).get(key)) missing.add(JSON.stringify([own ? row.number : null, key]));
    }
  }
  return missing.size;
}

/** The confirm's body for the plan on screen. A box left empty is not sent. */
export function confirmBody(plan: DevicePlan, typed: TypedPasswords): ConfirmDevicePlanRequest {
  const filled = (values: ReadonlyMap<string, string>) =>
    Object.fromEntries([...values].filter(([, value]) => value !== ""));
  return {
    fingerprint: plan.fingerprint,
    passwords: filled(typed.all),
    row_passwords: Object.fromEntries([...typed.own].map(([number, values]) => [String(number), filled(values)])),
  };
}
