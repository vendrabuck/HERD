import { http, HttpResponse } from "msw";
import { screen } from "@testing-library/react";
import type { DevicePlan, DevicePlanRowSource, DevicePlanSourceTable, DevicePlanTableColumn, DevicePlanTableColumns } from "@/types/devicePlan.types";
import { server } from "../mocks/server";
import { button, fakeService, FIELDS, plan, row, template, type Answer, type User } from "./devicePlans";

/** The Create with AI page on a stand-in for the two routes of a table (AI-TABLE-14 to -20). */

export const TABLE = "name,ip,rack,pw\nleaf-01,10.0.0.1,r1,hush-1\nleaf-02,10.0.0.2,r2,hush-2\n";

export const column = (number: number, header: string, over: Partial<DevicePlanTableColumn> = {}): DevicePlanTableColumn => ({
  number,
  header,
  held_back: null,
  shapes: { "one word": 2 },
  trimmed: 0,
  ...over,
});

export const columnsAnswer = (over: Partial<DevicePlanTableColumns> = {}): DevicePlanTableColumns => ({
  separator: "comma",
  header_line: 1,
  header_looks_like_device: false,
  lines_like_headers: [],
  rows: 2,
  empty_lines: 0,
  lines_above: 0,
  short_lines: [],
  long_lines: [],
  extra_lines: [],
  rows_over_lines: [],
  columns: [
    column(1, "name"),
    column(2, "ip", { shapes: { "IPv4 address": 2 } }),
    column(3, "rack"),
    column(4, "pw", { held_back: "credential_name", shapes: {} }),
  ],
  ...over,
});

export const rowSource = (line: number, over: Partial<DevicePlanRowSource> = {}): DevicePlanRowSource => ({
  line,
  last_line: line,
  written: {},
  looks_like_credential: [],
  short_line: false,
  long_line: false,
  extra_cells: false,
  ...over,
});

export const sourceTable = (over: Partial<DevicePlanSourceTable> = {}): DevicePlanSourceTable => ({
  separator: "comma",
  header_line: 1,
  empty_lines: 0,
  lines_above: 0,
  mapped_by: "assistant",
  filled: {},
  columns: [
    { number: 1, use: "used", header: "name", is_name: true, fields: [], trimmed: 0 },
    { number: 2, use: "used", header: "ip", is_name: false, fields: ["ip"], trimmed: 0 },
    { number: 3, use: "not_used", header: "rack", is_name: false, fields: [], trimmed: 0 },
    { number: 4, use: "held_back", header: null, is_name: false, fields: [], trimmed: 0 },
  ],
  ...over,
});

export const tablePlan = (over: Partial<DevicePlan> = {}): DevicePlan =>
  plan({
    source_table: sourceTable(),
    rows: [row(1, { source: rowSource(2) }), row(2, { source: rowSource(3) })],
    ...over,
  });

const PLAIN = { required: false, options: null, default: null };
/** The template of the fixtures with the fields its plans show. */
export const withFields = (over: object = {}) =>
  template("cccccccc-3333-4333-8333-333333333333", "Leaf switch", {
    sections: [{ name: "Access", fields: FIELDS.map(({ key, label, type }) => ({ ...PLAIN, key, label, type })) }],
    ...over,
  });

/** One request of a table: every part as it was sent, the file as its text. Its name is lost on the way through msw. */
export type SentForm = Record<string, string[]>;

export function fakeTables(...plans: DevicePlan[]) {
  const service = fakeService(...plans);
  service.templates = [withFields()];
  const tables = {
    service,
    columns: (() => HttpResponse.json(columnsAnswer())) as Answer,
    table: null as Answer | null,
    sentColumns: [] as SentForm[],
    sentTables: [] as SentForm[],
  };
  const partsOf = async (request: Request): Promise<SentForm> => {
    const parts: SentForm = {};
    for (const [name, value] of (await request.formData()).entries()) {
      (parts[name] ??= []).push(typeof value === "string" ? value : await value.text());
    }
    return parts;
  };
  server.use(
    http.post("/api/ai/admin/plans/table/columns", async ({ request }) => {
      tables.sentColumns.push(await partsOf(request));
      return tables.columns();
    }),
    http.post("/api/ai/admin/plans/table", async ({ request }) => {
      tables.sentTables.push(await partsOf(request));
      if (tables.table !== null) return tables.table();
      const made = tablePlan();
      service.stored.set(made.id, made);
      return HttpResponse.json(made, { status: 201 });
    }),
  );
  return tables;
}

export async function giveTable(user: User, text = TABLE) {
  await user.click(await screen.findByLabelText("As a table or a CSV file"));
  await user.selectOptions(screen.getByLabelText("Template"), await screen.findByRole("option", { name: /Leaf switch/ }));
  await user.click(screen.getByLabelText("Table"));
  await user.paste(text);
}

/** To the columns HERD read, before the person said anything of them. */
export async function toColumns(user: User, text = TABLE) {
  await giveTable(user, text);
  await user.click(button("Read the columns"));
  await screen.findByRole("heading", { name: "Columns HERD read" });
}

/** To the point where a draft can be sent: the line HERD showed is the one of the headers. */
export async function toDraft(user: User) {
  await toColumns(user);
  await user.click(screen.getByLabelText(/^Line 1, as shown/));
}
