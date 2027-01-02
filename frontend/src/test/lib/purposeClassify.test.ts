import { describe, it, expect } from "vitest";
import {
  PURPOSE_CLASSIFY_OUTCOME_MESSAGES,
  suggestionDistribution,
  suggestionTopCategory,
  suggestionTopShare,
} from "@/lib/purposeClassify";
import type { PurposeClassification } from "@/types/reservation.types";

// A suggestion answered with keys withheld (RES-PURPOSE-17, issue #1904) can miss any
// field, and a stored one holds whatever JSON the classifier wrote beyond a string
// top category: these readers must take only a value of the right type.

const BASE = {
  distribution: [
    { category: "training", probability: 0.65 },
    { category: "qa_regression", probability: 0.25 },
  ],
  top_category: "training",
  pass: "end",
  model: "test-model",
  rationale: "r",
  generated_at: "2026-06-01T12:00:00Z",
  signals_used: [],
};

// Builds a suggestion with one field set to a value of any type, the way an answer
// can carry it at run time whatever the declared type says.
function withField(field: string, value: unknown): PurposeClassification {
  return { ...BASE, [field]: value } as unknown as PurposeClassification;
}

function without(field: string): PurposeClassification {
  const copy: Record<string, unknown> = { ...BASE };
  delete copy[field];
  return copy as unknown as PurposeClassification;
}

describe("suggestionTopCategory", () => {
  it("returns a string top category as it is", () => {
    expect(suggestionTopCategory(withField("top_category", "training"))).toBe("training");
    expect(suggestionTopCategory(withField("top_category", ""))).toBe("");
  });

  it.each([
    ["a number", 7],
    ["an object", { name: "training" }],
    ["an array", ["training"]],
    ["null", null],
    ["a boolean", true],
  ])("returns null for %s", (_label, value) => {
    expect(suggestionTopCategory(withField("top_category", value))).toBeNull();
  });

  it("returns null when the key is absent or there is no suggestion", () => {
    expect(suggestionTopCategory(without("top_category"))).toBeNull();
    expect(suggestionTopCategory(null)).toBeNull();
    expect(suggestionTopCategory(undefined)).toBeNull();
  });
});

describe("suggestionDistribution", () => {
  it("returns an array distribution as it is", () => {
    const suggestion = withField("distribution", BASE.distribution);
    expect(suggestionDistribution(suggestion)).toBe(BASE.distribution);
  });

  it.each([
    ["an object", { training: 0.65 }],
    ["a string", "training"],
    ["null", null],
    ["a number", 0.65],
  ])("returns an empty list for %s", (_label, value) => {
    expect(suggestionDistribution(withField("distribution", value))).toEqual([]);
  });

  it("returns an empty list when the key is absent or there is no suggestion", () => {
    expect(suggestionDistribution(without("distribution"))).toEqual([]);
    expect(suggestionDistribution(null)).toEqual([]);
    expect(suggestionDistribution(undefined)).toEqual([]);
  });
});

describe("suggestionTopShare", () => {
  it("returns the top category's own probability, not the first entry's", () => {
    const suggestion = withField("distribution", [
      { category: "qa_regression", probability: 0.25 },
      { category: "training", probability: 0.65 },
    ]);
    expect(suggestionTopShare(suggestion)).toBe(0.65);
  });

  it("returns the share when the top entry is first, zero included", () => {
    expect(suggestionTopShare(withField("distribution", BASE.distribution))).toBe(0.65);
    expect(
      suggestionTopShare(withField("distribution", [{ category: "training", probability: 0 }])),
    ).toBe(0);
  });

  it("returns null when no top category is shown, whatever the distribution holds", () => {
    expect(suggestionTopShare(without("top_category"))).toBeNull();
    expect(suggestionTopShare(withField("top_category", 7))).toBeNull();
    // An entry whose category is null still names no shown top category.
    const nullCategory = {
      ...BASE,
      top_category: null,
      distribution: [{ category: null, probability: 0.5 }],
    } as unknown as PurposeClassification;
    expect(suggestionTopShare(nullCategory)).toBeNull();
  });

  it("returns null when no entry names the top category", () => {
    const suggestion = withField("distribution", [
      { category: "qa_regression", probability: 0.25 },
      { category: "other", probability: 0.1 },
    ]);
    expect(suggestionTopShare(suggestion)).toBeNull();
  });

  it("returns null when the distribution is absent or not a list", () => {
    expect(suggestionTopShare(without("distribution"))).toBeNull();
    expect(suggestionTopShare(withField("distribution", { training: 0.65 }))).toBeNull();
    expect(suggestionTopShare(withField("distribution", "training"))).toBeNull();
    expect(suggestionTopShare(withField("distribution", null))).toBeNull();
  });

  it("passes over entries that are not objects and takes the top category's entry", () => {
    const suggestion = withField("distribution", [
      null,
      "training",
      7,
      ["training", 0.9],
      { category: "training", probability: 0.4 },
    ]);
    expect(suggestionTopShare(suggestion)).toBe(0.4);
  });

  it.each([
    ["a string", "0.65"],
    ["null", null],
    ["an object", { value: 0.65 }],
  ])("returns null when the top category's entry has %s as its probability", (_label, p) => {
    const suggestion = withField("distribution", [{ category: "training", probability: p }]);
    expect(suggestionTopShare(suggestion)).toBeNull();
  });

  it("returns null when the top category's entry has no probability", () => {
    const suggestion = withField("distribution", [{ category: "training" }]);
    expect(suggestionTopShare(suggestion)).toBeNull();
  });
});

describe("the sentence of an answer that could not be used (RES-PURPOSE-13)", () => {
  it("says so, and names the limit that can cut an answer off", () => {
    expect(PURPOSE_CLASSIFY_OUTCOME_MESSAGES.unusable).toBe(
      "The AI's answer could not be used, so there is no suggestion. Try again. If it keeps happening, check the AI orchestrator logs: the answer may be cut off at AI_MAX_TOKENS.",
    );
  });
});
