import { REFUSES_WITH_A_CODE, writeFailureText } from "@/lib/removalOutcome";
import { dailyAiLimitText, errorDetail, hasFields, isListOf, isString, isStringOrNull, responseDetail, responseStatus, type FieldCheck } from "@/lib/errors";
import type {
  DevicePlanMark,
  GivenTemplateField,
  PlannedTemplate,
  PlannedTemplateField,
  PlanTemplateRequest,
  ProposedTemplate,
  ProposedTemplateField,
} from "@/types/devicePlan.types";
import type { DeviceTemplate } from "@/types/template.types";

/**
 * The new device template a person gives on Create with AI (AI-PLAN-26 to AI-PLAN-29), apart from
 * how the form draws it. The person answers whether a field holds a secret, types each default,
 * picks the driver, and says "exclusive"; `formOfProposal` takes none of them from the model. It
 * sets one answer beforehand, a "yes" where the kind or the name of a field points to a secret,
 * and never a "no". `templateRequest` is the one way from the form to a request, and gives none
 * while anything is open.
 */

export type FieldKind = PlannedTemplateField["type"];

export const KIND_LABELS: Record<FieldKind, string> = {
  string: "Text",
  number: "Number",
  boolean: "Yes or no",
  dropdown: "Choice",
  password: "Password",
};

/** What points to a secret: that the kind is a password, or the name of the field. */
export type SecretHint = "kind" | "name";

export interface FieldDraft {
  /** The page's own, for as long as the form is there. */
  id: number;
  key: string;
  label: string;
  type: FieldKind;
  required: boolean;
  /** One choice on each line. */
  choices: string;
  /** As typed. For a yes or no "true", "false", or "". */
  defaultText: string;
  /** The answer; null until there is one. */
  secret: boolean | null;
  /** Whether `secret` is the "yes" the page set beforehand, which the person has not touched. */
  isPreset: boolean;
  /** What of the field the assistant wrote and nobody has changed. */
  proposed: { key: string; label: string; type: FieldKind; hint: SecretHint | null } | null;
  /** What the service says of the choices the assistant wrote, by choice. */
  choiceMarks: ReadonlyMap<string, readonly DevicePlanMark[]>;
}

export interface SectionDraft {
  id: number;
  name: string;
  fields: FieldDraft[];
}

export const IDENTITY_PARTS = ["name", "vendor", "model", "part_number"] as const;
export type IdentityPart = (typeof IDENTITY_PARTS)[number];

export const IDENTITY_LABELS: Record<IdentityPart, string> = {
  name: "Name",
  vendor: "Vendor",
  model: "Model",
  part_number: "Part number",
};

export interface TemplateDraft extends Record<IdentityPart, string> {
  description: string;
  driverId: string;
  exclusive: boolean;
  sections: SectionDraft[];
  /** The texts the assistant wrote and what the service says of them. */
  marks: Partial<Record<IdentityPart, { text: string; marks: readonly DevicePlanMark[] }>>;
  nextId: number;
}

/** Inventory's own default is an exclusive template. */
export const EMPTY_TEMPLATE: TemplateDraft = {
  name: "",
  vendor: "",
  model: "",
  part_number: "",
  description: "",
  driverId: "",
  exclusive: true,
  sections: [],
  marks: {},
  nextId: 1,
};

/** Whether the form holds anything a proposal would take away. */
export const isStarted = (draft: TemplateDraft) =>
  draft.sections.length > 0 || draft.description !== "" || IDENTITY_PARTS.some((part) => draft[part] !== "");

/** A text as a box of one line shows it, so what is sent is what was read there. */
const oneLine = (text: string) => text.replace(/\s*[\r\n]+\s*/g, " ").trim();
/** The spaces at the ends are gone by then. */
const shownMarks = (marks: readonly DevicePlanMark[]) => marks.filter((mark) => mark !== "outer_space");

// --- From a proposal, and back from a plan -------------------------------------------------

/**
 * "Yes" beforehand where something points to a secret, and else no answer. The service judges the
 * kind, the key, and the label and nothing else (AI-NEW-5), and refuses a model that answers the
 * question itself (AI-NEW-3). A yes or no is not asked about.
 */
const preset = (type: FieldKind, hint: SecretHint | null): Pick<FieldDraft, "secret" | "isPreset"> =>
  type !== "boolean" && hint !== null ? { secret: true, isPreset: true } : { secret: null, isPreset: false };

function fieldOfProposal(field: ProposedTemplateField, id: number): FieldDraft {
  const choices = (field.options ?? []).map(({ value, marks }) => [oneLine(value), shownMarks(marks)] as const);
  const key = oneLine(field.key);
  const label = oneLine(field.label);
  const hint = field.type === "password" ? "kind" : field.secret === true ? "name" : null;
  return {
    id,
    key,
    label,
    type: field.type,
    required: field.required,
    choices: choices.map(([value]) => value).join("\n"),
    defaultText: "",
    ...preset(field.type, hint),
    proposed: { key, label, type: field.type, hint },
    choiceMarks: new Map(choices),
  };
}

/** The form with the structure of a proposal in it. The driver and "exclusive" stay as the person left them. */
export function formOfProposal(before: TemplateDraft, proposal: ProposedTemplate): TemplateDraft {
  let nextId = before.nextId;
  const text = (part: IdentityPart) => oneLine(proposal[part] ?? "");
  return {
    name: text("name"),
    vendor: text("vendor"),
    model: text("model"),
    part_number: text("part_number"),
    description: proposal.description ?? "",
    driverId: before.driverId,
    exclusive: before.exclusive,
    sections: proposal.sections.map((section) => ({
      id: nextId++,
      name: oneLine(section.name),
      fields: section.fields.map((field) => fieldOfProposal(field, nextId++)),
    })),
    marks: Object.fromEntries(IDENTITY_PARTS.map((part) => [part, { text: text(part), marks: shownMarks(proposal.marks[part]) }])),
    nextId,
  };
}

/** The form that gives a plan's template again, to be changed. Every question is open again. */
export function formOfPlan(before: TemplateDraft, template: PlannedTemplate): TemplateDraft {
  let nextId = before.nextId;
  return {
    name: template.name,
    vendor: template.vendor,
    model: template.model,
    part_number: template.part_number ?? "",
    description: template.description ?? "",
    driverId: template.driver_id,
    exclusive: template.exclusive,
    sections: template.sections.map((section) => ({
      id: nextId++,
      name: section.name,
      fields: section.fields.map((field) => ({
        ...newField(nextId++),
        key: field.key,
        label: field.label,
        type: field.type,
        required: field.required,
        choices: (field.options ?? []).join("\n"),
        defaultText: field.default === null ? "" : String(field.default),
      })),
    })),
    marks: {},
    nextId,
  };
}

// --- What the person changes ------------------------------------------------------------------

const newField = (id: number): FieldDraft => ({
  id,
  key: "",
  label: "",
  type: "string",
  required: false,
  choices: "",
  defaultText: "",
  secret: null,
  isPreset: false,
  proposed: null,
  choiceMarks: new Map(),
});

export const withNewSection = (draft: TemplateDraft): TemplateDraft => ({
  ...draft,
  sections: [...draft.sections, { id: draft.nextId, name: "", fields: [newField(draft.nextId + 1)] }],
  nextId: draft.nextId + 2,
});

export const withSection = (draft: TemplateDraft, id: number, change: (section: SectionDraft) => SectionDraft): TemplateDraft => ({
  ...draft,
  sections: draft.sections.map((section) => (section.id === id ? change(section) : section)),
});

export const withoutSection = (draft: TemplateDraft, id: number): TemplateDraft => ({
  ...draft,
  sections: draft.sections.filter((section) => section.id !== id),
});

export const withNewField = (draft: TemplateDraft, sectionId: number): TemplateDraft => ({
  ...withSection(draft, sectionId, (section) => ({ ...section, fields: [...section.fields, newField(draft.nextId)] })),
  nextId: draft.nextId + 1,
});

export const withoutField = (draft: TemplateDraft, id: number): TemplateDraft => ({
  ...draft,
  sections: draft.sections.map((section) => ({ ...section, fields: section.fields.filter((field) => field.id !== id) })),
});

export const withField = (draft: TemplateDraft, id: number, change: (field: FieldDraft) => FieldDraft): TemplateDraft => ({
  ...draft,
  sections: draft.sections.map((section) => ({ ...section, fields: section.fields.map((field) => (field.id === id ? change(field) : field)) })),
});

/**
 * Another kind has another default, and only a choice has choices. A yes or no is not asked about,
 * so one that becomes another kind is asked about for the first time, by the name it was proposed with.
 */
export const withKind = (field: FieldDraft, type: FieldKind): FieldDraft => {
  const { proposed, key, label } = field;
  const isNamed = proposed !== null && proposed.key === key && proposed.label === label;
  return {
    ...field,
    type,
    defaultText: "",
    choices: type === "dropdown" ? field.choices : "",
    ...(type === "boolean" || field.type === "boolean" ? preset(type, isNamed ? proposed.hint : null) : {}),
  };
};

/** A typed default of a field that holds a secret can be the secret, so it is forgotten. */
export const withAnswer = (field: FieldDraft, secret: boolean): FieldDraft =>
  ({ ...field, secret, isPreset: false, ...(secret ? { defaultText: "" } : {}) });

// --- What the form says ------------------------------------------------------------------------

/**
 * Whether the field has a default and choices at all. One that holds a secret has neither, since
 * every signed-in user can read a template: choices that were proposed for it are not sent, and
 * are there again only when the person says "no".
 */
export const hasValueBoxes = (field: FieldDraft) => field.type !== "password" && field.secret !== true;

export const choicesOf = (field: FieldDraft): string[] =>
  field.type === "dropdown" ? field.choices.split("\n").map((line) => line.trim()).filter((line) => line !== "") : [];

/** The choices that are still what the assistant wrote and that the service marked. */
export const markedChoices = (field: FieldDraft) =>
  choicesOf(field).flatMap((choice) => {
    const marks = field.choiceMarks.get(choice) ?? [];
    return marks.length === 0 ? [] : [{ choice, marks }];
  });

/** The service's marks of a text, for as long as the box holds the assistant's text. */
export const marksOf = (draft: TemplateDraft, part: IdentityPart): readonly DevicePlanMark[] => {
  const given = draft.marks[part];
  return given !== undefined && given.text === draft[part] ? given.marks : [];
};

/** Whether the field's key, label, and kind are still the assistant's words. */
export const isAssistants = ({ proposed, key, label, type }: FieldDraft) =>
  proposed !== null && proposed.key === key && proposed.label === label && proposed.type === type;

/** Why the page set the answer, or what speaks against the person's "no", while the field is as it was proposed. */
export const hintOf = (field: FieldDraft): SecretHint | null =>
  isAssistants(field) && (field.isPreset || field.secret !== true) ? (field.proposed?.hint ?? null) : null;

/** The fields whose "yes" the page set and the person has not touched. */
export const presetFields = (draft: TemplateDraft) => fieldsOf(draft).filter((field) => field.isPreset);

const NUMBER = /^[+-]?(\d+\.?\d*|\.\d+)(e[+-]?\d+)?$/i;

/** The number a text gives, or null when it is none or none that is kept as it was typed. */
function numberOf(text: string): number | null {
  const number = NUMBER.test(text) ? Number(text) : NaN;
  return Number.isFinite(number) && (!Number.isInteger(number) || Number.isSafeInteger(number)) ? number : null;
}

/** The default the field would be planned with; `undefined` for a text that is none of its kind. */
export function defaultOf(field: FieldDraft): string | number | boolean | null | undefined {
  if (!hasValueBoxes(field) || field.defaultText.trim() === "") return null;
  if (field.type === "number") return numberOf(field.defaultText.trim()) ?? undefined;
  if (field.type === "boolean") return field.defaultText === "true";
  // A choice that was taken away is no default any more.
  if (field.type === "dropdown") return choicesOf(field).includes(field.defaultText) ? field.defaultText : null;
  return field.defaultText;
}

export const isAsked = (field: FieldDraft) => field.type !== "boolean";

/** What is wrong with one field, in words that stand under it. */
export function fieldFaults(field: FieldDraft): string[] {
  const faults: string[] = [];
  if (field.key.trim() === "") faults.push("Give the field a key.");
  if (field.label.trim() === "") faults.push("Give the field a label.");
  if (field.type === "dropdown" && hasValueBoxes(field) && choicesOf(field).length === 0) faults.push("Give at least one choice.");
  if (defaultOf(field) === undefined) faults.push("The default is no number that HERD can keep as it is typed.");
  if (isAsked(field) && field.secret === null) faults.push(NOT_ANSWERED_TEXT);
  if (field.type === "password" && field.secret === false) faults.push(PASSWORD_ANSWERED_NO_TEXT);
  return faults;
}

export const NOT_ANSWERED_TEXT = "Not answered yet.";
export const PASSWORD_ANSWERED_NO_TEXT = "A password field holds a secret. Answer yes, or choose another kind.";

const fieldsOf = (draft: TemplateDraft) => draft.sections.flatMap((section) => section.fields);

/** Why the template cannot be sent yet, in the order of the form; empty when it can. */
export function whatIsOpen(draft: TemplateDraft, hasDriver: boolean): string[] {
  const open: string[] = [];
  for (const part of ["name", "vendor", "model"] as const) {
    if (draft[part].trim() === "") open.push(`${IDENTITY_LABELS[part]} is empty.`);
  }
  if (!hasDriver) open.push("No driver is picked.");
  if (draft.sections.length === 0) open.push("The template has no section.");
  if (draft.sections.some((section) => section.name.trim() === "")) open.push("A section has no name.");
  const fields = fieldsOf(draft);
  const unanswered = fields.filter((field) => isAsked(field) && field.secret === null).length;
  if (unanswered > 0) {
    open.push(
      `${unanswered === 1 ? "1 field is" : `${unanswered} fields are`} not answered: say whether ${unanswered === 1 ? "it holds" : "each holds"} a password or another secret.`,
    );
  }
  const faulty = fields.filter((field) => fieldFaults(field).some((fault) => fault !== NOT_ANSWERED_TEXT)).length;
  if (faulty > 0) open.push(`${faulty === 1 ? "1 field needs" : `${faulty} fields need`} a correction.`);
  return open;
}

// --- What is sent ------------------------------------------------------------------------------

function givenField(field: FieldDraft): GivenTemplateField {
  const choices = hasValueBoxes(field) ? choicesOf(field) : [];
  return {
    key: field.key.trim(),
    label: field.label.trim(),
    type: field.type,
    // A yes or no holds one of two values and is not asked about.
    ...(isAsked(field) ? { secret: field.secret } : {}),
    required: field.required,
    default: defaultOf(field) ?? null,
    options: choices.length === 0 ? null : choices,
  };
}

/** The whole template as the form shows it, or null while anything is open. `hasDriver`: the picked one is still offered. */
export const templateRequest = (draft: TemplateDraft, hasDriver: boolean): PlanTemplateRequest | null =>
  whatIsOpen(draft, hasDriver).length > 0 ? null : given(draft);

function given(draft: TemplateDraft): PlanTemplateRequest {
  return {
    name: draft.name.trim(),
    vendor: draft.vendor.trim(),
    model: draft.model.trim(),
    part_number: draft.part_number.trim() || null,
    description: draft.description.trim() || null,
    driver_id: draft.driverId,
    exclusive: draft.exclusive,
    sections: draft.sections.map((section) => ({ name: section.name.trim(), fields: section.fields.map(givenField) })),
  };
}

/**
 * Whether the form holds what `template` was planned from, answered or not, so that going back to
 * it finds its own answers there.
 */
export function isFormOf(draft: TemplateDraft, template: PlannedTemplate): boolean {
  const held = given(draft);
  const planned = {
    name: template.name,
    vendor: template.vendor,
    model: template.model,
    part_number: template.part_number,
    description: template.description,
    driver_id: template.driver_id,
    exclusive: template.exclusive,
    sections: template.sections.map(({ name, fields }) => ({
      name,
      fields: fields.map((field) => [field.key, field.label, field.type, field.required, field.default, field.options]),
    })),
  };
  const asPlanned = {
    ...held,
    sections: held.sections.map(({ name, fields }) => ({
      name,
      fields: fields.map((field) => [field.key, field.label, field.secret ? "password" : field.type, field.required, field.default, field.options]),
    })),
  };
  return JSON.stringify(asPlanned) === JSON.stringify(planned);
}

// --- The driver -------------------------------------------------------------------------------

/** Inventory's type of a driver that runs a hypervisor and no device (AI-NEW-12). */
export const HYPERVISOR_DRIVER = "Hypervisor";

/**
 * The field keys that stored templates of the driver have and this one lacks, each once. HERD
 * does not know which fields a driver reads, so this is a help and no judgment.
 */
export function keysOfDriver(draft: TemplateDraft, templates: readonly DeviceTemplate[]): { templates: number; missing: string[] } {
  const same = templates.filter((template) => draft.driverId !== "" && template.driver_id === draft.driverId);
  const mine = new Set(fieldsOf(draft).map((field) => field.key.trim()));
  const keys = same.flatMap((template) =>
    (Array.isArray(template.sections) ? template.sections : []).flatMap((section) => (section?.fields ?? []).map((field) => field.key)),
  );
  return { templates: same.length, missing: [...new Set(keys)].filter((key) => !mine.has(key)) };
}

// --- The proposal's answer -----------------------------------------------------------------------

const isMarks: FieldCheck = (value) => isListOf(value, isString);
const isBoolean: FieldCheck = (value) => typeof value === "boolean";

const isProposedField: FieldCheck = (field) =>
  hasFields(field, {
    key: isString,
    label: isString,
    type: (type) => isString(type) && Object.prototype.hasOwnProperty.call(KIND_LABELS, type as string),
    required: isBoolean,
    options: (options) => options === null || isListOf(options, (choice) => hasFields(choice, { value: isString, marks: isMarks })),
    secret: (secret) => secret === null || secret === true,
  });

/** Whether an answer is a proposal the form can show. */
export const isProposal = (answer: unknown): boolean =>
  hasFields(answer, {
    name: isStringOrNull,
    vendor: isStringOrNull,
    model: isStringOrNull,
    part_number: isStringOrNull,
    description: isStringOrNull,
    marks: (marks) => hasFields(marks, { name: isMarks, vendor: isMarks, model: isMarks, part_number: isMarks }),
    sections: (sections) =>
      isListOf(sections, (section) => hasFields(section, { name: isString, fields: (fields) => isListOf(fields, isProposedField) })),
    explanation: isString,
    masked_lines: (lines) => isListOf(lines, (line) => typeof line === "number"),
  });

/** HERD keeps no proposal, so there is nothing to look for. */
export const PROPOSAL_LOST_TEXT =
  "No usable answer came back, so there is no proposal to correct. HERD stored nothing. The request can still count against your daily AI limit.";

/** What a proposal that did not come says: the service's own sentence, or that no answer came. */
export const proposalFailureText = (err: unknown) =>
  writeFailureText(
    err,
    PROPOSAL_LOST_TEXT,
    (refused) => (responseStatus(refused) === 429 ? dailyAiLimitText(responseDetail(refused)) : errorDetail(refused, "The server refused the request.")),
    REFUSES_WITH_A_CODE,
  );
