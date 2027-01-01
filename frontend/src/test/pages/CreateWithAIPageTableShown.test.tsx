import { render, screen, waitFor, within } from "@testing-library/react";
import { HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { PlanRows } from "@/components/admin/device-plans/PlanRows";
import { rowLookLabels, rowLooks } from "@/lib/devicePlanLooks";
import { isDevicePlan, MARK_LABELS, OUTCOME_LABELS, planColumns } from "@/lib/devicePlans";
import { HELD_BACK_LABELS, SEPARATOR_LABELS } from "@/lib/devicePlanTables";
import type { DevicePlan, DevicePlanRow, DevicePlanTableColumns } from "@/types/devicePlan.types";
import { button, FIELDS, fakeService, plan, PLAN_A, PLAN_B, renderCreateWithAI, row } from "../fixtures/devicePlans";
import { column, columnsAnswer, fakeTables, rowSource, sourceTable, tablePlan, toColumns } from "../fixtures/planTables";

/**
 * ADM-2 on the page of a table: everything the service can say of one has a place where a
 * person reads it (AI-TABLE-18). The keys are read from the contract snapshot, so one the
 * service gains later, with no entry here, is a red test.
 */
type Snapshot = { schemas: Record<string, { properties: Record<string, unknown> }> };
// Through a glob, since the image of the frontend is built without the rest of the repository.
const [{ schemas }] = Object.values(
  import.meta.glob<Snapshot>("../../../../tests/contract/snapshots/ai.json", { import: "default", eager: true }),
);
const keysOf = (schema: string) => Object.keys(schemas[schema].properties).sort();

/** The text of the page, without what only a screen reader gets. */
const pageText = () => (document.body.textContent ?? "").replace(/\s+/g, " ");

/** A key of an answer, and what is on the page only when that key says something. */
type Said<T> = Record<string, [over: T, words: RegExp]>;

/** The service's own source: the snapshot has the keys of an answer, and not which values one can have. */
const SERVICE = Object.values(
  import.meta.glob<string>("../../../../services/ai-orchestrator/app/{services,schemas}/device_plan*.py", { query: "?raw", import: "default", eager: true }),
).join("\n");
/** The texts between `from` and the first `to` after it. `from` stands in the service once, or nobody knows which was meant. */
function textsIn(from: string, to: string, text: RegExp): string[] {
  const [, after, ...more] = SERVICE.split(from);
  if (after === undefined || more.length > 0) throw new Error(`not once in the service: ${from}`);
  return [...after.slice(0, after.indexOf(to)).matchAll(text)].map(([, value]) => value).sort();
}
const valuesOf = (declared: string) => textsIn(`\n${declared} Literal[`, "]", /\x22([^\x22]+)\x22/g);

it("every value the service can give a mark, a reason, a separator, a use, or a result has its words, so one it gains later is missed here", () => {
  expect(Object.keys(MARK_LABELS).sort()).toEqual(valuesOf("Mark ="));
  expect(Object.keys(HELD_BACK_LABELS).sort()).toEqual(valuesOf("HeldBack ="));
  expect(Object.keys(SEPARATOR_LABELS).sort()).toEqual(valuesOf("SeparatorName ="));
  const results = textsIn("\nclass RowOutcome(", "\n\n\n", /^ {4}\w+ = \x22([^\x22]+)\x22$/gm);
  expect(Object.keys(OUTCOME_LABELS).sort()).toEqual(results);
  // Each mark and each result is a filter of the list too.
  for (const look of [...valuesOf("Mark ="), ...results]) expect(rowLookLabels(1)).toHaveProperty(look);
  // An answer with a use or a mapper the page has no words for is not shown at all.
  expect(valuesOf("    use:")).toEqual(["held_back", "not_used", "used"]);
  expect(valuesOf("    mapped_by:")).toEqual(["assistant", "person"]);
});

describe("everything the service says of the columns is on the page before a draft", () => {
  const TABLE_SAYS: Said<Partial<DevicePlanTableColumns>> = {
    separator: [{ separator: "semicolon" }, /Semicolon between the columns/],
    header_line: [{ header_line: 4 }, /HERD took line 4/],
    header_looks_like_device: [{ header_looks_like_device: true }, /Line 1 reads like one of the devices/],
    lines_like_headers: [{ lines_like_headers: [3] }, /Line 3: a cell reads like the name of a password or a key, so the real headers may be there/],
    rows: [{ rows: 431 }, /431 rows of devices/],
    empty_lines: [{ empty_lines: 7 }, /7 empty lines skipped/],
    lines_above: [{ lines_above: 2 }, /2 rows above the headers not read/],
    short_lines: [{ short_lines: [5, 6, 9] }, /Lines 5 to 6, 9: fewer cells than/],
    long_lines: [{ long_lines: [12] }, /Line 12: more cells than the header has\. HERD leaves this device out/],
    extra_lines: [{ extra_lines: [13] }, /Line 13: more cells than the header or most lines have, the last ones empty/],
    rows_over_lines: [{ rows_over_lines: [17] }, /Line 17: a quotation mark carries the row over more than one line/],
    columns: [{ columns: [column(1, "a header of its own")] }, /a header of its own/],
  };
  const COLUMN_SAYS: Said<Partial<DevicePlanTableColumns>> = {
    number: [{ columns: [column(41, "x")] }, /41/],
    header: [{ columns: [column(1, "Rack <b>unit</b>")] }, /Rack <b>unit<\/b>/],
    held_back: [{ columns: [column(1, "x", { held_back: "credential_name", shapes: {} })] }, /Nothing: its header reads like the name of a password or a key/],
    shapes: [{ columns: [column(1, "x", { shapes: { "MAC address": 3, empty: 2 } })] }, /MAC address \(3\), empty \(2\)/],
    trimmed: [{ columns: [column(1, "x", { trimmed: 11 })] }, /Spaces removed at the ends of 11 cells/],
  };

  it("no key of either answer is without a place", () => {
    expect(Object.keys(TABLE_SAYS).sort()).toEqual(keysOf("TableColumnsResponse"));
    expect(Object.keys(COLUMN_SAYS).sort()).toEqual(keysOf("TableColumnResponse"));
  });

  it.each([...Object.entries(TABLE_SAYS), ...Object.entries(COLUMN_SAYS)])("%s", async (_key, [over, words]) => {
    const tables = fakeTables();
    tables.columns = () => HttpResponse.json(columnsAnswer({ columns: [column(1, "name")], ...over }));
    const { user } = renderCreateWithAI();
    await toColumns(user);
    expect(pageText()).toMatch(words);
  });

  it("without headers a long line is held against most lines", async () => {
    const tables = fakeTables();
    tables.columns = () => HttpResponse.json(columnsAnswer({ header_line: 0, long_lines: [4], short_lines: [5] }));
    const { user } = renderCreateWithAI();
    await toColumns(user);
    expect(pageText()).toContain("Line 4: more cells than most lines have. HERD leaves this device out.");
    expect(pageText()).toContain("Line 5: fewer cells than most lines have.");
  });

  it("none of these words is there when the service says nothing of the kind", async () => {
    fakeTables();
    const { user } = renderCreateWithAI();
    await toColumns(user);
    const { columns, header_line, rows, separator, ...warnings } = TABLE_SAYS;
    void [columns, header_line, rows, separator];
    for (const [, words] of Object.values(warnings)) expect(pageText()).not.toMatch(words);
  });

  it.each(Object.entries(HELD_BACK_LABELS))("a column held back (%s) says why, and no kind of text of it", async (why, label) => {
    const tables = fakeTables();
    tables.columns = () => HttpResponse.json(columnsAnswer({ columns: [column(1, "name"), column(2, "x", { held_back: why as never, shapes: {} })] }));
    const { user } = renderCreateWithAI();
    await toColumns(user);
    expect(within(screen.getByRole("table", { name: "Columns HERD read" })).getAllByRole("row")[2]).toHaveTextContent(`Nothing: ${label}.`);
  });

  it("a column the person holds back shows at once that nothing of it is sent", async () => {
    fakeTables();
    const { user } = renderCreateWithAI();
    await toColumns(user);
    const ofColumn2 = () => within(screen.getByRole("table", { name: "Columns HERD read" })).getAllByRole("row")[2];
    expect(ofColumn2()).toHaveTextContent("IPv4 address (2)");
    await user.click(screen.getByLabelText("Hold back column 2"));
    expect(ofColumn2()).toHaveTextContent("Nothing: you hold it back.");
    expect(ofColumn2()).not.toHaveTextContent("IPv4");
  });
});

describe("everything the service says of a plan from a table is on the page before its confirm", () => {
  const ofRow = (over: Partial<DevicePlanRow>): Partial<DevicePlan> => ({
    rows: [row(1, { source: rowSource(2) }), row(2, { source: rowSource(3), ...over })],
  });
  const SOURCE_SAYS: Said<Partial<DevicePlan>> = {
    line: [ofRow({ source: rowSource(77) }), /Line 77 of the table/],
    last_line: [ofRow({ source: rowSource(77, { last_line: 79 }) }), /Lines 77 to 79 of the table.*more than one line/],
    written: [ofRow({ source: rowSource(3, { written: { ip: "010.0.0.2" } }) }), /written in the table as value 010\.0\.0\.2/],
    looks_like_credential: [ofRow({ source: rowSource(3, { looks_like_credential: ["ip"] }) }), /looks like a password or a key; it is stored as plain text/],
    short_line: [ofRow({ source: rowSource(3, { short_line: true }) }), /fewer cells than the header or most lines: a value/],
    long_line: [
      ofRow({ name: "", values: {}, waits_for: [], refused: "Line 3 has 9 cells.", source: rowSource(3, { long_line: true }) }),
      /No name and no value was taken from this line\..*too many cells.*Line 3 has 9 cells\./,
    ],
    extra_cells: [ofRow({ source: rowSource(3, { extra_cells: true }) }), /more cells than the header or most lines, the last ones empty: a value/],
  };
  const source = (over: Parameters<typeof sourceTable>[0]): Partial<DevicePlan> => ({ source_table: sourceTable(over) });
  const TABLE_SAYS: Said<Partial<DevicePlan>> = {
    separator: [source({ separator: "tab" }), /Tab between the columns/],
    header_line: [source({ header_line: 6 }), /The headers are on line 6 of the table/],
    empty_lines: [source({ empty_lines: 5 }), /5 empty lines skipped/],
    lines_above: [source({ lines_above: 4 }), /4 rows above the headers not read/],
    mapped_by: [source({ mapped_by: "person" }), /matched to the fields by hand/],
    filled: [source({ filled: { login: "the same login" } }), /Typed once, for every device: Login value the same login/],
    columns: [source({ columns: [{ number: 1, use: "not_used", header: "serial no", is_name: false, fields: [], trimmed: 0 }] }), /serial no/],
  };
  const columnSaying = (over: object) => source({ columns: [{ number: 1, use: "used", header: "h", is_name: false, fields: [], trimmed: 0, ...over }] });
  const COLUMN_SAYS: Said<Partial<DevicePlan>> = {
    number: [columnSaying({ number: 58 }), /58/],
    use: [columnSaying({ use: "not_used" }), /Not used/],
    header: [columnSaying({ header: "odd header" }), /odd header/],
    is_name: [columnSaying({ is_name: true }), /Name of the device/],
    fields: [columnSaying({ fields: ["ip", "login"] }), /IP address, Login/],
    trimmed: [columnSaying({ trimmed: 21 }), /Spaces removed at the ends of 21 cells/],
  };

  it("no key of a row's source, of the table, or of its columns is without a place", () => {
    expect(Object.keys(SOURCE_SAYS).sort()).toEqual(keysOf("RowSource"));
    expect(Object.keys(TABLE_SAYS).sort()).toEqual(keysOf("SourceTable"));
    expect(Object.keys(COLUMN_SAYS).sort()).toEqual(keysOf("SourceColumn"));
  });

  it.each([...Object.entries(SOURCE_SAYS), ...Object.entries(TABLE_SAYS), ...Object.entries(COLUMN_SAYS)])(
    "%s, and without it the words are not there",
    async (key, [over, words]) => {
      fakeService(tablePlan(over));
      const { unmount } = renderCreateWithAI(PLAN_A);
      await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
      expect(pageText()).toMatch(words);
      unmount();
      // A used column and a not used one stand in every other plan too.
      if (["is_name", "use"].includes(key)) return;
      fakeService(tablePlan());
      renderCreateWithAI(PLAN_A);
      await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
      expect(pageText()).not.toMatch(words);
    },
  );

  it("a column held back is named by its number alone, and no password field is said to be filled from the table", async () => {
    fakeService(tablePlan());
    renderCreateWithAI(PLAN_A);
    const columns = await screen.findByRole("table", { name: "Columns of the table" });
    expect(within(columns).getAllByRole("row")[4]).toHaveTextContent("4not keptHeld back: used for nothing, and not in the question to the AI model.");
    expect(screen.getAllByText(/HERD fills no password field from a table\./)).toHaveLength(2);
  });

  it("what no column fills is said, with what the template gives", async () => {
    fakeService(tablePlan());
    renderCreateWithAI(PLAN_A);
    await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
    expect(pageText()).toContain("No column fills: Login (from the template).");
  });

  it("a typed value that was read differently says that it was typed, not that it stood in the table", async () => {
    const rows = [1, 2].map((n) => row(n, { values: { ip: `10.0.0.${n}`, login: "22" }, source: rowSource(n + 1, { written: { login: "0022" } }) }));
    fakeService(tablePlan({ rows, source_table: sourceTable({ filled: { login: "0022" } }) }));
    renderCreateWithAI(PLAN_A);
    await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
    expect(pageText()).toContain("typed for every device as value 0022");
    expect(pageText()).not.toContain("written in the table");
  });

  it("nothing of a table is said on a plan from a text, and Refine is there", async () => {
    fakeService(plan());
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("button", { name: "Refine plan" })).toBeInTheDocument();
    expect(pageText()).toContain("not found in the text");
    for (const words of [/Where the values come from/, /of the table/, /Every device \(/, /Change the columns/]) expect(pageText()).not.toMatch(words);
  });

  it("a plan whose rows do not say where they stood, or whose table cannot be read, is not shown", () => {
    expect(isDevicePlan(tablePlan())).toBe(true);
    expect(isDevicePlan(tablePlan({ rows: [row(1), row(2)] }))).toBe(false);
    expect(isDevicePlan(plan({ rows: [row(1, { source: rowSource(2) }), row(2)] }))).toBe(false);
    for (const schema of ["RowSource", "SourceTable", "SourceColumn"]) {
      for (const key of keysOf(schema)) {
        const broken = structuredClone(tablePlan()) as unknown as { rows: { source: object }[]; source_table: { columns: object[] } };
        const part = { RowSource: broken.rows[0].source, SourceTable: broken.source_table, SourceColumn: broken.source_table.columns[0] }[schema] as Record<string, unknown>;
        delete part[key];
        expect(isDevicePlan(broken), `${schema}.${key}`).toBe(false);
      }
    }
  });
});

describe("what asks for a look is counted and can be filtered (AI-TABLE-18)", () => {
  const HUGE = 2 ** 60;
  const rows: DevicePlanRow[] = [
    row(1, { source: rowSource(2) }),
    row(2, { refused: "The name is taken.", source: rowSource(3) }),
    row(3, { marks: { name: [], values: {}, from_template: [], missing: ["ip"] }, values: {}, source: rowSource(4) }),
    row(4, { source: rowSource(5, { written: { ip: "010.0.0.4" } }) }),
    row(5, { source: rowSource(6, { looks_like_credential: ["ip"] }) }),
    row(6, { name: "", values: {}, waits_for: [], refused: "Line 7.", source: rowSource(7, { long_line: true }) }),
    row(7, { source: rowSource(8, { short_line: true }) }),
    row(8, { source: rowSource(9, { extra_cells: true }) }),
    row(9, { source: rowSource(10, { last_line: 12 }) }),
    row(10, { values: { ip: HUGE }, source: rowSource(13) }),
    row(11, { marks: { name: ["outer_space"], values: { ip: ["hidden_characters"] }, from_template: [], missing: [] }, source: rowSource(14) }),
    row(12, { marks: { name: ["not_in_text"], values: {}, from_template: [], missing: [] }, source: rowSource(15) }),
    row(13, { name: "", source: rowSource(16) }),
  ];
  const big = tablePlan({ rows });
  const looksOf = (whole: DevicePlan) => {
    const { shared, own } = planColumns(whole);
    return Object.fromEntries([...rowLooks(whole, [...shared, ...own])].map(([look, numbers]) => [look, [...numbers]]));
  };

  it("finds the rows of each kind, and no other", () => {
    expect(looksOf(big)).toEqual({
      left_out: [2, 6],
      missing: [3, 13],
      written: [4],
      looks_like_credential: [5],
      long_line: [6],
      short_line: [7],
      extra_cells: [8],
      last_line: [9],
      inexact: [10],
      outer_space: [11],
      hidden_characters: [11],
      not_in_text: [12],
    });
    const ended = (["created", "refused", "not_known", "not_tried", "changed_existing"] as const).map((result, at) =>
      row(at + 1, { result, refused: result === "not_tried" ? "x" : null, source: rowSource(at + 2) }),
    );
    expect(looksOf(tablePlan({ rows: ended }))).toEqual({ created: [1], refused: [2], not_known: [3], not_tried: [4], changed_existing: [5] });
    // Together the two hold every kind there is.
    expect(Object.keys({ ...looksOf(big), ...looksOf(tablePlan({ rows: ended })) }).sort()).toEqual(Object.keys(rowLookLabels(1)).sort());
  });

  it("every row shows at first; a filter shows its rows, says how many it hides, and holds nothing back from the confirm", async () => {
    fakeService(tablePlan({ rows: rows.map((each) => ({ ...each, waits_for: [] })) }));
    const { user } = renderCreateWithAI(PLAN_A);
    const list = await screen.findByRole("table", { name: "Devices of this plan" });
    const shown = () => within(list).getAllByRole("row").slice(1).map((each) => each.children[0].textContent);
    expect(shown()).toHaveLength(13);
    expect(button("Every device (13)")).toHaveAttribute("aria-pressed", "true");
    for (const [name, numbers] of [["Left out (2)", ["2", "6"]], ["Too many cells (1)", ["6"]], ["Read differently than written (1)", ["4"]]] as const) {
      await user.click(button(name));
      expect(shown()).toEqual(numbers);
      expect(screen.getByText(`The list shows ${numbers.length} of 13 devices; ${13 - numbers.length} not shown. The button below creates devices whether the list shows them or not.`)).toBeVisible();
      expect(button(name)).toHaveAttribute("aria-pressed", "true");
    }
    expect(button("Create 11 devices")).toBeEnabled();
    expect(screen.getByText("2 devices left out. The list says why.")).toBeVisible();
    await user.click(button("Show every device"));
    expect(shown()).toHaveLength(13);
    expect(screen.getByText("The list shows every device of the plan: 13.")).toBeVisible();
  });

  it.each([
    [1, "the header or most lines"],
    [0, "most lines"],
  ])("with the headers on line %i, a row with fewer or more cells is held against %s", async (header_line, others) => {
    const odd = [row(1, { source: rowSource(2, { short_line: true }) }), row(2, { source: rowSource(3, { extra_cells: true }) })];
    fakeService(tablePlan({ rows: odd, source_table: sourceTable({ header_line }) }));
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("button", { name: `Fewer cells than ${others} (1)` })).toBeVisible();
    expect(button(`More cells than ${others}, the last ones empty (1)`)).toBeVisible();
    expect(screen.getByText(`fewer cells than ${others}: a value may be missing or in the wrong column`)).toBeVisible();
    expect(screen.getByText(`more cells than ${others}, the last ones empty: a value may be in the wrong column`)).toBeVisible();
  });

  it("speaks of no button, and of no value that all came from the table, where there is none", async () => {
    const refused = (n: number, over = {}) => row(n, { refused: "taken", source: rowSource(n + 1, over) });
    fakeService(tablePlan({ rows: [refused(1), refused(2, { last_line: 4 })], source_table: sourceTable({ filled: { login: "admin" } }) }));
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Runs over several lines (1)" }));
    expect(screen.getByText("The list shows 1 of 2 devices; 1 not shown.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Create/ })).toBeNull();
    expect(pageText()).not.toMatch(/copied every value/);
  });

  it("says beside the button how many are left out while a password is still missing", async () => {
    fakeService(tablePlan({ rows: [row(1, { source: rowSource(2) }), row(2, { refused: "taken", source: rowSource(3) })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByText("1 device left out. The list says why. Type the missing password first.")).toBeVisible();
    await user.type(screen.getByLabelText("Password for every device"), "x");
    expect(screen.getByText("1 device left out. The list says why.")).toBeVisible();
  });

  it("leaves the line beside the button of a plan from a text as it was", async () => {
    fakeService(plan({ rows: [row(1), row(2, { refused: "taken" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByText("Type the missing password first.")).toBeVisible();
    await user.type(screen.getByLabelText("Password for every device"), "x");
    expect(screen.getByText("1 device left out. The list says why.")).toBeVisible();
  });

  it("shows what all others share also when the first line has too many cells", async () => {
    const same = (n: number) => row(n, { values: { ip: `10.0.0.${n}`, login: "admin" }, source: rowSource(n + 1) });
    const long = row(1, { name: "", values: {}, waits_for: [], refused: "Line 2.", source: rowSource(2, { long_line: true }) });
    fakeService(tablePlan({ rows: [long, same(2), same(3)] }));
    renderCreateWithAI(PLAN_A);
    const shared = (await screen.findByText(/^The same for every device, but/)).parentElement as HTMLElement;
    expect(within(shared).getByText("Login").closest("div")).toHaveTextContent("Loginvalue admin");
  });

  it("finds a default of the template that the browser rounds", () => {
    const fields = FIELDS.map((field) => (field.key === "login" ? { ...field, default: HUGE, has_default: true } : field));
    const filled = row(1, { values: { ip: "10.0.0.1" }, marks: { name: [], values: {}, from_template: ["login"], missing: [] }, source: rowSource(2) });
    expect(looksOf(tablePlan({ fields, rows: [filled] }))).toEqual({ inexact: [1] });
  });

  it("after the confirm the filter is of the results, and one that is gone shows every row", async () => {
    fakeService(tablePlan({ rows: [row(1, { waits_for: [], source: rowSource(2) }), row(2, { refused: "taken", waits_for: [], source: rowSource(3) })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Left out (1)" }));
    await user.click(button("Create 1 device"));
    expect(await screen.findByRole("button", { name: "Created (1)" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Left out/ })).toBeNull();
    expect(screen.getByText("The list shows every device of the plan: 2.")).toBeVisible();
    await user.click(button("Not tried (1)"));
    expect(screen.getByText("The list shows 1 of 2 devices; 1 not shown.")).toBeVisible();
  });

  it("a line with too many cells takes nothing from what all others share, and is asked for no password", async () => {
    const same = (n: number) => row(n, { values: { ip: `10.0.0.${n}`, login: "admin" }, source: rowSource(n + 1) });
    const long = row(3, { name: "", values: {}, waits_for: [], refused: "Line 4.", source: rowSource(4, { long_line: true }) });
    const whole = tablePlan({ rows: [same(1), same(2), long] });
    expect(planColumns(whole).shared.map((each) => each.key)).toEqual(["login"]);
    fakeService(whole);
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByText("The same for every device, but for those with too many cells")).toBeVisible();
    expect(FIELDS.length).toBe(3);
  });
});

/** Several times what it takes on one core (1.3 s on the project's own host). */
const DRAWN_WITHIN_MS = 10_000;

it("a plan of 500 rows with ten fields that differ is drawn whole within its limit (AI-TABLE-18)", { timeout: 60_000 }, () => {
  const fields = Array.from({ length: 10 }, (_, at) => ({ ...FIELDS[0], key: `f${at}`, label: `Field ${at}` }));
  const rows = Array.from({ length: 500 }, (_, at) =>
    row(at + 1, { name: `leaf-${at}`, values: Object.fromEntries(fields.map(({ key }) => [key, `${key}-${at}`])), source: rowSource(at + 2) }),
  );
  const start = performance.now();
  render(<PlanRows plan={tablePlan({ fields, rows })} changes={null} />);
  const took = performance.now() - start;
  expect(document.querySelectorAll("tbody tr")).toHaveLength(500);
  expect(document.querySelectorAll("tbody dd")).toHaveLength(5000);
  expect(took).toBeLessThan(DRAWN_WITHIN_MS);
  // The time grows with these, and they are counted without a clock: 48,000 when this was written.
  expect(document.querySelectorAll("tbody *").length).toBeLessThan(60_000);
});

describe("the rest of a plan from a table (AI-TABLE-12)", () => {
  const taken = row(2, { result: "refused", reason: "taken", source: rowSource(3) });
  const long = row(3, { name: "", values: {}, waits_for: [], refused: "Line 4.", result: "not_tried", reason: "Line 4.", source: rowSource(4, { long_line: true }) });
  const ended = (...others: DevicePlanRow[]) => tablePlan({ rows: [row(1, { result: "created", source: rowSource(2) }), ...others] });

  it("is not offered when only lines with too many cells are left, which the service plans never again", async () => {
    fakeService(ended(long));
    renderCreateWithAI(PLAN_A);
    await screen.findByText("1 created, 1 not tried.");
    expect(screen.queryByRole("button", { name: "Plan the rest again" })).toBeNull();
  });

  it("names the lines it leaves out, and no row without a name as gone", async () => {
    const service = fakeService(ended(taken, long));
    const rest = tablePlan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1, { name: "leaf-02", source: rowSource(3) })] });
    service.answers.again = () => {
      service.stored.set(PLAN_B, rest);
      return HttpResponse.json(rest, { status: 201 });
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
    await waitFor(() => expect(pageText()).toContain("Not in this plan: line 4 of the table, which has too many cells."));
    expect(pageText()).not.toContain("a row with no name");
    expect(screen.queryByRole("button", { name: "Refine plan" })).toBeNull();
  });
});
