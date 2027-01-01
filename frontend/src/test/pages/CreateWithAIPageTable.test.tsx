import { HttpResponse } from "msw";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastCalls = vi.hoisted(() => [] as unknown[][]);
vi.mock("react-hot-toast", () => {
  const told = (...args: unknown[]) => void toastCalls.push(args);
  return { default: Object.assign(told, { success: told, error: told, dismiss: vi.fn(), remove: vi.fn() }) };
});

import { COLUMNS_LOST_TEXT, NOT_CHECKED_ADVICE, TABLE_BYTES_MAX, TABLE_TOO_LARGE_TEXT, FILE_NOT_READ_TEXT } from "@/lib/devicePlanTables";
import { NEW_PLAN_LOST_TEXT } from "@/lib/devicePlans";
import { flushPending } from "../flushPending";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { toastText } from "../toastText";
import { button, coded, draftWith, passwordBox, PLAN_A, PLAN_B, refusedWith, renderCreateWithAI, template, type Answer } from "../fixtures/devicePlans";
import { column, columnsAnswer, fakeTables, giveTable, sourceTable, TABLE, tablePlan, toColumns, toDraft, withFields } from "../fixtures/planTables";

/** An answer the test lets go when it wants. */
function held(answer: Answer): { answer: Answer; release: () => void } {
  let release = () => {};
  const gate = new Promise<void>((resolve) => (release = resolve));
  return { answer: async () => (await gate, answer()), release: () => act(release) as unknown as void };
}
const columns = (over = {}): Answer => () => HttpResponse.json(columnsAnswer(over));
const FILE_INPUT = "CSV file";
const choose = (content: string, name = "devices.csv") =>
  fireEvent.change(screen.getByLabelText(FILE_INPUT), { target: { files: [new File([content], name)] } });
const draftButton = () => screen.queryByRole("button", { name: "Draft plan" });

let watch: LeakWatch;
beforeEach(() => {
  toastCalls.length = 0;
  localStorage.clear();
  sessionStorage.clear();
  watch = startLeakWatch();
});
afterEach(() => stopLeakWatch(watch));

describe("a table is given and its columns are read (AI-TABLE-14, AI-TABLE-15)", () => {
  it("sends what was pasted as a file part with the template alone, and asks nothing of the model", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toColumns(user);
    expect(tables.sentColumns).toEqual([{ file: [TABLE], template_id: [withFields().id] }]);
    expect(tables.sentTables).toEqual([]);
    await waitFor(() => expect(screen.getByRole("heading", { name: "Columns HERD read" })).toHaveFocus());
  });

  it("sends a chosen file in place of the text, without its name, and the text again once it is removed", async () => {
    const append = vi.spyOn(FormData.prototype, "append");
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user, "typed,before");
    choose("name;ip\r\nleaf-01;10.0.0.1\r\n", "secret customer.csv");
    expect(await screen.findByText(/secret customer\.csv/)).toBeVisible();
    expect(screen.queryByLabelText("Table")).toBeNull();
    await user.selectOptions(screen.getByLabelText("Separator"), "semicolon");
    tables.columns = columns({ separator: "semicolon" });
    await user.click(button("Read the columns"));
    await screen.findByRole("heading", { name: "Columns HERD read" });
    expect(tables.sentColumns).toEqual([
      { file: ["name;ip\r\nleaf-01;10.0.0.1\r\n"], template_id: [withFields().id], separator: ["semicolon"] },
    ]);
    expect(append.mock.calls.filter(([part]) => part === "file").map((call) => call[2])).toEqual(["table.csv"]);
    append.mockRestore();
    await user.click(button("Remove the file"));
    expect(screen.getByLabelText("Table")).toHaveValue("typed,before");
    expect(screen.getByLabelText("Table")).toHaveFocus();
    expect(screen.queryByRole("heading", { name: "Columns HERD read" })).toBeNull();
  });

  it("stops only a file over the service's limit, in words, and sends one of exactly the limit", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user, "");
    choose("x".repeat(TABLE_BYTES_MAX + 1));
    expect(await screen.findByRole("alert")).toHaveTextContent(TABLE_TOO_LARGE_TEXT);
    expect(button("Read the columns")).toBeDisabled();
    choose("x".repeat(TABLE_BYTES_MAX));
    await screen.findByText(/1048576 bytes/);
    expect(screen.queryByRole("alert")).toBeNull();
    await user.click(button("Read the columns"));
    await waitFor(() => expect(tables.sentColumns).toHaveLength(1));
  });

  it("says that a file could not be read, and of two files chosen in a row takes the second", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    // A text is there too, and is not sent in place of a file that is still being opened.
    await giveTable(user, "typed,before");
    const broken = new File(["a"], "broken.csv");
    broken.arrayBuffer = () => Promise.reject(new DOMException("gone", "NotReadableError"));
    fireEvent.change(screen.getByLabelText(FILE_INPUT), { target: { files: [broken] } });
    expect(await screen.findByRole("alert")).toHaveTextContent(FILE_NOT_READ_TEXT);
    const slow = new File(["slow"], "slow.csv");
    const gate = held(() => HttpResponse.json(null));
    slow.arrayBuffer = async () => (await gate.answer(), new TextEncoder().encode("slow").buffer as ArrayBuffer);
    fireEvent.change(screen.getByLabelText(FILE_INPUT), { target: { files: [slow] } });
    expect(await screen.findByText("Opening the file...")).toBeVisible();
    expect(button("Read the columns")).toBeDisabled();
    choose("fast", "fast.csv");
    await screen.findByText(/fast\.csv/);
    gate.release();
    await flushPending();
    expect(screen.queryByText(/slow\.csv/)).toBeNull();
    await user.click(button("Read the columns"));
    await waitFor(() => expect(tables.sentColumns[0].file).toEqual(["fast"]));
  });
});

describe("the line of the headers is the person's answer (AI-TABLE-13, AI-TABLE-16)", () => {
  it("no draft can be sent on HERD's guess; named, its number is sent", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toColumns(user);
    expect(screen.getByText(/HERD took line 1, the first that is not empty/)).toBeVisible();
    expect(screen.getByText("Say first which line holds the headers.")).toBeVisible();
    expect(draftButton()).toBeDisabled();
    await user.click(screen.getByLabelText(/^Line 1, as shown/));
    await user.click(button("Draft plan"));
    await waitFor(() => expect(screen.getByRole("heading", { name: "Plan of 2 devices from the template Leaf switch" })).toHaveFocus());
    expect(tables.sentTables).toEqual([
      { file: [TABLE], template_id: [withFields().id], separator: ["comma"], header_line: ["1"], topology_type: ["PHYSICAL"] },
    ]);
    expect(tables.sentColumns).toHaveLength(1);
  });

  it.each([
    ["Another line", "Read the columns with this line", "3", 3],
    ["None: every line is a device", "Read the table without headers", null, 0],
  ])("%s is read before it counts, and the draft sends it", async (choice, press, typed, line) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    expect(draftButton()).toBeEnabled();
    await user.click(screen.getByLabelText(choice));
    // The line shown is no longer the person's answer.
    expect(draftButton()).toBeDisabled();
    if (typed !== null) {
      expect(button(press)).toBeDisabled();
      await user.type(screen.getByLabelText("Number of the line that holds the headers"), typed);
    }
    tables.columns = columns({ header_line: line, columns: [column(1, "Column 1"), column(2, "Column 2")] });
    await user.click(button(press));
    await screen.findByText(line === 0 ? "You said that the table has no headers." : `You said that line ${line} holds them.`);
    expect(tables.sentColumns[1].header_line).toEqual([String(line)]);
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables[0]?.header_line).toEqual([String(line)]));
  });

  it("a line the person named is never called a guess of HERD's", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(screen.getByLabelText("Another line"));
    expect(screen.getByText(/HERD took line 1, the first that is not empty/)).toBeVisible();
    await user.type(screen.getByLabelText("Number of the line that holds the headers"), "3");
    tables.columns = columns({ header_line: 3 });
    await user.click(button("Read the columns with this line"));
    await screen.findByText("You said that line 3 holds them.");
    await user.click(screen.getByLabelText("Another line"));
    expect(screen.queryByText(/HERD took line/)).toBeNull();
    expect(screen.getByText("The headers below are the cells of line 3, which you named before.")).toBeVisible();
  });

  it("a line that is refused leaves the columns as they were and the question open", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toColumns(user);
    await user.click(screen.getByLabelText("Another line"));
    await user.type(screen.getByLabelText("Number of the line that holds the headers"), "9");
    tables.columns = coded(422, "no_header_line", "No row of the table begins on line 9.");
    await user.click(button("Read the columns with this line"));
    expect(await screen.findByRole("alert")).toHaveTextContent("No row of the table begins on line 9.");
    expect(draftButton()).toBeDisabled();
    await user.click(screen.getByLabelText(/^Line 1, as shown/));
    expect(draftButton()).toBeEnabled();
  });

  it("no answer about another line than the one asked for is taken", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toColumns(user);
    await user.click(screen.getByLabelText("None: every line is a device"));
    tables.columns = columns({ header_line: 1 });
    await user.click(button("Read the table without headers"));
    expect(await screen.findByRole("alert")).toHaveTextContent(COLUMNS_LOST_TEXT);
    expect(draftButton()).toBeDisabled();
  });
});

describe("the columns and the mapping (AI-TABLE-16, AI-TABLE-17)", () => {
  it("a column held back is named in the draft, and is nothing the person can map", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(screen.getByLabelText("Hold back column 3"));
    await user.click(screen.getByLabelText(/^I do/));
    const name = screen.getByLabelText("Name of the device, from column");
    expect(within(name).getAllByRole("option").map((each) => each.textContent)).toEqual(["Select a column...", "1: \u2068name\u2069", "2: \u2068ip\u2069", "4: \u2068pw\u2069 (HERD holds it back)"]);
    await user.selectOptions(name, "1");
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables[0]?.held_back).toEqual(["3"]));
  });

  it("a mapping by hand sends the columns and the typed values, and needs no provider", async () => {
    const tables = fakeTables();
    tables.service.status = { enabled: false, admin_assistant: true };
    const { user } = renderCreateWithAI();
    await toDraft(user);
    expect(screen.getByLabelText(/^The AI model\./)).toBeDisabled();
    expect(screen.getByLabelText(/^I do/)).toBeChecked();
    expect(screen.getByText("Choose the column that holds the name of each device first.")).toBeVisible();
    expect(draftButton()).toBeDisabled();
    await user.selectOptions(screen.getByLabelText("Name of the device, from column"), "1");
    await user.selectOptions(screen.getByLabelText("IP address, from column"), "2");
    await user.type(screen.getByLabelText("Login, the same for every device"), "root");
    expect(screen.queryByLabelText("IP address, the same for every device")).toBeNull();
    expect(screen.queryByLabelText(/^Password/)).toBeNull();
    await user.click(button("Draft plan"));
    await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
    expect(tables.sentTables[0].mapping.map((part) => JSON.parse(part))).toEqual([{ name_column: 1, fields: [{ column: 2, field: "ip" }] }]);
    expect(tables.sentTables[0].fill.map((part) => JSON.parse(part))).toEqual([{ login: "root" }]);
  });

  it("with a provider the assistant is asked until the person says otherwise, and a typed value goes along", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.type(screen.getByLabelText("Login, the same for every device"), "root");
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    expect(tables.sentTables[0].mapping).toBeUndefined();
    expect(tables.sentTables[0].fill).toEqual(['{"login":"root"}']);
  });
});

/** Everything that changes what the columns are columns of, each from the columns step on. */
const CHANGES: [string, (user: ReturnType<typeof renderCreateWithAI>["user"]) => Promise<void> | void][] = [
  ["the text", (user) => user.type(screen.getByLabelText("Table"), "x")],
  ["the file", () => void choose("other")],
  ["the separator", (user) => user.selectOptions(screen.getByLabelText("Separator"), "tab")],
  ["the template", (user) => user.selectOptions(screen.getByLabelText("Template"), "")],
  ["everything", async (user) => user.click(button("Start over"))],
];

const CHANGES_OF_THE_TABLE = CHANGES.filter(([what]) => what !== "the template");

describe("an answer belongs to the table it was asked for (AI-TABLE-16)", () => {
  it.each(CHANGES)("one on its way is dropped when %s changes, and nothing of it shows", async (_what, change) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user);
    const late = held(columns());
    tables.columns = late.answer;
    await user.click(button("Read the columns"));
    await waitFor(() => expect(tables.sentColumns).toHaveLength(1));
    await change(user);
    late.release();
    await flushPending();
    expect(screen.queryByRole("heading", { name: "Columns HERD read" })).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(draftButton()).toBeNull();
  });

  it.each(CHANGES)("the columns on screen go when %s changes, with the answer about the header line", async (_what, change) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await change(user);
    await flushPending();
    expect(screen.queryByRole("heading", { name: "Columns HERD read" })).toBeNull();
    expect(draftButton()).toBeNull();
    expect(tables.sentTables).toEqual([]);
  });

  it.each(CHANGES_OF_THE_TABLE)("the refusal of a draft is gone when %s changes, also once the columns are read again", async (_what, change) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    tables.table = coded(422, "no_row_to_check", "Every row has more cells than the header.");
    await user.click(button("Draft plan"));
    await screen.findByText("Every row has more cells than the header.");
    await change(user);
    if (screen.queryByLabelText("Table") !== null) await user.type(screen.getByLabelText("Table"), "a,b");
    await waitFor(() => expect(button("Read the columns")).toBeEnabled());
    tables.columns = columns({ separator: (screen.getByLabelText<HTMLSelectElement>("Separator").value || "comma") as never });
    await user.click(button("Read the columns"));
    await screen.findByRole("heading", { name: "Columns HERD read" });
    expect(screen.queryByText("Every row has more cells than the header.")).toBeNull();
  });

  it("the refusal of a draft is gone with the mapping it was of, and does not come back with a start over", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(button("Draft plan"));
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    tables.table = coded(422, "no_name_column", "No column was recognized.");
    await user.click(button("Draft plan"));
    await screen.findByText("No column was recognized.");
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    await user.click(await screen.findByRole("button", { name: "Change the columns" }));
    expect(screen.getByLabelText("Name of the device, from column")).toHaveValue("1");
    expect(screen.queryByText("No column was recognized.")).toBeNull();
    await user.click(button("Start over"));
    expect(screen.queryByText("No column was recognized.")).toBeNull();
  });

  it("a draft refused since its template is gone says so, although the columns are gone with it", async () => {
    const tables = fakeTables();
    const { user, client } = renderCreateWithAI();
    await toDraft(user);
    const late = held(coded(404, "template_not_found", "This template is gone."));
    tables.table = late.answer;
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    tables.service.templates = [];
    await act(() => client.invalidateQueries());
    await waitFor(() => expect(screen.queryByRole("heading", { name: "Columns HERD read" })).toBeNull());
    late.release();
    expect(await screen.findByText("This template is gone.")).toBeVisible();
  });

  it("a second press while one is out sends one request, of the columns and of the draft", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user);
    const first = held(columns());
    tables.columns = first.answer;
    const press = button("Read the columns");
    act(() => {
      press.click();
      press.click();
    });
    await waitFor(() => expect(tables.sentColumns).toHaveLength(1));
    first.release();
    await user.click(await screen.findByLabelText(/^Line 1, as shown/));
    const draft = held(() => HttpResponse.json(tablePlan(), { status: 201 }));
    tables.table = draft.answer;
    const send = button("Draft plan");
    act(() => {
      send.click();
      send.click();
    });
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    draft.release();
    await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
    expect([tables.sentColumns.length, tables.sentTables.length]).toEqual([1, 1]);
  });

  it("while a draft is out nothing it was made from can change, and the other kind of draft cannot be sent", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    const draft = held(() => HttpResponse.json(tablePlan(), { status: 201 }));
    tables.table = draft.answer;
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    const controls = screen.getByText("Give a table of devices").closest("div.border")?.querySelectorAll("button, input, select, textarea") ?? [];
    expect(controls.length).toBeGreaterThan(15);
    expect([...controls].filter((each) => !(each as HTMLInputElement).disabled)).toEqual([]);
    draft.release();
  });

  it("columns that come leave the focus in the box the person types in", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    const late = held(columns({ rows: 7 }));
    tables.columns = late.answer;
    await user.click(button("Read the columns again"));
    await user.type(screen.getByLabelText("Login, the same for every device"), "ro");
    late.release();
    await screen.findByText(/7 rows of devices\./);
    await flushPending();
    expect(screen.getByLabelText("Login, the same for every device")).toHaveFocus();
  });

  it("no draft can be sent while the columns are read again", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    const late = held(columns());
    tables.columns = late.answer;
    await user.click(button("Read the columns again"));
    await waitFor(() => expect(tables.sentColumns).toHaveLength(2));
    expect(draftButton()).toBeDisabled();
    late.release();
  });

  it("the tab hidden and shown again sends nothing and keeps what is there", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    for (const state of ["hidden", "visible"]) {
      vi.spyOn(document, "visibilityState", "get").mockReturnValue(state as DocumentVisibilityState);
      act(() => void document.dispatchEvent(new Event("visibilitychange")));
    }
    await flushPending();
    vi.restoreAllMocks();
    expect([tables.sentColumns.length, tables.sentTables.length]).toEqual([1, 0]);
    expect(draftButton()).toBeEnabled();
  });
});

/** The codes the two routes can answer, as the service writes them, read from its own source. */
const SOURCES = import.meta.glob<string>("../../../../services/ai-orchestrator/app/{services,routes}/device_plan*.py", {
  query: "?raw",
  import: "default",
  eager: true,
});
const REFUSALS = [
  ...new Map(
    Object.values(SOURCES)
      .flatMap((text) => [...text.matchAll(/PlanRefused\(\s*(\d{3}),\s*"([a-z_]+)"/g)])
      .map(([, status, code]) => [code, [code, Number(status)] as const]),
  ).values(),
];

describe("how each request of a table ends (AI-TABLE-18)", () => {
  it("the service's source was read", () => {
    expect(REFUSALS.length).toBeGreaterThan(30);
    expect(REFUSALS.map(([code]) => code)).toEqual(expect.arrayContaining(["header_over_lines", "header_line_needed", "separator_unclear", "mapping_not_usable"]));
  });

  it.each(REFUSALS)("%s is told in the service's words on both, and the table stays", async (code, status) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user);
    tables.columns = coded(status, code, `The service says ${code}.`);
    await user.click(button("Read the columns"));
    expect(await screen.findByRole("alert")).toHaveTextContent(new RegExp(`^The service says ${code}\\.$`));
    tables.columns = columns();
    await user.click(button("Read the columns"));
    await user.click(await screen.findByLabelText(/^Line 1, as shown/));
    expect(screen.queryByRole("alert")).toBeNull();
    tables.table = coded(status, code, `The service says ${code}.`);
    await user.click(button("Draft plan"));
    const told = await screen.findByRole("alert");
    expect(told).toHaveTextContent(`The service says ${code}.${code === "list_not_checked" ? ` ${NOT_CHECKED_ADVICE}` : ""}`);
    expect(told.textContent?.includes(NOT_CHECKED_ADVICE)).toBe(code === "list_not_checked");
    expect(screen.getByLabelText("Table")).toHaveValue(TABLE);
    expect(draftButton()).toBeEnabled();
  });

  const LOST: [string, Answer][] = [
    ["no answer", () => HttpResponse.error()],
    ["a 500", refusedWith(500, undefined)],
    ["a 502 of the gateway", refusedWith(502, undefined)],
    ["a 2xx with no body", () => new HttpResponse(null, { status: 201 })],
    ["a 2xx with a foreign body", () => HttpResponse.json({ items: [] }, { status: 201 })],
  ];
  it.each(LOST)("%s to the columns is said to be not known, and they are read again", async (_what, answer) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user);
    const late = held(answer);
    tables.columns = late.answer;
    await user.click(button("Read the columns"));
    await waitFor(() => expect(tables.sentColumns).toHaveLength(1));
    // Chromium takes the focus from a button that goes off; jsdom leaves it there.
    act(() => (document.activeElement as HTMLElement).blur());
    late.release();
    const told = await screen.findByRole("alert");
    expect(told).toHaveTextContent(COLUMNS_LOST_TEXT);
    await waitFor(() => expect(told.parentElement).toHaveFocus());
    await flushPending();
    expect(tables.sentColumns).toHaveLength(1);
    tables.columns = columns();
    await user.click(button("Read the columns"));
    expect(await screen.findByRole("heading", { name: "Columns HERD read" })).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  const LOST_DRAFTS: [string, Answer][] = [
    ...LOST,
    ["a plan from a text", () => HttpResponse.json({ ...tablePlan(), source_table: undefined, rows: [], devices: 0 }, { status: 201 })],
  ];
  it.each(LOST_DRAFTS)("%s to the draft is never called failed, is not sent again, and the table stays", async (_what, answer) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    tables.table = answer;
    await user.click(button("Draft plan"));
    expect(await screen.findByText(new RegExp(NEW_PLAN_LOST_TEXT.slice(0, 50)))).toBeVisible();
    await flushPending();
    expect(tables.sentTables).toHaveLength(1);
    expect(screen.getByLabelText("Table")).toHaveValue(TABLE);
  });

  it("a plan made behind a lost answer is found in the list", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    tables.table = () => {
      tables.service.stored.set(PLAN_A, tablePlan());
      return HttpResponse.error();
    };
    await user.click(button("Draft plan"));
    expect(await screen.findByText(/No usable answer came back, but a plan was made meanwhile\./)).toBeVisible();
    await user.click(screen.getByRole("link", { name: /^Open the plan of 2 devices/ }));
    expect(await screen.findByRole("heading", { name: /^Plan of 2 devices/ })).toBeVisible();
  });

  it.each([
    [413, [{ type: "body_too_large", loc: ["body"], msg: "Request body is larger than 1048576 bytes" }], /larger than 1048576 bytes/],
    [429, { limit: 10, used: 10, resets_at: "2030-01-02T00:00:00Z" }, /./],
    [422, [{ type: "uuid_parsing", loc: ["body", "template_id"], msg: "Input should be a valid UUID" }], /valid UUID/],
  ])("a %i is a refusal on both", async (status, detail, words) => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await giveTable(user);
    tables.columns = refusedWith(status, detail);
    await user.click(button("Read the columns"));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.queryByText(COLUMNS_LOST_TEXT)).toBeNull();
    tables.columns = columns();
    await user.click(button("Read the columns"));
    await user.click(await screen.findByLabelText(/^Line 1, as shown/));
    tables.table = refusedWith(status, detail);
    await user.click(button("Draft plan"));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.queryByText(new RegExp(NEW_PLAN_LOST_TEXT.slice(0, 50)))).toBeNull();
  });

  it("a list that was not checked names another check only for an inventory that did not answer, and no table a person may have left", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    const late = held(coded(502, "list_not_checked", "Your sign-in ended before the check. The list could not be checked, so no plan was made. Try again."));
    tables.table = late.answer;
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    await user.click(button("go elsewhere"));
    await screen.findByText("elsewhere page");
    late.release();
    await waitFor(() => expect(toastCalls).toHaveLength(1));
    const told = toastText(toastCalls[0][0]);
    expect(told).toContain("Your sign-in ended before the check.");
    expect(told).toContain("If the inventory did not answer, another check of the same new names");
    expect(told).not.toMatch(/table is still/);
  });

  it("the refusal of one kind of draft is not told on the other", async () => {
    const tables = fakeTables();
    tables.service.answers.draft = coded(422, "no_devices", "No device in the text.");
    const { user } = renderCreateWithAI();
    await draftWith(user, "nothing");
    expect(await screen.findByText("No device in the text.")).toBeVisible();
    await toColumns(user);
    expect(screen.queryByText("No device in the text.")).toBeNull();
  });
});

describe("the page keeps neither the table nor a password (AI-TABLE-20)", () => {
  const MARKERS = ["leaf-01", "10.0.0.1", "hush-1", "the customer"];
  const where = (client: Parameters<typeof placesHoldingSecret>[1]["client"]) =>
    MARKERS.flatMap((marker) => placesHoldingSecret(marker, { client, toastCalls, watch, shownField: "none" }).map((place) => `${marker}: ${place}`));

  it("is nowhere but on screen while it is there, and nowhere at all once it is started over or left", async () => {
    fakeTables();
    const { user, client } = renderCreateWithAI();
    await toDraft(user);
    choose(TABLE, "the customer.csv");
    await screen.findByText(/the customer\.csv/);
    // Nowhere but in the page's own markup: the name of the file.
    expect(where(client).filter((place) => !place.endsWith(": document"))).toEqual([]);
    await user.click(button("Start over"));
    expect(where(client)).toEqual([]);
    expect(window.history.state === null || !JSON.stringify(window.history.state).includes("leaf")).toBe(true);
  });

  it("left and opened again, the page holds nothing of it", async () => {
    fakeTables();
    const { user, client } = renderCreateWithAI();
    await toDraft(user);
    await user.click(button("go elsewhere"));
    await screen.findByText("elsewhere page");
    expect(where(client)).toEqual([]);
  });

  it("is forgotten when a plan of it was confirmed", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(button("Draft plan"));
    await user.type(await passwordBox(), "typed-pw");
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(await screen.findByLabelText("Table")).toHaveValue("");
    expect(tables.sentTables).toHaveLength(1);
  });

  /** A plan of the table is written while a second draft of the same table is out. */
  async function writtenWhileAnotherIsOut(answer: Answer) {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(button("Draft plan"));
    await passwordBox();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    const late = held(answer);
    tables.table = late.answer;
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(2));
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    await user.type(await passwordBox(), "typed-pw");
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    return { tables, user, late };
  }
  const back = (user: ReturnType<typeof renderCreateWithAI>["user"]) => user.click(screen.getByRole("link", { name: "Back to all plans" }));

  it("stays while another draft of it is out, whose refusal is then told on the form", async () => {
    const { user, late } = await writtenWhileAnotherIsOut(coded(422, "no_name_column", "No column was recognized."));
    await back(user);
    expect(await screen.findByLabelText("Table")).toHaveValue(TABLE);
    late.release();
    expect(await screen.findByRole("alert")).toHaveTextContent("No column was recognized.");
    // The plan that was written has nothing to do with the table any more, looked at again or not.
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    await screen.findByText("2 created.");
    await back(user);
    expect(await screen.findByLabelText("Table")).toHaveValue(TABLE);
    expect(screen.getByRole("alert")).toHaveTextContent("No column was recognized.");
  });

  it("stays for the plan another draft of it makes, also when the person waited on the written one", async () => {
    const second = tablePlan({ id: PLAN_B });
    const { tables, user, late } = await writtenWhileAnotherIsOut(() => HttpResponse.json(second, { status: 201 }));
    tables.service.stored.set(PLAN_B, second);
    late.release();
    await waitFor(() => expect(toastCalls).toHaveLength(1));
    await back(user);
const plans = () => screen.getAllByRole("link", { name: "2 devices from Leaf switch" });
    await waitFor(() => expect(plans()).toHaveLength(2));
    await user.click(plans()[0]);
    await user.click(await screen.findByRole("button", { name: "Change the columns" }));
    expect(screen.getByLabelText("Table")).toHaveValue(TABLE);
    await user.click(button("Draft plan"));
    await user.type(await passwordBox(), "typed-pw");
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    await back(user);
    expect(await screen.findByLabelText("Table")).toHaveValue("");
  });

  it("is gone once a plan of it was written, also when the person went back to the list before the answer", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(button("Draft plan"));
    await user.type(await passwordBox(), "typed-pw");
    const rows = tablePlan().rows.map((each) => ({ ...each, result: "created" as const }));
    const late = held(() => HttpResponse.json(tablePlan({ rows })));
    tables.service.answers.confirm = late.answer;
    await user.click(button("Create 2 devices"));
    await back(user);
    expect(await screen.findByLabelText("Table")).toHaveValue(TABLE);
    late.release();
    await waitFor(() => expect(screen.getByLabelText("Table")).toHaveValue(""));
  });

  it("the whole of both requests: the table, the choices, and nothing else of the page", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.click(screen.getByLabelText("Hold back column 3"));
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    const { file, ...rest } = tables.sentTables[0];
    expect(file).toEqual([TABLE]);
    // No cell and no header is in any other part.
    expect(JSON.stringify(rest)).not.toMatch(/rack|hush|leaf|pw/);
    expect(Object.keys(rest).sort()).toEqual(["header_line", "held_back", "separator", "template_id", "topology_type"]);
  });
});

describe("the mapping of a plan is corrected (AI-TABLE-19)", () => {
  const second = () => tablePlan({ id: PLAN_B, fingerprint: "b", source_table: sourceTable({ mapped_by: "person" }) });

  it("goes back to the same table with the plan's mapping, by hand, and makes another plan without reading again", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await user.selectOptions(await screen.findByLabelText("Topology type"), "CLOUD");
    await toDraft(user);
    await user.click(button("Draft plan"));
    expect(screen.queryByRole("button", { name: "Refine plan" })).toBeNull();
    await user.click(await screen.findByRole("button", { name: "Change the columns" }));
    await waitFor(() => expect(screen.getByRole("heading", { name: "Columns HERD read" })).toHaveFocus());
    expect(screen.getByLabelText("Name of the device, from column")).toHaveValue("1");
    expect(screen.getByLabelText("IP address, from column")).toHaveValue("2");
    await user.selectOptions(screen.getByLabelText("Login, from column"), "3");
    tables.table = () => {
      tables.service.stored.set(PLAN_B, second());
      return HttpResponse.json(second(), { status: 201 });
    };
    await user.click(button("Draft plan"));
    expect(await screen.findByText(/matched to the fields by hand/)).toBeVisible();
    expect(tables.sentColumns).toHaveLength(1);
    expect(JSON.parse(tables.sentTables[1].mapping[0])).toEqual({
      name_column: 1,
      fields: [{ column: 2, field: "ip" }, { column: 3, field: "login" }],
    });
  });

  it("is not offered once the table is another, or after a reload", async () => {
    const tables = fakeTables();
    const { user, unmount } = renderCreateWithAI();
    await toDraft(user);
    await user.click(button("Draft plan"));
    await screen.findByRole("button", { name: "Change the columns" });
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.type(await screen.findByLabelText("Table"), "x");
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByText(/this page does not hold the table of this plan/)).toBeVisible();
    expect(screen.queryByRole("button", { name: "Change the columns" })).toBeNull();
    unmount();
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/this page does not hold the table of this plan/)).toBeVisible();
    expect(tables.sentTables).toHaveLength(1);
  });

  it("an answer after the person went to another plan is told in a toast and moves nobody", async () => {
    const tables = fakeTables(tablePlan({ id: PLAN_B }));
    const { user } = renderCreateWithAI();
    await toDraft(user);
    const late = held(() => HttpResponse.json(tablePlan(), { status: 201 }));
    tables.table = late.answer;
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(1));
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    await screen.findByRole("heading", { name: /^Plan of 2 devices/ });
    late.release();
    await waitFor(() => expect(toastCalls.map(([message]) => toastText(message)).join()).toMatch(/plan of 2 devices is ready/));
    expect(screen.getByTestId("location")).toHaveTextContent(PLAN_B);
  });

  it("brings the form of a table back with the plan's own topology type, and waits for a draft that is out", async () => {
    const tables = fakeTables();
    const { user } = renderCreateWithAI();
    await user.selectOptions(await screen.findByLabelText("Topology type"), "CLOUD");
    await toDraft(user);
    tables.table = () => {
      tables.service.stored.set(PLAN_A, tablePlan({ topology_type: "CLOUD" }));
      return HttpResponse.json(tablePlan({ topology_type: "CLOUD" }), { status: 201 });
    };
    await user.click(button("Draft plan"));
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    await user.selectOptions(screen.getByLabelText("Topology type"), "PHYSICAL");
    const late = held(coded(422, "no_name_column", "No column was recognized."));
    tables.table = late.answer;
    await user.click(button("Draft plan"));
    await waitFor(() => expect(tables.sentTables).toHaveLength(2));
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByRole("button", { name: "Change the columns" })).toBeDisabled();
    late.release();
    await waitFor(() => expect(button("Change the columns")).toBeEnabled());
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.click(screen.getByLabelText("In your own words"));
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    await user.click(await screen.findByRole("button", { name: "Change the columns" }));
    expect(screen.getByLabelText("Table")).toHaveValue(TABLE);
    expect(screen.getByLabelText("Topology type")).toHaveValue("CLOUD");
  });

  it("another template asks for the table to be read again, and a deleted one takes the columns away", async () => {
    const tables = fakeTables();
    tables.service.templates = [withFields(), template("dddddddd-4444-4444-8444-444444444444", "Spine")];
    const { user } = renderCreateWithAI();
    await toDraft(user);
    await user.selectOptions(screen.getByLabelText("Template"), await screen.findByRole("option", { name: /Spine/ }));
    expect(draftButton()).toBeNull();
    await user.click(button("Read the columns"));
    await waitFor(() => expect(tables.sentColumns[1]?.template_id).toEqual(["dddddddd-4444-4444-8444-444444444444"]));
  });
});
