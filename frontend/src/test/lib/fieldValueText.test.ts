// Unit tests for THE field value display rule (issue #1828): `fieldValueText`
// and the classification under it (`definedFieldTypes`, `isPasswordType`,
// `NON_PASSWORD_FIELD_TYPES`) in src/lib/untypedFieldKeys.ts, shared by the
// device page's fields and its ports section (INV-DEV-13, INV-PORT-11).
//
// The type list must be inventory's (INV-RED-4): the last test reads
// `NON_PASSWORD_FIELD_TYPES` out of services/common/herd_common/field_masking.py
// and compares. That file sits outside this app's Vite root and this tsconfig
// carries no Node types, so the read goes through process.getBuiltinModule with
// a local type, as src/test/manual/manualSearch.test.ts reads the manual.
import { describe, expect, it } from "vitest";
import {
  MASKED_FIELD_VALUE,
  NON_PASSWORD_FIELD_TYPES,
  definedFieldTypes,
  fieldValueText,
  isPasswordType,
} from "@/lib/untypedFieldKeys";
import type { FieldType } from "@/types/template.types";

interface NodeFs {
  readFileSync(path: URL, encoding: "utf-8"): string;
}
const nodeFs = (
  globalThis as unknown as { process: { getBuiltinModule(id: string): unknown } }
).process.getBuiltinModule("node:fs") as NodeFs;
const HERE = import.meta.url;

// Compile-time half of the parity: every field type the template schema allows
// other than `password` is listed (the `satisfies` in the module already
// refuses a listed type the schema does not allow).
type Listed = (typeof NON_PASSWORD_FIELD_TYPES)[number];
type Unlisted = Exclude<Exclude<FieldType, "password">, Listed>;
const EVERY_NON_PASSWORD_TYPE_LISTED: [Unlisted] extends [never] ? true : false = true;

// One port template holding one field of each kind the rule distinguishes.
const SECTIONS = [
  {
    name: "Link",
    fields: [
      { key: "secret", label: "Secret", type: "password" },
      { key: "speed", label: "Speed", type: "string" },
      { key: "mtu", label: "MTU", type: "number" },
      { key: "lacp", label: "LACP", type: "boolean" },
      { key: "mode", label: "Mode", type: "dropdown", options: ["access", "trunk"] },
      { key: "untyped", label: "No type" },
      { key: "legacy", label: "Old type", type: "text" },
      { key: "odd", label: "Not a string", type: 7 },
    ],
  },
];

describe("fieldValueText (issue #1828)", () => {
  const types = definedFieldTypes(SECTIONS);

  it.each([
    ["a password field", "secret", "hunter2", MASKED_FIELD_VALUE],
    ["a password field already masked by the server", "secret", MASKED_FIELD_VALUE, MASKED_FIELD_VALUE],
    ["a string field", "speed", "10G", "10G"],
    ["a number field", "mtu", 9000, "9000"],
    ["a number field holding zero", "mtu", 0, "0"],
    ["a boolean field holding true", "lacp", true, "Yes"],
    ["a boolean field holding false", "lacp", false, "No"],
    ["a dropdown field", "mode", "trunk", "trunk"],
    ["a field with no type", "untyped", "v1", MASKED_FIELD_VALUE],
    ["a field whose type is not a known one", "legacy", "v2", MASKED_FIELD_VALUE],
    ["a field whose type is not a string", "odd", "v3", MASKED_FIELD_VALUE],
    ["a key the template does not define", "renamed_away", "v4", MASKED_FIELD_VALUE],
    ["a key that is another case of a string field", "SPEED", "10G", MASKED_FIELD_VALUE],
    ["a key named like an inherited member", "constructor", "v5", MASKED_FIELD_VALUE],
  ])("shows %s as the rule says", (_kind, key, value, shown) => {
    expect(fieldValueText(types, key, value)).toBe(shown);
  });

  it.each([
    ["missing", undefined],
    ["null", null],
    ["the empty string", ""],
  ])("shows an empty value (%s) as -, under every kind of key", (_kind, value) => {
    for (const key of ["secret", "speed", "lacp", "untyped", "renamed_away"]) {
      expect(fieldValueText(types, key, value)).toBe("-");
    }
    expect(fieldValueText(null, "speed", value)).toBe("-");
  });

  it("masks every non-empty value of a row whose template is not loaded", () => {
    for (const value of ["10G", 9000, true, false, 0]) {
      expect(fieldValueText(null, "speed", value)).toBe(MASKED_FIELD_VALUE);
    }
  });

  it("masks every non-empty value of a template that defines no field", () => {
    expect(fieldValueText(definedFieldTypes([]), "speed", "10G")).toBe(MASKED_FIELD_VALUE);
    expect(fieldValueText(definedFieldTypes([{ name: "Empty", fields: [] }]), "speed", "10G")).toBe(
      MASKED_FIELD_VALUE,
    );
  });
});

describe("definedFieldTypes (issue #1828)", () => {
  it("keeps a key defined twice as a password if either definition is one, in either order", () => {
    const passwordFirst = definedFieldTypes([
      { name: "A", fields: [{ key: "k", label: "K", type: "password" }] },
      { name: "B", fields: [{ key: "k", label: "K", type: "string" }] },
    ]);
    const passwordSecond = definedFieldTypes([
      { name: "A", fields: [{ key: "k", label: "K", type: "string" }] },
      { name: "B", fields: [{ key: "k", label: "K", type: "password" }] },
    ]);
    const untypedSecond = definedFieldTypes([
      { name: "A", fields: [{ key: "k", label: "K", type: "string" }] },
      { name: "B", fields: [{ key: "k", label: "K" }] },
    ]);
    for (const types of [passwordFirst, passwordSecond, untypedSecond]) {
      expect(fieldValueText(types, "k", "v")).toBe(MASKED_FIELD_VALUE);
    }
    const bothString = definedFieldTypes([
      { name: "A", fields: [{ key: "k", label: "K", type: "string" }] },
      { name: "B", fields: [{ key: "k", label: "K", type: "string" }] },
    ]);
    expect(fieldValueText(bothString, "k", "v")).toBe("v");
  });

  it("defines nothing from malformed sections and fields", () => {
    for (const sections of [null, undefined, "sections", 3, {}, { fields: [] }]) {
      expect(definedFieldTypes(sections).size).toBe(0);
    }
    const types = definedFieldTypes([
      null,
      "section",
      { name: "No fields" },
      { name: "Fields not a list", fields: { key: "a", type: "string" } },
      {
        name: "Bad fields",
        fields: [null, "field", [], { label: "no key", type: "string" }, { key: "", type: "string" }, { key: 5, type: "string" }],
      },
      { name: "Good", fields: [{ key: "ok", type: "string" }] },
    ]);
    expect([...types.keys()]).toEqual(["ok"]);
  });
});

describe("NON_PASSWORD_FIELD_TYPES (issue #1828)", () => {
  it("is exactly the template schema's types other than password", () => {
    expect(EVERY_NON_PASSWORD_TYPE_LISTED).toBe(true);
    expect([...NON_PASSWORD_FIELD_TYPES].sort()).toEqual(["boolean", "dropdown", "number", "string"]);
    for (const type of NON_PASSWORD_FIELD_TYPES) expect(isPasswordType(type)).toBe(false);
    for (const type of ["password", undefined, null, "", "text", "String", 1, true]) {
      expect(isPasswordType(type)).toBe(true);
    }
  });

  it("is the same list as inventory's NON_PASSWORD_FIELD_TYPES (INV-RED-4)", () => {
    const source = nodeFs.readFileSync(
      new URL("../../../../services/common/herd_common/field_masking.py", HERE),
      "utf-8",
    );
    const match = /^NON_PASSWORD_FIELD_TYPES = frozenset\(\{([^}]*)\}\)$/m.exec(source);
    expect(match, "NON_PASSWORD_FIELD_TYPES = frozenset({...}) not found").not.toBeNull();
    const backend = (match as RegExpExecArray)[1]
      .split(",")
      .map((item) => item.trim())
      .filter((item) => item !== "")
      .map((item) => {
        const quoted = /^"([^"]*)"$/.exec(item);
        expect(quoted, `not a plain string literal: ${item}`).not.toBeNull();
        return (quoted as RegExpExecArray)[1];
      });
    expect([...NON_PASSWORD_FIELD_TYPES].sort()).toEqual(backend.sort());
  });
});
