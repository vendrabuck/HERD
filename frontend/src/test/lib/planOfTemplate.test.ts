import { describe, expect, it, vi } from "vitest";
import {
  beingCreatedText,
  confirmBody,
  confirmLostElsewhereText,
  confirmLostText,
  CONFIRM_LOST_TEXT,
  endSummary,
  isDevicePlan,
  isDevicePlanPage,
  isLookedForAgain,
  NO_PASSWORDS,
  PLAN_GONE_TEXT,
  planGoneText,
  planInFlightSince,
  planText,
  writesOf,
  writesText,
} from "@/lib/devicePlans";
import { draftedOn, plainFields, templateOfPlan } from "@/lib/devicePlanTables";
import { lostPlans, withFoundPlans, type NewPlanKind, type PlanRequest } from "@/lib/lostPlans";
import type { DevicePlan, DevicePlanOutcome } from "@/types/devicePlan.types";
import { done, plan, planOfBoth, planOfTemplate, plannedTemplate, row } from "../fixtures/devicePlans";
import { generatedTemplate } from "../fixtures/generatedTemplates";
import { rowSource, sourceTable } from "../fixtures/planTables";

const ENDS: DevicePlanOutcome[] = ["created", "refused", "not_known", "not_tried", "changed_existing"];
const withTemplate = (made: DevicePlan, change: object) => ({ ...made, new_template: { ...made.new_template, ...change } }) as never;
const withField = (change: object, at = 0) => {
  const planned = plannedTemplate();
  const fields = planned.sections[0].fields.map((field, index) => (index === at ? { ...field, ...change } : field));
  return withTemplate(planOfBoth(), { sections: [{ ...planned.sections[0], fields }, planned.sections[1]] });
};
const without = (part: string) => {
  const planned: Record<string, unknown> = { ...plannedTemplate() };
  delete planned[part];
  return { ...planOfBoth(), new_template: planned } as never;
};

describe("which plans with a new template the page shows (AI-PLAN-29)", () => {
  const fromTable = { rows: [row(1, { source: rowSource(2) })], source_table: sourceTable() };
  const shown: [string, DevicePlan][] = [
    ["a template alone", planOfTemplate()],
    ["a template alone, being written", planOfTemplate({ state: "confirmed" })],
    ["with devices from a text", planOfBoth()],
    ["with devices from a table", planOfBoth(fromTable)],
    ["with every device refused", planOfBoth({ rows: [row(1, { refused: "x" })] })],
    ...ENDS.flatMap((end): [string, DevicePlan][] => [
      [`a template alone that is ${end}`, planOfTemplate({}, end, "why")],
      [`with devices, the template ${end}`, planOfBoth({ rows: [row(1, { result: "not_tried", reason: "why" })] }, end, "why")],
    ]),
    ["a template without a section, which inventory judges", withTemplate(planOfTemplate(), { sections: [] })],
    ["a section without a field", withTemplate(planOfTemplate(), { sections: [{ name: "S", fields: [] }] })],
  ];
  it.each(shown)("%s is shown, and listed", (_what, made) => {
    expect(isDevicePlan(made)).toBe(true);
    expect(isDevicePlanPage({ items: [made], total: 1, skip: 0, limit: 20 })).toBe(true);
  });

  it("so is each of 300 generated templates, alone and with devices", () => {
    for (let seed = 0; seed < 300; seed += 1) {
      const new_template = generatedTemplate(seed);
      const secrets = new_template.sections.flatMap(({ fields }) => fields.filter(({ type }) => type === "password").map(({ key }) => key));
      const names = { new_template, template_name: new_template.name };
      expect(isDevicePlan(planOfTemplate(names))).toBe(true);
      expect(isDevicePlan(planOfBoth(names))).toBe(true);
      // And none that holds a value under one of its secrets, whatever the plan calls the field.
      for (const key of secrets) expect(isDevicePlan(planOfBoth({ ...names, rows: [row(1, { values: { [key]: "x" } })] }))).toBe(false);
    }
  });

  const refused: [string, unknown][] = [
    ["a device group", { ...planOfBoth(), groups: 1, new_groups: [] }],
    ["the count of device groups alone", { ...planOfBoth(), groups: 0 }],
    ["a device group on a stored template", { ...plan(), new_groups: [] }],
    ["a part nobody knows", { ...planOfTemplate(), new_ports: null }],
    ["a part nobody knows on a stored template", { ...plan(), new_ports: null }],
    ["a template that is not said to be created", { ...planOfBoth(), creates_template: undefined }],
    ["a template that is said not to be created", { ...planOfBoth(), creates_template: false }],
    ["a template that is not there", { ...planOfBoth(), new_template: undefined }],
    ["a template that is null", { ...planOfBoth(), new_template: null }],
    ["a template of another name than the plan's", { ...planOfBoth(), template_name: "Another" }],
    ["no topology type beside devices", planOfBoth({ topology_type: null })],
    ["no topology type beside one device", planOfBoth({ rows: [row(1)], topology_type: null })],
    ["a stored template that is said not to be created", { ...plan(), creates_template: false }],
    ["a field of the list with a part nobody knows", planOfBoth({ fields: [{ ...plan().fields[0], group: "Leaves" } as never] })],
    ["no topology type and no devices on a stored template", { ...plan({ rows: [] }), topology_type: null }],
    ["no end of its template, although it is done", planOfTemplate({ state: "done" })],
    ["a row with a part nobody knows", planOfBoth({ rows: [{ ...row(1), group: "Leaves" } as never] })],
    ["a template with a part nobody knows", withTemplate(planOfBoth(), { icon: "x" })],
    ["a section with a part nobody knows", withTemplate(planOfBoth(), { sections: [{ name: "S", fields: [], hidden: true }] })],
    ["a field with a part nobody knows", withField({ pattern: ".*" })],
    ["a field of an unknown kind", withField({ type: "secret" })],
    ["a password with a default", withField({ default: "hunter2" }, 2)],
    ["a password with choices", withField({ options: ["a"] }, 2)],
    ["a choice that is no text", withField({ options: [1] })],
    ["a default that is no value", withField({ default: { a: 1 } })],
    ["a template that ended in an unknown way", withTemplate(planOfTemplate({}, "created"), { result: "renamed" })],
    ...Object.keys(plannedTemplate()).map((part): [string, unknown] => [`no ${part} of its template`, without(part)]),
    ...Object.keys(plannedTemplate().sections[0].fields[0]).map((part): [string, unknown] => [`no ${part} of a field of its template`, withField({ [part]: undefined })]),
  ];
  it.each(refused)("%s keeps the whole plan from being shown", (_what, made) => {
    expect(isDevicePlan(JSON.parse(JSON.stringify(made)))).toBe(false);
  });
});

describe("what the button counts and the confirm sends (AI-PLAN-30)", () => {
  const out = row(2, { refused: "x" });
  const cells: [string, DevicePlan, string, object | undefined][] = [
    ["a template", planOfTemplate(), "1 template", { template: 1, devices: 0, groups: 0 }],
    ["a template and a device", planOfBoth({ rows: [row(1), out] }), "1 template and 1 device", { template: 1, devices: 1, groups: 0 }],
    ["a template and two devices", planOfBoth(), "1 template and 2 devices", { template: 1, devices: 2, groups: 0 }],
    ["a template whose devices are all left out", planOfBoth({ rows: [out] }), "1 template", { template: 1, devices: 0, groups: 0 }],
    ["devices alone", plan({ rows: [row(1), out] }), "1 device", undefined],
    // The plan's own counts are a second source, and are not read.
    ["devices the plan counts otherwise", planOfBoth({ rows: [row(1), out], refused: 0 }), "1 template and 1 device", { template: 1, devices: 1, groups: 0 }],
  ];
  it.each(cells)("%s", (_what, made, said, sent) => {
    const writes = writesOf(made);
    expect(writesText(writes)).toBe(said);
    expect(confirmBody(made, NO_PASSWORDS, writes).writes).toEqual(sent);
  });

  it("a confirm that was given no counts sends none, and the service refuses it", () => {
    expect(confirmBody(planOfBoth(), NO_PASSWORDS)).not.toHaveProperty("writes");
  });
});

describe("what became of a plan with a new template (AI-PLAN-31)", () => {
  it.each([
    ["created", "Template: created"],
    ["refused", "Template: refused"],
    ["not_known", "Template: not known"],
    ["not_tried", "Template: not tried"],
    ["changed_existing", "Template: existing template changed"],
  ] as const)("a template that is %s is told first, then the devices", (end, said) => {
    expect(endSummary(planOfTemplate({}, end))).toBe(said);
    const rows = [row(1, { result: "created" }), row(2, { result: "refused" })];
    expect(endSummary(planOfBoth({ rows }, end))).toBe(`${said}. Devices: 1 created, 1 refused`);
    expect(isLookedForAgain(planOfTemplate({}, end))).toBe(end === "not_known");
  });

  it("devices alone read as they did", () => {
    expect(endSummary(done())).toBe("2 created");
    expect(isLookedForAgain(plan({ rows: [row(1, { result: "not_known" })] }))).toBe(true);
    expect([planText({ devices: 2 }), planText({ devices: 0 }), planText({ creates_template: true, devices: 0 }), planText({ creates_template: true, devices: 1 })]).toEqual([
      "2 devices",
      "0 devices",
      "a new template",
      "a new template and 1 device",
    ]);
  });

  it("a lost confirm and a plan that is gone name what may have been created", () => {
    expect([confirmLostText(plan()), planGoneText(plan())]).toEqual([CONFIRM_LOST_TEXT, PLAN_GONE_TEXT]);
    expect(confirmLostText(planOfTemplate())).toMatch(/^No usable answer came back, so the template may have been created\. This page keeps reading/);
    expect(confirmLostText(planOfBoth())).toMatch(/so the template and its devices may have been created\./);
    expect(confirmLostElsewhereText(planOfBoth())).toMatch(/so the template and its devices may have been created\. Open the plan/);
    expect([plan(), planOfTemplate(), planOfBoth()].map(beingCreatedText)).toEqual([
      "the devices are being created",
      "the template is being created",
      "the template and its devices are being created",
    ]);
    expect(planGoneText(planOfTemplate())).toMatch(/look for the template in the inventory before you plan again\.$/);
  });

  it("reads a little longer after the last device, since the service looks at the template once more", () => {
    vi.useFakeTimers({ now: Date.parse("2030-01-01T00:01:00Z") });
    const finished_at = "2030-01-01T00:00:30Z";
    const rows = [row(1, { result: "created" })];
    const made = planOfBoth({ rows, finished_at }, "created");
    expect(planInFlightSince(made, null)).toBe(Date.parse(finished_at));
    // A change before the first device has every device refused, and the problem comes after that too.
    for (const result of ["refused", "not_known"] as const) {
      expect(planInFlightSince(planOfBoth({ rows: [row(1, { result }), row(2, { result: "not_tried" })], finished_at }, "created"), null)).toBe(Date.parse(finished_at));
    }
    for (const other of [
      { ...made, finished_at: "2030-01-01T00:00:10Z" },
      { ...made, finished_at: null },
      { ...made, problem: "Somebody changed it." },
      planOfBoth({ rows: [row(1, { result: "not_tried" })], finished_at }, "created"),
      planOfBoth({ rows: [row(1, { result: "not_tried" })], finished_at }, "refused"),
      planOfTemplate({ finished_at }, "created"),
      done({ finished_at }),
    ]) {
      expect(planInFlightSince(other, null)).toBeNull();
    }
    vi.useRealTimers();
  });
});

describe("devices on a template that is not created yet (AI-PLAN-28)", () => {
  it("are drafted on the plan, with the fields the person answered for", () => {
    expect(templateOfPlan(plan())).toBeNull();
    const made = templateOfPlan(planOfTemplate({ id: "p-1" }));
    expect(made && draftedOn(made)).toEqual({ plan_id: "p-1" });
    expect(draftedOn({ id: "t-1" })).toEqual({ template_id: "t-1" });
    expect(made && plainFields(made).map((field) => field.key)).toEqual(["ip", "login", "port", "speed", "owned", "snmp_community"]);
  });
});

describe("which plan a lost request for a template made (AI-PLAN-25)", () => {
  const lost = (kind: NewPlanKind, id: number): PlanRequest => ({ id, kind, from: null, known: new Set(), readBackTo: -Infinity, lostAt: 1, found: null });
  const made = [planOfTemplate({ id: "template" }), plan({ id: "devices" })];
  it("is never one of devices, nor the other way round, so each is certain beside the other", () => {
    const ledger = withFoundPlans({ requests: [lost("template", 1), lost("draft", 2)], read: new Map(made.map((each) => [each.id, each])) });
    expect(lostPlans(ledger).map(({ kind, found }) => [kind, found?.id])).toEqual([["template", "template"], ["draft", "devices"]]);
  });
});

