import { describe, expect, it } from "vitest";
import {
  choicesOf,
  defaultOf,
  EMPTY_TEMPLATE,
  fieldFaults,
  formOfPlan,
  formOfProposal,
  hasValueBoxes,
  hintOf,
  isAssistants,
  isFormOf,
  isProposal,
  isStarted,
  keysOfDriver,
  KIND_LABELS,
  markedChoices,
  marksOf,
  NOT_ANSWERED_TEXT,
  PASSWORD_ANSWERED_NO_TEXT,
  presetFields,
  templateRequest,
  whatIsOpen,
  withAnswer,
  withField,
  withKind,
  withNewField,
  withNewSection,
  withoutField,
  withoutSection,
  type FieldDraft,
  type FieldKind,
  type TemplateDraft,
} from "@/lib/templateDrafts";
import type { PlannedTemplate, ProposedTemplate } from "@/types/devicePlan.types";
import type { DeviceTemplate } from "@/types/template.types";
import { DRIVER, plannedTemplate, proposal } from "../fixtures/devicePlans";
import { generatedProposal, generatedTemplate } from "../fixtures/generatedTemplates";

const KINDS = Object.keys(KIND_LABELS) as FieldKind[];
const SEEDS = Array.from({ length: 300 }, (_each, seed) => seed);
const fieldsOf = (draft: TemplateDraft) => draft.sections.flatMap((section) => section.fields);

/** The form of one field, whole but for `over`. */
function formOf(over: Partial<FieldDraft>): TemplateDraft {
  const draft = { ...EMPTY_TEMPLATE, name: "T", vendor: "V", model: "M", driverId: DRIVER };
  const made = withNewSection(draft);
  const [field] = fieldsOf(made);
  return withField({ ...made, sections: made.sections.map((each) => ({ ...each, name: "S" })) }, field.id, (each) => ({ ...each, key: "k", label: "L", ...over }));
}
const sentField = (draft: TemplateDraft) => templateRequest(draft, true)?.sections[0].fields[0];

/** Every texts the form needs filled in, as a person would; no question is answered by it. */
const withTexts = (draft: TemplateDraft): TemplateDraft => ({
  ...draft,
  name: draft.name || "T",
  vendor: draft.vendor || "V",
  model: draft.model || "M",
});

describe("a proposal fills the structure, and the page sets a yes where something points to a secret (AI-PLAN-26, AI-PLAN-27)", () => {
  it("of 300 generated ones, whatever they propose: never a no, no default, no driver, and exclusive as it was", () => {
    for (const seed of SEEDS) {
      const proposed = generatedProposal(seed);
      const exclusive = seed % 2 === 0;
      const form = formOfProposal({ ...EMPTY_TEMPLATE, exclusive }, proposed);
      const points = proposed.sections.flatMap(({ fields }) => fields.map(({ type, secret }) => type !== "boolean" && (type === "password" || secret === true)));
      expect(fieldsOf(form).map(({ secret, isPreset, defaultText }) => [secret, isPreset, defaultText])).toEqual(points.map((is) => [is ? true : null, is, ""]));
      expect([form.driverId, form.exclusive]).toEqual(["", exclusive]);
      expect(fieldsOf(form).map(({ key, label, type, required }) => [key, label, type, required])).toEqual(
        proposed.sections.flatMap(({ fields }) => fields.map(({ key, label, type, required }) => [key, label.trim(), type, required])),
      );
      // A driver that was picked before it came stays the person's.
      expect(formOfProposal({ ...EMPTY_TEMPLATE, driverId: "mine" }, proposed).driverId).toBe("mine");
    }
  });

  it("of 300 generated ones, no request is made while one field has no answer, and each answer is sent as it was given", () => {
    for (const seed of SEEDS) {
      let form = withTexts(formOfProposal({ ...EMPTY_TEMPLATE, driverId: DRIVER }, generatedProposal(seed)));
      for (const [index, { id }] of fieldsOf(form).filter((field) => field.type !== "boolean" && field.secret === null).entries()) {
        expect(templateRequest(form, true)).toBeNull();
        expect(whatIsOpen(form, true).join()).toMatch(/not answered/);
        form = withField(form, id, (field) => withAnswer(field, (seed + index) % 2 === 0));
      }
      const request = templateRequest(form, true);
      expect(whatIsOpen(form, true)).toEqual([]);
      const sent = request?.sections.flatMap((section) => section.fields) ?? [];
      expect(sent.map((field) => field.secret)).toEqual(fieldsOf(form).map((field) => (field.type === "boolean" ? undefined : field.secret)));
      for (const field of sent) {
        expect(field.default).toBeNull();
        if (field.secret) expect(field.options).toBeNull();
      }
      expect(Object.keys(request ?? {}).sort()).toEqual(["description", "driver_id", "exclusive", "model", "name", "part_number", "sections", "vendor"]);
    }
  });

  // The service gives `secret` from the kind, the key, and the label alone (AI-NEW-5). Nothing else of the field counts.
  const field = { key: "k", label: "L", type: "string" as const, required: false, options: null, secret: null };
  const proposed = (...fields: ProposedTemplate["sections"][number]["fields"]) => fieldsOf(formOfProposal(EMPTY_TEMPLATE, proposal({ sections: [{ name: "S", fields }] })));
  it("sets a yes by the kind and by the name, in both directions, whatever else the field holds", () => {
    const others = [
      {},
      { required: true },
      { options: [{ value: "secret", marks: [] }] },
      { options: [{ value: "password", marks: ["not_in_text" as const, "hidden_characters" as const] }], required: true },
      // Words alone decide nothing here: whether a name reads like a password's is the service's to say.
      { key: "password", label: "Password" },
    ];
    for (const over of others) {
      for (const type of KINDS) {
        for (const secret of [null, true] as const) {
          const [made] = proposed({ ...field, ...over, type, secret });
          const isSet = type !== "boolean" && (type === "password" || secret === true);
          expect([made.secret, made.isPreset]).toEqual(isSet ? [true, true] : [null, false]);
        }
      }
    }
  });

  it("takes no default from the choices, however many were proposed", () => {
    for (const count of [0, 1, 2, 5]) {
      const options = Array.from({ length: count }, (_each, at) => ({ value: `${at}G`, marks: [] }));
      for (const secret of [null, true] as const) expect(proposed({ ...field, type: "dropdown", secret, options })[0].defaultText).toBe("");
    }
  });

  it("carries no choices and no default of a field it set to yes into the request, and a no brings the choices back", () => {
    const options = [{ value: "a", marks: [] }, { value: "b", marks: [] }];
    for (const type of KINDS.filter((kind) => kind !== "boolean")) {
      const [made] = proposed({ ...field, type, secret: true, options });
      expect(sentField(formOf({ ...made, id: 2 }))).toEqual({ key: "k", label: "L", type, secret: true, required: false, default: null, options: null });
      // Nothing that is in the form by any way goes along either.
      expect(sentField(formOf({ ...made, id: 2, defaultText: "a" }))).toMatchObject({ default: null, options: null });
    }
    const [speed] = proposed({ ...field, type: "dropdown", secret: true, options });
    expect(sentField(formOf({ ...withAnswer(speed, false), id: 2 }))).toMatchObject({ secret: false, options: ["a", "b"] });
  });

  it("is the page's answer until the person gives one, and is listed as such", () => {
    const draft = formOfProposal(EMPTY_TEMPLATE, proposal());
    expect(presetFields(draft).map(({ label }) => label)).toEqual(["Password", "SNMP community"]);
    const [, password, snmp] = fieldsOf(draft);
    for (const answer of [true, false]) expect(withAnswer(snmp, answer)).toMatchObject({ secret: answer, isPreset: false });
    expect(hintOf(withAnswer(snmp, false))).toBe("name");
    expect(hintOf(withAnswer(snmp, true))).toBeNull();
    // Another key or label does not take the protection away.
    expect({ ...password, label: "Site code" }).toMatchObject({ secret: true, isPreset: true });
  });

  it("a yes or no that becomes another kind is asked about then, with a yes where its name points to one", () => {
    const [named, plain] = proposed({ ...field, type: "boolean", secret: true }, { ...field, key: "b", type: "boolean" });
    expect([named.secret, plain.secret]).toEqual([null, null]);
    expect(withKind(named, "string")).toMatchObject({ secret: true, isPreset: true });
    expect(withKind({ ...named, label: "Other" }, "string")).toMatchObject({ secret: null, isPreset: false });
    expect(withKind(plain, "string")).toMatchObject({ secret: null, isPreset: false });
  });

  it("points at a field its kind or its name calls a password, while the words are the assistant's", () => {
    const [ip, password, snmp] = fieldsOf(formOfProposal(EMPTY_TEMPLATE, proposal()));
    expect([ip, password, snmp].map(hintOf)).toEqual([null, "kind", "name"]);
    expect([ip, password, snmp].every(isAssistants)).toBe(true);
    for (const change of [{ key: "x" }, { label: "x" }, { type: "number" as const }]) {
      expect([isAssistants({ ...snmp, ...change }), hintOf({ ...snmp, ...change })]).toEqual([false, null]);
    }
  });

  it("keeps the marks of a text for as long as the box holds it, and of a choice for as long as it is one", () => {
    const form = formOfProposal(EMPTY_TEMPLATE, proposal());
    expect([marksOf(form, "name"), marksOf(form, "vendor")]).toEqual([["not_in_text"], []]);
    expect(marksOf({ ...form, name: "Arista 7281" }, "name")).toEqual([]);
    const speed = fieldsOf(form)[3];
    expect(markedChoices(speed)).toEqual([{ choice: "25G", marks: ["not_in_text"] }]);
    expect(markedChoices({ ...speed, choices: "10G\n40G" })).toEqual([]);
  });

  it("shows each text on the one line it is sent as", () => {
    const form = formOfProposal(EMPTY_TEMPLATE, proposal({ name: " a\r\n b ", description: "one\ntwo", sections: [{ name: "x\ny", fields: [{ key: "k\n", label: "a\nb", type: "dropdown", required: false, secret: null, options: [{ value: "1\n2", marks: ["outer_space"] }] }] }] }));
    const [field] = fieldsOf(form);
    expect([form.name, form.description, form.sections[0].name, field.key, field.label, choicesOf(field)]).toEqual(["a b", "one\ntwo", "x y", "k", "a b", ["1 2"]]);
    expect(markedChoices(field)).toEqual([]);
  });
});

describe("what is asked and what is sent (AI-PLAN-27)", () => {
  // The fifteen cells: each kind with no answer, with yes, and with no.
  const CELLS = KINDS.flatMap((type) => [null, true, false].map((secret) => [type, secret] as const));
  it.each(CELLS)("a field of the kind %s answered %s", (type, secret) => {
    const draft = formOf({ type, secret, choices: "a\nb", defaultText: type === "number" ? "5" : type === "boolean" ? "true" : "a" });
    const sent = sentField(draft);
    if (type !== "boolean" && secret === null) {
      expect([sent, fieldFaults(fieldsOf(draft)[0])]).toEqual([undefined, [NOT_ANSWERED_TEXT]]);
    } else if (type === "password" && secret === false) {
      expect([sent, fieldFaults(fieldsOf(draft)[0])]).toEqual([undefined, [PASSWORD_ANSWERED_NO_TEXT]]);
    } else if (secret === true && type !== "boolean") {
      expect(sent).toEqual({ key: "k", label: "L", type, secret: true, required: false, default: null, options: null });
      expect(hasValueBoxes(fieldsOf(draft)[0])).toBe(false);
    } else if (type !== "boolean") {
      const filled = type === "number" ? 5 : "a";
      expect(sent).toEqual({ key: "k", label: "L", type, secret: false, required: false, default: filled, options: type === "dropdown" ? ["a", "b"] : null });
    }
  });

  it("a yes or no is sent without an answer, and is never asked for one", () => {
    expect(sentField(formOf({ type: "boolean", defaultText: "false" }))).toEqual({ key: "k", label: "L", type: "boolean", required: false, default: false, options: null });
    expect(withKind({ ...fieldsOf(formOf({}))[0], secret: true }, "boolean").secret).toBeNull();
  });

  it("a default that was typed is forgotten when the field holds a secret, and does not come back with a no", () => {
    const [field] = fieldsOf(formOf({ defaultText: "hunter2", secret: false }));
    const secret = withAnswer(field, true);
    expect(secret.defaultText).toBe("");
    expect(withAnswer(secret, false).defaultText).toBe("");
    expect(withKind(field, "number").defaultText).toBe("");
  });

  it.each([
    ["22", 22],
    ["-1.5", -1.5],
    ["1e3", 1000],
    ["", null],
    ["  ", null],
    ["0x10", undefined],
    ["twenty", undefined],
    ["Infinity", undefined],
    ["1e999", undefined],
    ["9007199254740993", undefined],
  ])("a number's default typed as %j is %s", (typed, expected) => {
    const draft = formOf({ type: "number", secret: false, defaultText: typed });
    expect(defaultOf(fieldsOf(draft)[0])).toBe(expected);
    expect(templateRequest(draft, true) === null).toBe(expected === undefined);
  });

  it("a choice that was taken away is no default, and a choice without choices is not sent", () => {
    expect(sentField(formOf({ type: "dropdown", secret: false, choices: "a", defaultText: "b" }))?.default).toBeNull();
    expect(templateRequest(formOf({ type: "dropdown", secret: false, choices: " \n" }), true)).toBeNull();
  });

  const whole = formOf({ secret: false });
  const faulty: [string, TemplateDraft, boolean][] = [
    ["Name is empty.", { ...whole, name: " " }, true],
    ["Vendor is empty.", { ...whole, vendor: "" }, true],
    ["Model is empty.", { ...whole, model: "" }, true],
    ["No driver is picked.", whole, false],
    ["The template has no section.", { ...whole, sections: [] }, true],
    ["A section has no name.", { ...whole, sections: [{ ...whole.sections[0], name: " " }] }, true],
    ["1 field is not answered: say whether it holds a password or another secret.", formOf({}), true],
    ["2 fields are not answered: say whether each holds a password or another secret.", withField(withNewField(formOf({}), 1), 3, (field) => ({ ...field, key: "b", label: "B" })), true],
    ["1 field needs a correction.", formOf({ secret: false, key: " " }), true],
    ["1 field needs a correction.", formOf({ secret: false, label: "" }), true],
  ];
  it.each(faulty)("%s", (said, draft, hasDriver) => {
    expect(whatIsOpen(draft, hasDriver)).toEqual([said]);
    expect(templateRequest(draft, hasDriver)).toBeNull();
  });

  it("sends the texts without the spaces around them, and an empty optional one as none", () => {
    expect(templateRequest({ ...whole, name: " T ", part_number: " ", description: "" }, true)).toEqual({
      name: "T",
      vendor: "V",
      model: "M",
      part_number: null,
      description: null,
      driver_id: DRIVER,
      exclusive: true,
      sections: [{ name: "S", fields: [{ key: "k", label: "L", type: "string", secret: false, required: false, default: null, options: null }] }],
    });
  });

  it("adds and removes sections and fields, and no two parts share an id", () => {
    let draft = withNewSection(withNewSection(EMPTY_TEMPLATE));
    draft = withNewField(draft, draft.sections[0].id);
    const ids = draft.sections.flatMap((section) => [section.id, ...section.fields.map((field) => field.id)]);
    expect(new Set(ids).size).toBe(5);
    expect(fieldsOf(withoutField(draft, draft.sections[0].fields[0].id))).toHaveLength(2);
    expect(withoutSection(draft, draft.sections[0].id).sections).toEqual([draft.sections[1]]);
    expect([isStarted(EMPTY_TEMPLATE), isStarted(draft), isStarted({ ...EMPTY_TEMPLATE, model: "x" })]).toEqual([false, true, true]);
  });
});

describe("back to the form from a plan (AI-PLAN-28)", () => {
  /** What the service plans of a request. */
  const plannedOf = (draft: TemplateDraft): PlannedTemplate => {
    const given = templateRequest(draft, true);
    if (given === null) throw new Error("the form is not whole");
    return {
      ...plannedTemplate(),
      ...given,
      exclusive: draft.exclusive,
      description: given.description ?? null,
      part_number: given.part_number ?? null,
      sections: given.sections.map(({ name, fields }) => ({
        name,
        fields: fields.map(({ key, label, type, secret, required, default: filled, options }) => ({
          key, label, type: secret ? "password" : type, required: required ?? false, default: filled ?? null, options: options ?? null, warning: null,
        })),
      })),
    };
  };

  it("the form is the plan's for as long as it says what the plan does, a secret of any kind included", () => {
    for (const draft of [formOf({ secret: true }), formOf({ secret: false, defaultText: "x" }), formOf({ type: "number", secret: false, defaultText: "22" }), formOf({ type: "boolean" }), formOf({ type: "dropdown", secret: false, choices: "a\nb" })]) {
      const planned = plannedOf(draft);
      expect(isFormOf(draft, planned)).toBe(true);
      const [field] = fieldsOf(draft);
      const others: TemplateDraft[] = [
        { ...draft, name: "U" },
        { ...draft, exclusive: !draft.exclusive },
        { ...draft, driverId: "other" },
        { ...draft, description: "d" },
        withField(draft, field.id, (each) => ({ ...each, required: true })),
        withField(draft, field.id, (each) => ({ ...each, key: "other" })),
        EMPTY_TEMPLATE,
      ];
      for (const other of others) expect(isFormOf(other, planned)).toBe(false);
    }
  });

  it("of 300 generated plans the form holds every part, and every question is open again", () => {
    for (const seed of SEEDS) {
      const planned = generatedTemplate(seed);
      let form = formOfPlan(EMPTY_TEMPLATE, planned);
      expect(fieldsOf(form).every((field) => field.secret === null)).toBe(true);
      for (const field of fieldsOf(form)) form = withField(form, field.id, (each) => (each.type === "boolean" ? each : withAnswer(each, each.type === "password")));
      // Spaces at the ends are not sent.
      const trimmed = { ...planned, sections: planned.sections.map((section) => ({ ...section, fields: section.fields.map((field) => ({ ...field, label: field.label.trim() })) })) };
      expect(isFormOf(form, trimmed)).toBe(true);
    }
  });
});

describe("the fields of the driver's other templates", () => {
  const stored = (driver_id: string, ...keys: string[]) => ({ driver_id, sections: [{ name: "S", fields: keys.map((key) => ({ key, label: key, type: "string" })) }] }) as DeviceTemplate;
  it("names each key once that a template of the driver has and this one lacks", () => {
    const draft = formOf({ key: "ip" });
    expect(keysOfDriver(draft, [stored(DRIVER, "ip", "user"), stored(DRIVER, "user", "port"), stored("other", "x")])).toEqual({ templates: 2, missing: ["user", "port"] });
    expect(keysOfDriver({ ...draft, driverId: "" }, [stored(DRIVER, "user")])).toEqual({ templates: 0, missing: [] });
    expect(keysOfDriver(draft, [{ driver_id: DRIVER } as DeviceTemplate])).toEqual({ templates: 1, missing: [] });
  });
});

describe("whether an answer is a proposal", () => {
  it("takes every generated one", () => {
    for (const seed of SEEDS) expect(isProposal(generatedProposal(seed))).toBe(true);
  });
  const field = proposal().sections[0].fields[0];
  const broken: [string, unknown][] = [
    ["nothing", null],
    ["a plan", plannedTemplate()],
    ["no sections", { ...proposal(), sections: undefined }],
    ["an unknown kind", { ...proposal(), sections: [{ name: "S", fields: [{ ...field, type: "constructor" }] }] }],
    ["a field that is called no secret", { ...proposal(), sections: [{ name: "S", fields: [{ ...field, secret: false }] }] }],
    ["choices that are texts", { ...proposal(), sections: [{ name: "S", fields: [{ ...field, options: ["a"] }] }] }],
    ["no marks", { ...proposal(), marks: {} }],
  ];
  it.each(broken)("%s is none", (_what, answer) => expect(isProposal(answer)).toBe(false));
});
