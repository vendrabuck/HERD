import { describe, expect, it } from "vitest";
import {
  cellOf,
  confirmBody,
  CREATE_WITH_AI_PATH,
  isDevicePlan,
  isDevicePlanPage,
  isSendable,
  missingPasswords,
  NO_PASSWORDS,
  outcomeSummary,
  planColumns,
  planFailureText,
  planInFlightSince,
  waitingFields,
  type TypedPasswords,
} from "@/lib/devicePlans";
import { ADMIN_NAV } from "@/lib/adminNav";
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
