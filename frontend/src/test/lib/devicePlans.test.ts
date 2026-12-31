import { describe, expect, it } from "vitest";
import {
  COPIED_TEXT,
  givenText,
  LOST_MARK_TEXT,
  cellOf,
  confirmBody,
  CREATE_WITH_AI_PATH,
  isDevicePlan,
  isDevicePlanPage,
  isSendable,
  missingPasswords,
  NO_PASSWORDS,
  outcomeSummary,
  remarkNote,
  planChanges,
  planColumns,
  planFailureText,
  planInFlightSince,
  waitingFields,
  withFoundPlans,
  type LostPlan,
  type TypedPasswords,
} from "@/lib/devicePlans";
import { ADMIN_NAV } from "@/lib/adminNav";
import type { DevicePlan } from "@/types/devicePlan.types";
import { done, FIELDS, plan, row } from "../fixtures/devicePlans";

const typed = (all: Record<string, string>, own: Record<number, Record<string, string>> = {}): TypedPasswords => ({
  all: new Map(Object.entries(all)),
  own: new Map(Object.entries(own).map(([number, values]) => [Number(number), new Map(Object.entries(values))])),
});

describe("what a plan of devices waits for and sends (AI-PLAN-21, AI-PLAN-22)", () => {
  const two = plan({
    fields: [...FIELDS, { ...FIELDS[2], key: "__proto__", label: "Enable" }],
    rows: [row(1, { waits_for: ["password", "__proto__"] }), row(2, { waits_for: ["password", "__proto__"] }), row(3, { waits_for: ["password", "__proto__"], refused: "taken" })],
  });

  it.each([
    ["nothing typed", NO_PASSWORDS, 2],
    ["one of two fields", typed({ password: "a" }), 1],
    ["an empty box counts as nothing", typed({ password: "" }), 2],
    ["a row with its own box and nothing in it", typed({ password: "a" }, { 2: {} }), 3],
    ["every row with its own, one field each", typed({}, { 1: { password: "a" }, 2: { password: "b" } }), 2],
    ["a refused row's own is not asked for", typed({}, { 3: { password: "a" } }), 2],
  ])("%s", (_what, given, missing) => {
    expect(missingPasswords(two, given)).toBe(missing);
  });

  it("a field keyed like an inherited member is asked for, and sent as its own entry", () => {
    expect(waitingFields(two).map((field) => field.label)).toEqual(["Password", "Enable"]);
    const all = new Map([["password", "a"], ["__proto__", "b"], ["left-empty", ""]]);
    const given = { all, own: new Map([[2, new Map([["__proto__", "c"]])]]) };
    const body = confirmBody(two, given);
    expect(Object.entries(body.passwords ?? {})).toEqual([["password", "a"], ["__proto__", "b"]]);
    expect(Object.entries(body.row_passwords?.["2"] ?? {})).toEqual([["__proto__", "c"]]);
    expect(body.fingerprint).toBe(two.fingerprint);
  });
});

describe("what a plan of devices shows (AI-PLAN-20)", () => {
  it("every value of every row is in exactly one of the two parts", () => {
    const odd = plan({ rows: [row(1, { values: { ip: "a", login: "x", unnamed: 0 } }), row(2, { values: { ip: "b", login: "x", unnamed: false } })] });
    const { shared, own } = planColumns(odd);
    expect(shared.map((column) => column.key)).toEqual(["login"]);
    expect(own.map((column) => column.key)).toEqual(["ip", "unnamed"]);
    expect(cellOf(odd.rows[0], own[1])).toEqual({ kind: "value", text: "0", marks: [], isExact: true });
    expect(cellOf(odd.rows[1], own[1])).toEqual({ kind: "value", text: "false", marks: [], isExact: true });
  });

  it("names the results in one order, and says nothing before there are any", () => {
    expect(outcomeSummary(plan())).toBe("");
    expect(outcomeSummary({ outcomes: { not_known: 1, created: 2, refused: 0 } })).toBe("2 created, 1 not known");
  });

  it("links to the page the menu links to", () => {
    expect(ADMIN_NAV.map((item) => item.to)).toContain(CREATE_WITH_AI_PATH);
  });
});

describe("whether an answer is a plan (AI-PLAN-25)", () => {
  it("a plan is, open or ended, and so is a page of them", () => {
    expect([plan(), done(), plan({ rows: [] })].map(isDevicePlan)).toEqual([true, true, true]);
    expect(isDevicePlanPage({ items: [plan()], total: 1, skip: 0, limit: 20 })).toBe(true);
  });

  // Every field the page draws or sends, one at a time, missing and of another type.
  const spoiled = Object.keys(plan())
    .filter((key) => !["finished_at"].includes(key))
    .flatMap((key) => [[key, "missing", undefined] as const, [key, "of another type", { an: "object", of: [1] }] as const]);
  it.each(spoiled)("a plan whose %s is %s is not", (key, _how, value) => {
    expect(isDevicePlan({ ...plan(), [key]: value })).toBe(false);
  });

  it.each([
    ["values", { ip: { nested: true } }],
    ["marks", { name: [], values: {}, from_template: [] }],
    ["marks", { name: ["bogus"], values: {}, from_template: [], missing: [] }],
    ["waits_for", "password"],
    ["result", "bogus"],
    ["result", undefined],
    ["reason", 7],
    ["refused", {}],
    ["name", null],
    ["number", "1"],
  ])("a row whose %s is %j is not", (key, value) => {
    expect(isDevicePlan(plan({ rows: [{ ...row(1), [key]: value } as never] }))).toBe(false);
  });

  it.each([null, undefined, "text", 5, [], { items: [] }, { items: [{}], total: 1 }])("%j is neither", (answer) => {
    expect(isDevicePlan(answer)).toBe(false);
    expect(isDevicePlanPage(answer as never)).toBe(false);
  });
});

describe("when a plan is read again by itself (AI-PLAN-23)", () => {
  const at = "2030-01-01T00:00:00Z";
  it.each([
    ["an open plan", plan(), null, null],
    ["an open plan after a lost confirm", plan(), 42, 42],
    ["a plan being written", plan({ state: "confirmed", confirmed_at: at }), null, Date.parse(at)],
    ["a plan that is done, after a lost confirm", done(), 42, null],
    ["an answer that is no plan", {} as never, 42, null],
    ["a plan not read yet, after a lost confirm", undefined, 42, 42],
    ["a plan not read yet", undefined, null, null],
  ])("%s", (_what, shown, lostAt, since) => {
    expect(planInFlightSince(shown, lostAt)).toBe(since);
  });
});

describe("what a failed request says (AI-PLAN-24, AI-PLAN-25)", () => {
  const failed = (status: number, data: unknown) => ({ response: { status, data } });
  const said = { code: "x", message: "No plan was made." };
  it.each([
    ["a 502 with a code", failed(502, { detail: said }), "No plan was made."],
    ["a 502 with a text alone", failed(502, { detail: "Bad gateway" }), "LOST"],
    ["a 502 whose message is no text", failed(502, { detail: { code: "x", message: {} } }), "LOST"],
    ["a 500", failed(500, "Internal Server Error"), "LOST"],
    ["a 503 with a text", failed(503, { detail: "AI provider is unreachable" }), "AI provider is unreachable"],
    ["a 503 from the gateway", failed(503, "no available server"), "LOST"],
    ["a 429 that is no quota's", failed(429, { detail: "Slow down" }), "Slow down"],
    ["a 409 with nothing to show", failed(409, {}), "The server refused the request."],
    ["no answer", new Error("Network Error"), "LOST"],
  ])("%s", (_what, err, text) => {
    expect(planFailureText(err, "LOST")).toBe(text);
  });
});

it("a text is counted in characters, as the service counts it", () => {
  expect([isSendable("\u{1F600}".repeat(5), 5), isSendable("abcdef", 5), isSendable(" \n", 5)]).toEqual([true, false, false]);
});

/**
 * A plan written short: `leaf-01=9?` is a row of that name whose address is 9 and marked "not
 * found in the text"; without the question mark it carries no mark. A `?` after the name marks the name.
 */
const written = (text: string): DevicePlan =>
  plan({
    rows: text.split(" ").map((each, index) => {
      const [name, ip] = each.split("=");
      return row(index + 1, {
        name: name.replace("?", ""),
        values: { ip: ip.replace("?", "") },
        marks: {
          name: name.endsWith("?") ? ["not_in_text"] : [],
          values: ip.endsWith("?") ? { ip: ["not_in_text"] } : {},
          from_template: [],
          missing: [],
        },
      });
    }),
  });

describe("which values a remark has, over every plan before (AI-PLAN-20)", () => {
  /** Every note of a plan's rows, by row name or `name.ip`. */
  const notesOf = (plans: readonly DevicePlan[]) => {
    const [last, ...before] = [...plans].reverse();
    const changes = planChanges(before, last);
    return last.rows.flatMap((each) =>
      ([[each.name, null], [`${each.name}.ip`, "ip"]] as const).flatMap(([place, key]) => {
        const note = remarkNote(changes, each, key);
        return note === null ? [] : [[place, note] as const];
      }),
    );
  };

  // The plans from the draft on, and the places of the last one that carry the note.
  it.each([
    ["the refinement that took it off", ["a=9? b=1", "a=9 b=9"], ["a.ip"]],
    ["one refinement later", ["a=9? b=1", "a=9 b=9", "a=9 b=9"], ["a.ip"]],
    ["five refinements later", ["a=9? b=1", "a=9 b=9", "a=9 b=9", "a=9 b=9", "a=9 b=9", "a=9 b=9"], ["a.ip"]],
    ["the device the remark gave it to is not told, at once or later", ["a=1 b=9?", "a=9 b=9", "a=9 b=9"], ["b.ip"]],
    ["the row was renamed by that refinement", ["a=9? b=1", "c=9 b=9", "c=9 b=9"], ["c.ip"]],
    ["the row was renamed by a later one", ["a=9? b=1", "a=9 b=9", "c=9 b=9", "c=9 b=9"], ["c.ip"]],
    ["a later refinement copied it to another row", ["a=9? b=1 c=2", "a=9 b=9 c=2", "a=9 b=9 c=9", "a=9 b=9 c=9"], ["a.ip", "c.ip"]],
    ["the rows changed places", ["a=9? b=1", "a=9 b=9", "b=9 a=9"], ["a.ip"]],
    ["the value was changed since", ["a=9? b=1", "a=9 b=9", "a=3 b=9"], []],
    ["it left and came back", ["a=9? b=1", "a=9 b=9", "a=3 b=9", "a=9 b=9"], ["a.ip"]],
    ["it was invented again and still carries the mark", ["a=9? b=1", "a=9 b=9", "a=1 b=1", "a=9? b=1"], []],
    ["a name", ["a?=1 b=2", "a=1 b=2", "a=1 b=2"], ["a"]],
    ["a name of one plan is a value of the next", ["x?=1 b=2", "x=1 b=x", "x=1 b=x"], ["x"]],
    ["a value that never had a mark", ["a=9 b=1", "a=9 b=9", "a=9 b=9"], []],
    ["a mark that is still there", ["a=9? b=1", "a=9? b=1", "a=9? b=2"], []],
    ["two rows of one name", ["a=9? a=1", "a=9 a=9", "a=9 a=9"], ["a.ip"]],
  ])("%s", (_what, texts, told) => {
    const lost = notesOf(texts.map(written)).filter(([, note]) => note === LOST_MARK_TEXT);
    expect(lost.map(([place]) => place).sort()).toEqual(told);
  });

  // Both notes that say that the assistant put a value on a row, by place.
  it.each([
    ["the row whose value it is now, at once", ["a=1 b=9?", "a=9 b=9"], { "a.ip": givenText(1), "b.ip": LOST_MARK_TEXT }],
    ["and on every later plan", ["a=1 b=9?", "a=9 b=9", "a=9 b=9", "a=9 b=9"], { "a.ip": givenText(1), "b.ip": LOST_MARK_TEXT }],
    ["two rows got it, and the remark named one", ["a=1 b=2 c=9?", "a=9 b=9 c=9"], { "a.ip": givenText(2), "b.ip": givenText(2), "c.ip": LOST_MARK_TEXT }],
    ["two rows got a value no plan had marked", ["a=1 b=2", "a=9 b=9"], { "a.ip": givenText(2), "b.ip": givenText(2) }],
    ["a new row and its name", ["a=1", "a=1 b=9"], { b: givenText(1), "b.ip": givenText(1) }],
    ["one row has it as its name and its value", ["a=1", "a=1 9=9"], { "9": givenText(1), "9.ip": givenText(1) }],
    ["a later refinement put it on another row", ["a=1 b=2", "a=9 b=2", "a=9 b=9"], { "a.ip": givenText(1), "b.ip": COPIED_TEXT }],
    ["it left the plan and a later remark has it", ["a=9 b=2", "a=1 b=2", "a=1 b=9"], { "a.ip": givenText(1), "b.ip": givenText(1) }],
    ["the draft had it, so it is the person's", ["a=9 b=2", "a=9 b=9"], {}],
    ["a value with a mark says that alone", ["a=1 b=2", "a=9? b=2"], {}],
  ])("%s", (_what, texts, told) => {
    expect(Object.fromEntries(notesOf(texts.map(written)))).toEqual(told);
  });

  it("an unmarked value that was marked in any plan before is told, and so is every other one that was not in the first text all along", () => {
    // Every history of three plans of two rows over two values, marked by the service's own rule:
    // a value is marked until a remark holds it, or it stands unmarked in the plan before.
    const values = ["8", "9"];
    const lists = values.flatMap((a) => values.map((b) => [a, b]));
    let told = 0;
    for (const text of [[], ["8"]]) for (const first of [[], ["9"], ["8", "9"]]) for (const second of [[], ["9"]]) {
      for (const one of lists) for (const two of lists) for (const three of lists) {
        let known = new Set<string>(text);
        const plans = [[text, one], [first, two], [second, three]].map(([remark, list], step) => {
          const holds = (value: string) => remark.includes(value) || (step > 0 && known.has(value));
          const made = written(list.map((value, at) => `${"ab"[at]}=${value}${holds(value) ? "" : "?"}`).join(" "));
          known = new Set(list.filter(holds));
          return made;
        });
        const [last, ...before] = [...plans].reverse();
        const changes = planChanges(before, last);
        last.rows.forEach((each, at) => {
          const value = String(each.values.ip);
          const isMarked = (one: DevicePlan) => one.rows.some((r) => r.values.ip === value && r.marks.values.ip !== undefined);
          const note = remarkNote(changes, each, "ip");
          if (isMarked(last)) return expect(note).toBeNull();
          // Its own from the draft on, or with a note: never without both a mark and a note.
          expect(note === null).toBe((text as string[]).includes(value) && one.includes(value) && two.includes(value));
          const step = isMarked(plans[1]) ? 2 : isMarked(plans[0]) ? 1 : 0;
          const lists3 = [one, two, three];
          const isGiven = step > 0 && lists3.slice(step).every((list) => list[at] === value) && lists3[step - 1][at] !== value;
          expect(note === LOST_MARK_TEXT).toBe(step > 0 && !isGiven);
          told += step > 0 && !isGiven ? 1 : 0;
        });
      }
    }
    expect(told).toBeGreaterThan(50);
  });
});

describe("which plan a lost request made (AI-PLAN-25)", () => {
  const lost = (over: Partial<LostPlan> = {}): LostPlan => ({ kind: "draft", from: null, at: 1, known: new Set(), found: null, ...over });
  const ids = (after: readonly LostPlan[]) => after.map((each) => each.found?.id ?? null);

  it.each([
    ["a new draft of the person's", lost(), plan({ id: "new" }), "new"],
    ["one the page knew before", lost({ known: new Set(["new"]) }), plan({ id: "new" }), null],
    ["another person's", lost(), plan({ id: "new", mine: false }), null],
    ["a refinement is no draft", lost(), plan({ id: "new", from_plan_id: "p" }), null],
    ["a refinement of that plan", lost({ from: "p" }), plan({ id: "new", from_plan_id: "p" }), "new"],
    ["a refinement of another plan", lost({ from: "p" }), plan({ id: "new", from_plan_id: "q" }), null],
  ])("%s", (_what, request, item, found) => {
    expect(ids(withFoundPlans([request], [item]))).toEqual([found]);
  });

  it("two lost requests share two plans out in their order, one plan is never both's, and nothing new is no change", () => {
    const requests = [lost({ at: 1 }), lost({ at: 2 })];
    const newestFirst = [plan({ id: "second" }), plan({ id: "first" })];
    const one = withFoundPlans(requests, newestFirst.slice(1));
    expect(ids(one)).toEqual(["first", null]);
    expect(ids(withFoundPlans(one, newestFirst))).toEqual(["first", "second"]);
    expect(ids(withFoundPlans(requests, newestFirst))).toEqual(["first", "second"]);
    expect(withFoundPlans(one, newestFirst.slice(1))).toBe(one);
  });
});
