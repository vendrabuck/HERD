import { describe, expect, it } from "vitest";
import {
  restoreAnswerLostText,
  restoreNotTakenText,
  SAVE_REFUSED_AFTER_LANDING_TEXT,
  sameJson,
} from "@/lib/topologySaveConflict";

// Issue #1813 (TOPO-UI-11): after a Restore with no usable answer the editor
// compares the stored canvas with the version's as JSON values.
describe("sameJson", () => {
  it("objects are the same whatever their key order, at any depth", () => {
    expect(sameJson({ a: 1, b: { c: [1, { d: 2, e: 3 }] } }, { b: { c: [1, { e: 3, d: 2 }] }, a: 1 })).toBe(true);
  });

  it.each([
    ["a value differs", { a: 1 }, { a: 2 }],
    ["a key is missing", { a: 1, b: 2 }, { a: 1 }],
    ["a key is extra", { a: 1 }, { a: 1, b: undefined }],
    ["array order differs", [1, 2], [2, 1]],
    ["array length differs", [1, 2], [1, 2, 3]],
    ["an array against an object", [1], { 0: 1 }],
    ["null against an object", null, {}],
    ["a number against its text", 1, "1"],
    ["a nested node differs", { nodes: [{ id: "a" }] }, { nodes: [{ id: "b" }] }],
  ])("is false when %s", (_name, a, b) => {
    expect(sameJson(a, b)).toBe(false);
    expect(sameJson(b, a)).toBe(false);
  });

  it("is true for equal primitives, null, and empty containers", () => {
    expect(sameJson(null, null)).toBe(true);
    expect(sameJson("x", "x")).toBe(true);
    expect(sameJson([], [])).toBe(true);
    expect(sameJson({}, {})).toBe(true);
  });
});

describe("the lost-answer texts", () => {
  it("name the version", () => {
    expect(restoreNotTakenText(4)).toBe(
      "Restore of v4 was not stored when the topology was read again, and it may still be applied. The canvas on screen was not changed; if the restore is applied, Save will say the topology changed instead of replacing it. Open History again to check the version list before restoring v4 again.",
    );
    expect(restoreAnswerLostText(4)).toBe(
      "No usable answer came back, so v4 may have been restored, and the topology could not be read again. The canvas on screen was not changed; if the restore went through, Save will say the topology changed.",
    );
  });
});

// Issue #1887 (TOPO-UI-37): a Save refused after a landing is a toast, worded
// with no operator text.
describe("the late refusal text", () => {
  it("says the Save stored nothing and the canvas was replaced", () => {
    expect(SAVE_REFUSED_AFTER_LANDING_TEXT).toBe(
      "That Save stored nothing; the canvas on screen was replaced before its answer came back.",
    );
  });
});
