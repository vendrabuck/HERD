import { render, screen } from "@testing-library/react";
import { describe, it, expect } from "vitest";
import { ownValue } from "@/lib/ownValue";
import { humanizePurposeCategory, purposeCategoryLabel } from "@/lib/purposeCategories";
import { PurposeCategoryTag } from "@/components/reservations/PurposeCategoryTag";
import { INHERITED_MEMBER_NAMES, ownEntries } from "../inheritedMemberNames";

// Issue #1772: a lookup by a user-chosen key answers only from the object's
// own entries, whatever the key is named.

describe("INHERITED_MEMBER_NAMES", () => {
  it("covers the member names the issue names, each a valid template field key", () => {
    for (const name of ["constructor", "toString", "valueOf", "hasOwnProperty", "__proto__"]) {
      expect(INHERITED_MEMBER_NAMES).toContain(name);
    }
    for (const name of INHERITED_MEMBER_NAMES) expect(name).toMatch(/^[A-Za-z0-9_]+$/);
  });

  it("ownEntries holds every name as an own entry and keeps the plain prototype", () => {
    const record = ownEntries(INHERITED_MEMBER_NAMES, (name) => `v-${name}`);
    expect(Object.keys(record)).toEqual([...INHERITED_MEMBER_NAMES]);
    expect(Object.getPrototypeOf(record)).toBe(Object.prototype);
  });
});

describe("ownValue", () => {
  it.each(INHERITED_MEMBER_NAMES)("reads %s as absent from an object that does not hold it", (name) => {
    expect(ownValue({}, name)).toBeUndefined();
    expect(ownValue({ other: "x" }, name)).toBeUndefined();
  });

  it.each(INHERITED_MEMBER_NAMES)("reads %s as stored from an object that holds it", (name) => {
    const record = ownEntries(INHERITED_MEMBER_NAMES, (n) => `v-${n}`);
    expect(ownValue(record, name)).toBe(`v-${name}`);
  });

  it("answers a stored falsy value as itself, not as absent", () => {
    const record = ownEntries(["toString", "valueOf", "constructor"], (n) =>
      n === "toString" ? "" : n === "valueOf" ? 0 : false,
    );
    expect(ownValue(record, "toString")).toBe("");
    expect(ownValue(record, "valueOf")).toBe(0);
    expect(ownValue(record, "constructor")).toBe(false);
  });

  it("still reads other keys when the data holds an entry named hasOwnProperty", () => {
    const record = ownEntries(["hasOwnProperty", "hostname"], (n) => `v-${n}`);
    expect(ownValue(record, "hostname")).toBe("v-hostname");
    expect(ownValue(record, "missing")).toBeUndefined();
  });

  it("reads an ordinary key as before", () => {
    expect(ownValue({ hostname: "r1" }, "hostname")).toBe("r1");
    expect(ownValue({ hostname: "r1" }, "mgmt_ip")).toBeUndefined();
  });
});

describe("purposeCategoryLabel and PurposeCategoryTag with a category named like an inherited member", () => {
  it.each(INHERITED_MEMBER_NAMES)("labels a configured category %s by its humanized name", (name) => {
    const humanized = humanizePurposeCategory(name);
    expect(purposeCategoryLabel(name)).toBe(humanized);
    render(<PurposeCategoryTag category={name} />);
    expect(screen.getByText(humanized, { exact: true })).toBeInTheDocument();
  });

  it("humanizes the named members as words", () => {
    expect(purposeCategoryLabel("toString")).toBe("ToString");
    expect(purposeCategoryLabel("constructor")).toBe("Constructor");
    expect(purposeCategoryLabel("__proto__")).toBe("Proto");
    expect(purposeCategoryLabel("hasOwnProperty")).toBe("HasOwnProperty");
  });

  it("keeps the shipped labels", () => {
    expect(purposeCategoryLabel("qa_regression")).toBe("QA and regression");
    expect(purposeCategoryLabel("other")).toBe("Other");
  });
});
