import { describe, expect, it } from "vitest";

import { canvasPosition, canvasRecord, canvasText } from "@/lib/canvasValues";

// Issue #1784: the readers every node and line component, and every page
// helper that names a node, reads a stored canvas part through.

describe("canvasRecord", () => {
  it.each([
    ["undefined", undefined],
    ["null", null],
    ["an empty string", ""],
    ["a string", "text"],
    ["zero", 0],
    ["a number", 7],
    ["NaN", Number.NaN],
    ["Infinity", Number.POSITIVE_INFINITY],
    ["true", true],
    ["false", false],
    ["an empty list", []],
    ["a list of objects", [{ label: "x" }]],
  ])("reads %s as an empty object", (_name, value) => {
    expect(canvasRecord(value)).toEqual({});
    expect(Array.isArray(canvasRecord(value))).toBe(false);
  });

  it.each([
    ["an empty object", {}],
    ["an object", { label: "x" }],
    ["a nested object", { element: { label: { deeper: [1, 2] } } }],
  ])("reads %s as itself, the same object", (_name, value) => {
    expect(canvasRecord(value)).toBe(value);
  });

  it("keeps an own entry named __proto__ (the object is handed back, not copied)", () => {
    const value: unknown = JSON.parse('{"__proto__": {"x": 1}, "label": "a"}');
    const read = canvasRecord(value);
    expect(Object.prototype.hasOwnProperty.call(read, "__proto__")).toBe(true);
    expect(read.label).toBe("a");
  });
});

describe("canvasText", () => {
  it.each([
    ["a string", "eth0", "eth0"],
    ["an empty string", "", ""],
    ["a string of spaces", "  ", "  "],
    ["zero", 0, "0"],
    ["a number", 7, "7"],
    ["a negative fraction", -1.5, "-1.5"],
    ["true", true, "true"],
    ["false", false, "false"],
  ])("draws %s as its text", (_name, value, shown) => {
    expect(canvasText(value, "fallback")).toBe(shown);
  });

  it.each([
    ["undefined", undefined],
    ["null", null],
    ["NaN", Number.NaN],
    ["Infinity", Number.POSITIVE_INFINITY],
    ["minus Infinity", Number.NEGATIVE_INFINITY],
    ["an empty object", {}],
    ["an object", { label: "x" }],
    ["a nested object", { label: { text: "x" } }],
    ["an empty list", []],
    ["a list of strings", ["x"]],
    ["a list of objects", [{ label: "x" }]],
  ])("draws %s as the fallback", (_name, value) => {
    expect(canvasText(value, "fallback")).toBe("fallback");
    expect(canvasText(value, "")).toBe("");
  });
});

describe("canvasPosition", () => {
  it.each([
    ["the origin", { x: 0, y: 0 }],
    ["fractions", { x: 10.5, y: -20.25 }],
    ["a position with other keys", { x: 1, y: 2, z: "kept" }],
  ])("hands back %s as the same object", (_name, value) => {
    expect(canvasPosition(value)).toBe(value);
  });

  it.each([
    ["undefined", undefined],
    ["null", null],
    ["a string", "0,0"],
    ["a number", 7],
    ["true", true],
    ["a list", [1, 2]],
    ["an empty object", {}],
    ["an object without y", { x: 1 }],
    ["text coordinates", { x: "1", y: "2" }],
    ["null coordinates", { x: null, y: null }],
    ["NaN", { x: Number.NaN, y: 0 }],
    ["Infinity", { x: 0, y: Number.POSITIVE_INFINITY }],
    ["object coordinates", { x: { v: 1 }, y: [2] }],
  ])("reads %s as the origin", (_name, value) => {
    expect(canvasPosition(value)).toEqual({ x: 0, y: 0 });
  });
});
