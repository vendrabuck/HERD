import { describe, expect, it } from "vitest";
import {
  draftRequest,
  hasPasswordField,
  isColumnsAnswerTo,
  namedLines,
  NO_TABLE,
  openFile,
  plainFields,
  tableBytes,
  TABLE_BYTES_MAX,
  TABLE_ROWS_MAX,
  withColumns,
  withFieldColumn,
  withFieldValue,
  withHeldBack,
  withMappingOf,
  withTable,
  withTemplate,
  type TableDraft,
} from "@/lib/devicePlanTables";
import type { DeviceTemplate } from "@/types/template.types";
import { column, columnsAnswer, sourceTable, withFields } from "../fixtures/planTables";

interface NodeFs {
  readFileSync(path: URL, encoding: "utf-8"): string;
}
const HERE = import.meta.url;
const nodeFs = (globalThis as unknown as { process: { getBuiltinModule(name: string): NodeFs } }).process.getBuiltinModule("node:fs");
const read = (path: string) => nodeFs.readFileSync(new URL(`../../../../${path}`, HERE), "utf-8");

/** A whole number a Python module gives a name, where it is written as a product. */
function constantOf(source: string, name: string): number {
  const found = new RegExp(`^${name} = ([0-9_ *]+)$`, "m").exec(source);
  if (!found) throw new Error(`no ${name}`);
  return found[1].split("*").reduce((product, factor) => product * Number(factor.replace(/_/g, "")), 1);
}

const TEMPLATE = withFields() as unknown as DeviceTemplate;

/** A draft in which everything that a change can make worthless is there. */
const full: TableDraft = {
  ...NO_TABLE,
  text: "a,b",
  file: { name: "x.csv", bytes: new Blob(["a,b"]) },
  columns: columnsAnswer(),
  isHeaderNamed: true,
  heldBack: new Set([3]),
  mappedBy: "person",
  nameColumn: 1,
  columnOf: new Map([["ip", 2]]),
  fill: new Map([["login", "root"]]),
  plans: new Set(["p"]),
};

describe("the page's limits are the service's (AI-TABLE-3)", () => {
  const source = read("services/ai-orchestrator/app/services/device_plan_table.py");
  it("the page stops no file the service would read, and says the count of rows it takes", () => {
    expect(TABLE_BYTES_MAX).toBe(constantOf(source, "TABLE_MAX_BYTES"));
    expect(TABLE_ROWS_MAX).toBe(constantOf(source, "MAX_TABLE_ROWS"));
  });
});

describe("what a change of the table makes worthless (AI-TABLE-16)", () => {
  const nothing = { columns: null, isHeaderNamed: false, nameColumn: null };
  it.each([
    ["the pasted text", withTable(full, { text: "c" }), []],
    ["the file", withTable(full, { file: null }), []],
    ["the separator", withTable(full, { separator: "tab" }), []],
    ["the template", withTemplate(full), [3]],
  ] as const)("another %s forgets the columns, the header line, the mapping, and the plans", (_what, after, held) => {
    expect(after).toMatchObject(nothing);
    expect([after.columnOf.size, after.plans.size]).toEqual([0, 0]);
    expect([...after.heldBack]).toEqual(held);
  });

  it("a typed value belongs to the template, not to the table", () => {
    expect([...withTable(full, { text: "c" }).fill]).toEqual([["login", "root"]]);
    expect(withTemplate(full).fill.size).toBe(0);
  });

  it("another header line forgets the mapping and the plans and keeps what the person holds back", () => {
    const after = withColumns(full, columnsAnswer({ header_line: 2 }), true);
    expect([after.nameColumn, after.columnOf.size, after.plans.size, [...after.heldBack]]).toEqual([null, 0, 0, [3]]);
  });

  it("the same line read again keeps them, but is a guess again when nobody named it", () => {
    const after = withColumns(full, columnsAnswer(), false);
    expect([after.nameColumn, after.columnOf.get("ip"), after.plans.has("p"), after.isHeaderNamed]).toEqual([1, 2, true, false]);
  });

  it("a column held back is used for nothing, and opened again it is still mapped to nothing", () => {
    const held = withHeldBack(withHeldBack(full, 1, true), 2, true);
    expect([held.nameColumn, held.columnOf.size]).toEqual([null, 0]);
    const open = withHeldBack(held, 2, false);
    expect([[...open.heldBack].sort(), open.columnOf.size]).toEqual([[1, 3], 0]);
  });
});

describe("what a draft of a table sends (AI-TABLE-16, AI-TABLE-17)", () => {
  const sent = (draft: TableDraft, by: "assistant" | "person" = draft.mappedBy) => draftRequest(draft, TEMPLATE, "CLOUD", by);

  it("nothing until the person named the header line", () => {
    expect(sent({ ...full, isHeaderNamed: false })).toBeNull();
    expect(sent({ ...full, columns: null })).toBeNull();
  });

  it("the line and the separator shown, the columns held back, the mapping, and the typed values", () => {
    expect(sent({ ...full, columns: columnsAnswer({ separator: "tab", header_line: 3 }) })).toMatchObject({
      template_id: TEMPLATE.id,
      topology_type: "CLOUD",
      separator: "tab",
      header_line: 3,
      held_back: [3],
      mapping: { name_column: 1, fields: [{ column: 2, field: "ip" }] },
      fill: { login: "root" },
    });
  });

  it("no mapping when the assistant is asked, whatever the person had mapped before", () => {
    const asked = sent({ ...full, fill: new Map([["ip", "10.0.0.9"]]) }, "assistant");
    expect([asked?.mapping, asked?.fill]).toEqual([null, { ip: "10.0.0.9" }]);
  });

  it("one source for a field: its column, and the typed value only where it has none", () => {
    expect(sent(withFieldValue(full, "ip", "10.0.0.9"))?.fill).toEqual({ login: "root" });
    expect(sent(withFieldColumn(withFieldValue(full, "ip", "10.0.0.9"), "ip", null))).toMatchObject({
      mapping: { fields: [] },
      fill: { ip: "10.0.0.9", login: "root" },
    });
    expect(sent(withFieldValue(full, "login", ""))?.fill).toEqual({});
  });

  it("nothing for a field the template has no more, a password field, or a column the table has not", () => {
    const odd = { ...full, columnOf: new Map([["gone", 2], ["password", 4]]), fill: new Map([["password", "x"]]), heldBack: new Set([3, 9]) };
    expect(sent(odd)).toMatchObject({ mapping: { fields: [] }, fill: {}, held_back: [3] });
  });

  it("the file in place of the text while there is one", async () => {
    const text = (blob: Blob) => blob.text();
    expect(await text(tableBytes({ ...full, text: "pasted", file: { name: "f", bytes: new Blob(["of the file"]) } }))).toBe("of the file");
    expect(await text(tableBytes({ ...full, text: "gr\u00fcn", file: null }))).toBe("gr\u00fcn");
  });
});

describe("the mapping of a plan, to be corrected (AI-TABLE-19)", () => {
  it("is the plan's own, by hand, with what was held back and typed", () => {
    const after = withMappingOf({ ...full, heldBack: new Set([1, 4]), isHeaderNamed: false }, sourceTable({
      filled: { login: "admin" },
      columns: [
        { number: 1, use: "used", header: "name", is_name: true, fields: ["login", "ip"], trimmed: 0 },
        { number: 2, use: "held_back", header: null, is_name: false, fields: [], trimmed: 0 },
        { number: 4, use: "held_back", header: null, is_name: false, fields: [], trimmed: 0 },
      ],
    }));
    expect(after).toMatchObject({ mappedBy: "person", nameColumn: 1, isHeaderNamed: true });
    expect([...after.columnOf]).toEqual([["login", 1], ["ip", 1]]);
    expect([...after.fill]).toEqual([["login", "admin"]]);
    // 1 is used by the plan; 4 is held back by HERD and, as before, by the person too.
    expect([...after.heldBack].sort()).toEqual([2, 4]);
  });

  it("opens a column the plan used, also one that HERD holds back and the person marked since", () => {
    const used = sourceTable({ columns: [{ number: 4, use: "used", header: "pw", is_name: false, fields: ["ip"], trimmed: 0 }] });
    expect([...withMappingOf({ ...full, heldBack: new Set([4]) }, used).heldBack]).toEqual([]);
  });

  it("holds back for the person no column that HERD alone held back", () => {
    expect([...withMappingOf({ ...full, heldBack: new Set() }, sourceTable()).heldBack]).toEqual([]);
  });
});

describe("the fields a table can fill", () => {
  const of = (...fields: object[]) => ({ sections: [{ name: "a", fields: fields.slice(0, 1) }, { name: "b", fields: fields.slice(1) }] }) as never;
  it("are all but the password fields, a field of no known type among those", () => {
    const template = of({ key: "ip", label: "IP", type: "string" }, { key: "pw", label: "P", type: "password" }, { key: "odd", label: "O" }, { key: "n", label: "", type: "number" });
    expect(plainFields(template)).toEqual([{ key: "ip", label: "IP" }, { key: "n", label: "n" }]);
    expect(hasPasswordField(template)).toBe(true);
    expect(hasPasswordField(of({ key: "ip", label: "IP", type: "string" }))).toBe(false);
  });
  it("hold a key two sections define once, and as a password when one of them says so", () => {
    expect(plainFields(of({ key: "x", label: "first", type: "string" }, { key: "x", label: "last", type: "string" }))).toEqual([{ key: "x", label: "last" }]);
    expect(plainFields(of({ key: "x", label: "a", type: "password" }, { key: "x", label: "b", type: "string" }))).toEqual([]);
  });
  it("are none of sections that cannot be read", () => {
    expect(plainFields({ sections: null } as never)).toEqual([]);
    expect(plainFields({ sections: [null, { name: "a" }, { fields: [null, { key: "a", type: "string" }] }] } as never)).toEqual([{ key: "a", label: "a" }]);
  });
});

describe("an answer about the columns", () => {
  const asked = { separator: null, header_line: null };
  const KEYS = Object.keys(columnsAnswer());
  it.each(KEYS)("without %s is no answer", (key) => {
    const answer: Record<string, unknown> = { ...columnsAnswer() };
    delete answer[key];
    expect(isColumnsAnswerTo(asked)(answer)).toBe(false);
  });
  const COLUMN_KEYS = Object.keys(column(1, "a"));
  it.each(COLUMN_KEYS)("with a column without %s is no answer", (key) => {
    const broken: Record<string, unknown> = { ...column(1, "a") };
    delete broken[key];
    expect(isColumnsAnswerTo(asked)({ ...columnsAnswer(), columns: [broken] })).toBe(false);
  });
  it("is one only for the line and the separator that were asked for, and only with words the page has", () => {
    expect(isColumnsAnswerTo(asked)(columnsAnswer())).toBe(true);
    expect(isColumnsAnswerTo({ separator: "comma", header_line: 1 })(columnsAnswer())).toBe(true);
    expect(isColumnsAnswerTo({ separator: null, header_line: 2 })(columnsAnswer())).toBe(false);
    expect(isColumnsAnswerTo({ separator: "tab", header_line: null })(columnsAnswer())).toBe(false);
    for (const held_back of ["another_reason", "constructor"]) {
      expect(isColumnsAnswerTo(asked)(columnsAnswer({ columns: [column(1, "a", { held_back: held_back as never })] }))).toBe(false);
    }
  });
});

it("names every line, and lines that follow each other as a run", () => {
  expect([namedLines([4]), namedLines([4, 5]), namedLines([2, 4, 5, 6, 9])]).toEqual(["line 4", "lines 4 to 5", "lines 2, 4 to 6, 9"]);
});

it("a file is read once, and one that cannot be read is none", async () => {
  const opened = await openFile(new File(["a;b"], "devices.csv"));
  expect([opened?.name, await opened?.bytes.text()]).toEqual(["devices.csv", "a;b"]);
  const broken = { name: "x", arrayBuffer: () => Promise.reject(new DOMException("gone", "NotReadableError")) };
  expect(await openFile(broken as never)).toBeNull();
});
