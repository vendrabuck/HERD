import { describe, it, expect } from "vitest";
import {
  WEBHOOK_EVENT_TYPES,
  codePointLength,
  deliveryCounts,
  webhookCreateBody,
  webhookFormProblem,
  webhookName,
  type WebhookForm,
} from "@/lib/webhooks";
import formCases from "../fixtures/webhookFormCases.json";

// Each case's `accepted` was produced by the integration service's own
// WebhookCreate, and services/integration/tests/test_webhook_form_parity.py
// holds that schema to it, so the form below is judged against the server.
// A case marked `known_disagreement` is one the form sends and the server
// refuses (its `server_answer` is the running app's answer, which the parity
// test pins and the page test shows): the form is never stricter than the server.
type FormCase = {
  case: string;
  form: WebhookForm;
  body: Record<string, unknown>;
  accepted: boolean;
  known_disagreement?: string;
};
const CASES = formCases.cases as FormCase[];
const NAMED_CASES: (readonly [string, FormCase])[] = CASES.map((c) => [c.case, c] as const);

describe("the register form mirrors the server's schema (INTEG-UI-7)", () => {
  it("offers exactly the server's event names", () => {
    expect([...WEBHOOK_EVENT_TYPES]).toEqual(formCases.event_types);
  });

  it("covers both outcomes, so a check too strict or too lax on any field fails a case", () => {
    expect(new Set(CASES.map((c) => c.accepted))).toEqual(new Set([true, false]));
  });

  it.each(NAMED_CASES)("%s: refused by the form exactly when the server refuses it", (_name, c) => {
    expect(webhookFormProblem(c.form) === null).toBe(c.known_disagreement ? true : c.accepted);
  });

  it("the only cases the form sends and the server refuses are a NUL and a lone surrogate", () => {
    expect(CASES.filter((c) => c.known_disagreement).map((c) => [c.case, c.accepted])).toEqual([
      ["a URL containing NUL", false],
      ["a lone surrogate", false],
    ]);
  });

  it.each(NAMED_CASES)("%s: sends the body the server judged", (_name, c) => {
    expect(webhookCreateBody(c.form)).toEqual(c.body);
  });

  it("counts length in code points, as Python does, not UTF-16 units", () => {
    expect(codePointLength("")).toBe(0);
    expect(codePointLength("abc")).toBe(3);
    expect(codePointLength("\u{1D400}\u{1D400}")).toBe(2);
    // A lone surrogate is one code point to both sides.
    expect(codePointLength("\uD835")).toBe(1);
  });

  it.each([
    ["", "Target URL is required"],
    ["https://h/" + "a".repeat(2039), "Target URL is at most 2048 characters"],
    ["ftp://x", "Target URL must start with http:// or https://"],
  ])("names the URL problem for %j", (url, message) => {
    expect(webhookFormProblem({ target_url: url, event_types: ["reservation.created"], description: "" })).toBe(
      message,
    );
  });

  it.each([
    [[], "", "Choose at least one event"],
    [["reservation.deleted"], "", "Choose only the events listed"],
    [["reservation.created"], "d".repeat(1025), "Description is at most 1024 characters"],
  ])("names the problem for events %j", (events, description, message) => {
    expect(webhookFormProblem({ target_url: "https://x", event_types: events, description })).toBe(message);
  });
});

describe("webhookName", () => {
  it.each([
    [{ description: "billing receiver", target_url: "https://a" }, "billing receiver"],
    [{ description: null, target_url: "https://a" }, "https://a"],
    [{ description: "", target_url: "https://a" }, "https://a"],
    [{ description: "   ", target_url: "https://a" }, "https://a"],
    [{ description: " x ", target_url: "https://a" }, " x "],
  ])("names %j as %j", (webhook, name) => {
    expect(webhookName(webhook)).toBe(name);
  });
});

describe("deliveryCounts", () => {
  it("counts each status in first-seen order, unknown statuses included", () => {
    expect(
      deliveryCounts([{ status: "dead" }, { status: "delivered" }, { status: "dead" }, { status: "queued" }]),
    ).toEqual([
      ["dead", 2],
      ["delivered", 1],
      ["queued", 1],
    ]);
    expect(deliveryCounts([])).toEqual([]);
  });
});
