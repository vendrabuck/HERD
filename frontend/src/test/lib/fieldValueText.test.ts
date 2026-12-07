// Unit tests for THE field value display rule (issue #1828): `fieldValueText`
// and the classification under it (`definedFieldTypes`, `isPasswordType`,
// `NON_PASSWORD_FIELD_TYPES`) in src/lib/untypedFieldKeys.ts, shared by the
// device page's fields and its ports section (INV-DEV-13, INV-PORT-11).
//
// The type list must be inventory's (INV-RED-4): `is the same list as
// inventory's NON_PASSWORD_FIELD_TYPES` reads `NON_PASSWORD_FIELD_TYPES` out of
// services/common/herd_common/field_masking.py and compares. Its limit: the
// read accepts one assignment of the name (a second statement that assigns it
// fails the test) whose value is `frozenset({...})` around a set display of
// plain double-quoted literals, on one line or several, with or without a
// type annotation; any other shape fails rather than being read wrongly, and
// the parity read's own tests pin each case. That file sits outside this
// app's Vite root and this tsconfig carries no Node types, so the read goes through process.getBuiltinModule with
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
    // A field retyped to boolean keeps what it stored: only a stored boolean
    // reads as Yes or No, anything else shows as stored.
    ["a boolean field holding the string false", "lacp", "false", "false"],
    ["a boolean field holding the string 0", "lacp", "0", "0"],
    ["a boolean field holding the number 0", "lacp", 0, "0"],
    ["a boolean field holding the string true", "lacp", "true", "true"],
    ["a boolean field holding the number 1", "lacp", 1, "1"],
    ["a boolean field holding an object", "lacp", { on: true }, '{"on":true}'],
    ["a boolean field holding a list", "lacp", [true, "x"], '[true,"x"]'],
    ["a string field holding an object", "speed", { a: 1, b: [2] }, '{"a":1,"b":[2]}'],
    ["a string field holding a list", "speed", ["10G", 1], '["10G",1]'],
    ["a string field holding an empty list", "speed", [], "[]"],
    ["a number field holding a string", "mtu", "9000", "9000"],
    ["a dropdown field holding a boolean", "mode", true, "true"],
    ["a password field holding an object", "secret", { a: 1 }, MASKED_FIELD_VALUE],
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

// The parity read, and its limits: the backend file must assign
// NON_PASSWORD_FIELD_TYPES exactly once, at the start of a line, as
// `frozenset({...})` around a set display of plain double-quoted literals; the
// assignment may span lines, carry a type annotation, and end the set with a
// trailing comma. Any other shape (a second statement that reassigns the name,
// a computed set, a single-quoted literal) fails here instead of being read
// wrongly.
const BACKEND_FILE = "services/common/herd_common/field_masking.py";
const FRONTEND_FILE = "frontend/src/lib/untypedFieldKeys.ts";
const PARITY_MESSAGE =
  `NON_PASSWORD_FIELD_TYPES differs between ${BACKEND_FILE} and ${FRONTEND_FILE}: ` +
  "edit both files so they list the same types";

function backendNonPasswordTypes(source: string): string[] {
  const assignments = source.match(/^NON_PASSWORD_FIELD_TYPES\b/gm) ?? [];
  if (assignments.length !== 1) {
    throw new Error(
      `${BACKEND_FILE} must assign NON_PASSWORD_FIELD_TYPES exactly once at the start of a line, ` +
        `found ${assignments.length}; keep it one statement so ${FRONTEND_FILE} can mirror it`,
    );
  }
  const match =
    /^NON_PASSWORD_FIELD_TYPES(?:\s*:[^=\n]+)?\s*=\s*frozenset\(\s*\{([^}]*)\}\s*,?\s*\)/m.exec(source);
  if (match === null) {
    throw new Error(
      `NON_PASSWORD_FIELD_TYPES in ${BACKEND_FILE} is not frozenset({...}) of plain string literals; ` +
        `edit it and ${FRONTEND_FILE} together`,
    );
  }
  return match[1]
    .split(",")
    .map((item) => item.trim())
    .filter((item) => item !== "")
    .map((item) => {
      // \x22 is the double quote, spelled so this regex holds no quote
      // character for the spec drift guard's literal scan to pair.
      const quoted = /^\x22([^\x22]*)\x22$/.exec(item);
      if (quoted === null) {
        throw new Error(`not a plain double-quoted literal in ${BACKEND_FILE}: ${item}`);
      }
      return quoted[1];
    })
    .sort();
}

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
    const source = nodeFs.readFileSync(new URL(`../../../../${BACKEND_FILE}`, HERE), "utf-8");
    expect([...NON_PASSWORD_FIELD_TYPES].sort(), PARITY_MESSAGE).toEqual(backendNonPasswordTypes(source));
  });
});

describe("the parity read of field_masking.py (issue #1828)", () => {
  const FRONTEND = [...NON_PASSWORD_FIELD_TYPES].sort();
  const ONE_LINE = 'NON_PASSWORD_FIELD_TYPES = frozenset({"string", "number", "boolean", "dropdown"})';

  it.each([
    ["the one-line form", `X = 1\n${ONE_LINE}\n`],
    [
      "a multi-line reformat with a trailing comma",
      'NON_PASSWORD_FIELD_TYPES = frozenset(\n    {\n        "string",\n        "number",\n        "boolean",\n        "dropdown",\n    }\n)\n',
    ],
    [
      "a type annotation",
      'NON_PASSWORD_FIELD_TYPES: frozenset[str] = frozenset({"string", "number", "boolean", "dropdown"})\n',
    ],
    ["a use of the name further down", `${ONE_LINE}\n\ndef f(t):\n    return t in NON_PASSWORD_FIELD_TYPES\n`],
  ])("reads %s as the frontend's list", (_kind, source) => {
    expect(backendNonPasswordTypes(source)).toEqual(FRONTEND);
  });

  it("differs from the frontend's list when the backend adds a type or drops one", () => {
    const added = ONE_LINE.replace('"dropdown"', '"dropdown", "ipv4"');
    const dropped = ONE_LINE.replace(', "dropdown"', "");
    expect(backendNonPasswordTypes(added)).not.toEqual(FRONTEND);
    expect(backendNonPasswordTypes(added)).toContain("ipv4");
    expect(backendNonPasswordTypes(dropped)).not.toEqual(FRONTEND);
    expect(backendNonPasswordTypes(dropped)).not.toContain("dropdown");
  });

  it.each([
    ["a second statement that reassigns the name", `${ONE_LINE}\nNON_PASSWORD_FIELD_TYPES = frozenset({"string"})\n`],
    ["an augmented reassignment", `${ONE_LINE}\nNON_PASSWORD_FIELD_TYPES |= {"ipv4"}\n`],
    ["no assignment", 'OTHER = frozenset({"string"})\n'],
    ["a computed set", "NON_PASSWORD_FIELD_TYPES = frozenset(TYPES)\n"],
    ["a single-quoted literal", "NON_PASSWORD_FIELD_TYPES = frozenset({'string', \"number\"})\n"],
  ])("refuses %s", (_kind, source) => {
    expect(() => backendNonPasswordTypes(source)).toThrow(BACKEND_FILE);
  });
});
