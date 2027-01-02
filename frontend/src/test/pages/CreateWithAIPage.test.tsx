import { http, HttpResponse } from "msw";
import { act, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastCalls = vi.hoisted(() => [] as unknown[][]);
vi.mock("react-hot-toast", () => {
  const told = (...args: unknown[]) => void toastCalls.push(args);
  return { default: Object.assign(told, { success: told, error: told, dismiss: vi.fn(), remove: vi.fn() }) };
});

import { PASSWORD_MANAGER_OPT_OUT } from "@/components/admin/secretFieldGuards";
import { givenText, LOST_MARK_TEXT, NO_SECRETS_TEXT } from "@/lib/devicePlans";
import { useAuthStore } from "@/stores/authStore";
import { flushPending } from "../flushPending";
import { server } from "../mocks/server";
import { placesHoldingSecret, startLeakWatch, stopLeakWatch, type LeakWatch } from "../secretLeaks";
import { toastText } from "../toastText";
import {
  button,
  cellsOf,
  coded,
  done,
  draftWith,
  fakeService,
  FIELDS,
  passwordBox,
  plan,
  planOfBoth,
  plannedGroup,
  PLAN_A,
  PLAN_B,
  refusedWith,
  renderCreateWithAI,
  row,
  stored,
  template,
  type Answer,
  type RouteName,
} from "../fixtures/devicePlans";

const ACCEPTED = "Accepted by inventory";
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-/i;
let watch: LeakWatch;

beforeEach(() => {
  toastCalls.length = 0;
  localStorage.clear();
  sessionStorage.clear();
  watch = startLeakWatch();
});
afterEach(() => {
  stopLeakWatch(watch);
  vi.useRealTimers();
});

describe("Create with AI: when the page works (AI-PLAN-18)", () => {
  it.each([
    ["false", { enabled: true, admin_assistant: false }],
    ["missing", { enabled: true }],
  ])("opened while admin_assistant is %s it says that the feature is off and asks nothing of the plans", async (_w, status) => {
    const service = fakeService(plan());
    service.status = status;
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/The AI assistant for administrators is off/)).toBeVisible();
    await flushPending();
    expect(service.sent).toEqual([]);
    expect(screen.queryByRole("button", { name: /Draft|Create \d/ })).toBeNull();
  });

  it("a status that could not be read is said, with Retry, and never read as on or off", async () => {
    const service = fakeService(plan());
    let works = false;
    server.use(
      http.get("/api/ai/status", () => (works ? HttpResponse.json(service.status) : HttpResponse.json({ detail: "restarting" }, { status: 503 }))),
    );
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the AI status. restarting");
    expect(screen.queryByText(/assistant for administrators is off/)).toBeNull();
    expect(service.sent).toEqual([]);
    works = true;
    await user.click(button("Retry loading the AI status"));
    expect(await screen.findByRole("button", { name: "Create 2 devices" })).toBeInTheDocument();
  });

  it("with no AI provider nothing is drafted or refined, and a plan is still read and confirmed", async () => {
    const service = fakeService(plan());
    service.status = { enabled: false, admin_assistant: true };
    const { user } = renderCreateWithAI();
    await user.click(await screen.findByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByText(/AI is not set up/)).toBeVisible();
    await user.type(screen.getByLabelText("What should change"), "rename them");
    expect(button("Refine plan")).toBeDisabled();
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    expect(await screen.findByText("2 created.")).toBeVisible();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(await screen.findByText(/AI is not set up/)).toBeVisible();
    // The template and the text are there, so only the missing provider holds the button.
    await user.selectOptions(screen.getByLabelText("Template"), await screen.findByRole("option", { name: /Leaf switch/ }));
    await user.type(screen.getByLabelText("Devices"), "leaf-01");
    expect(button("Draft plan")).toBeDisabled();
  });
});

describe("Create with AI: a draft (AI-PLAN-19)", () => {
  it("sends the template, the topology type, and the text as typed, and shows the stored plan", async () => {
    const service = fakeService();
    const { user } = renderCreateWithAI();
    await user.selectOptions(await screen.findByLabelText("Topology type"), "CLOUD");
    await draftWith(user, "leaf-01 10.0.0.1\n leaf-02\t10.0.0.2");
    await waitFor(() => expect(screen.getByRole("heading", { name: "Plan of 2 devices from the template Leaf switch" })).toHaveFocus());
    expect(service.bodiesOf("draft")).toEqual([
      { template_id: service.templates.map((t) => (t as { id: string }).id)[0], topology_type: "CLOUD", text: "leaf-01 10.0.0.1\n leaf-02\t10.0.0.2" },
    ]);
    expect(service.bodiesOf("confirm")).toEqual([]);
  });

  it("offers only templates a device can be created from", async () => {
    const service = fakeService();
    service.templates = [template("t-1", "Known"), template("t-2", "No vendor", { vendor: "unknown" }), template("t-3", "No model", { model: "unknown" })];
    renderCreateWithAI();
    await screen.findByRole("option", { name: /Known/ });
    expect(screen.queryByRole("option", { name: /No vendor|No model/ })).toBeNull();
  });

  it("warns beside each box the model reads, tied to the box", async () => {
    fakeService(plan());
    const { user } = renderCreateWithAI();
    expect(await screen.findByLabelText("Devices")).toHaveAccessibleDescription(expect.stringContaining(NO_SECRETS_TEXT));
    await user.click(await screen.findByRole("link", { name: /2 devices from/ }));
    expect(await screen.findByLabelText("What should change")).toHaveAccessibleDescription(expect.stringContaining(NO_SECRETS_TEXT));
  });

  it("does not cut a text over the limit: it says so and sends nothing", async () => {
    fakeService();
    const { user } = renderCreateWithAI();
    await draftWith(user, "x".repeat(20_001));
    expect(screen.getByLabelText("Devices")).toHaveValue("x".repeat(20_001));
    expect(screen.getByText(/20001 of 20000 characters\. Shorten the text/)).toBeVisible();
    expect(button("Draft plan")).toBeDisabled();
  });

  it("names the lines the mask cut, with their text while the page has it, and by number after", async () => {
    const service = fakeService();
    const masked = plan({ masked_lines: [2] });
    service.answers.draft = () => {
      service.stored.set(PLAN_A, masked);
      return HttpResponse.json(masked, { status: 201 });
    };
    const { user, unmount } = renderCreateWithAI();
    await draftWith(user, "leaf-01 10.0.0.1\nleaf-02 password hunter2 10.0.0.2");
    expect(await screen.findByText(/line 2 of the text/)).toBeVisible();
    expect(screen.getByText("leaf-02 password hunter2 10.0.0.2")).toBeVisible();
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    expect(screen.queryByText(/hunter2/)).toBeNull();
    unmount();
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/line 2 of the text/)).toBeVisible();
    expect(screen.queryByText(/hunter2/)).toBeNull();
  });

  it("the text of one draft is never shown as another plan's", async () => {
    const service = fakeService(plan({ id: PLAN_B, masked_lines: [1] }));
    const { user } = renderCreateWithAI();
    await draftWith(user, "leaf-01 password hunter2");
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    service.stored.delete(PLAN_A);
    await user.click((await screen.findAllByRole("link", { name: /2 devices from/ })).at(-1) as HTMLElement);
    expect(await screen.findByText(/line 1 of the text/)).toBeVisible();
    expect(screen.queryByText(/hunter2/)).toBeNull();
  });

  it.each([
    ["ends before a draft may", 60, 1],
    ["outlasts any draft", 3600, 0],
  ])("a sign-in that %s is renewed first, once", async (_what, seconds, refreshes) => {
    const service = fakeService();
    const jwt = (left: number) => `${btoa("{}")}.${btoa(JSON.stringify({ sub: "alice", exp: Math.floor(Date.now() / 1000) + left }))}.s`;
    const seen: string[] = [];
    server.use(
      http.post("/api/auth/refresh", () => {
        seen.push("refresh");
        return HttpResponse.json({ access_token: jwt(7200), refresh_token: "r2" });
      }),
    );
    const { user } = renderCreateWithAI();
    localStorage.setItem("refresh_token", "r");
    localStorage.setItem("access_token", jwt(seconds));
    act(() => useAuthStore.setState({ accessToken: jwt(seconds), refreshToken: "r", lastSubject: "alice" }));
    await draftWith(user, "leaf-01");
    await waitFor(() => expect(service.bodiesOf("draft")).toHaveLength(1));
    expect(seen).toHaveLength(refreshes);
  });
});

describe("Create with AI: the plan is shown as it is stored (AI-PLAN-20)", () => {
  it("shows every row, every value, and every mark, the values all rows share once", async () => {
    const long = "v".repeat(3000);
    fakeService(
      plan({
        fields: [...FIELDS, { ...FIELDS[0], key: "note", label: "Note", required: true }],
        rows: [
          row(1, { marks: { name: ["not_in_text"], values: { ip: ["not_in_text", "outer_space"] }, from_template: [], missing: ["note"] } }),
          row(2, { name: " leaf ", values: { login: "admin", note: long }, marks: { name: ["outer_space", "hidden_characters"], values: {}, from_template: [], missing: ["ip"] } }),
          row(3, { name: "", values: { ip: "10.0.0.3", login: "admin", note: "n" }, refused: "Device name is required" }),
        ],
      }),
    );
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/^Compare every row with your list/)).toHaveTextContent(
      'Compare every row with your list. "not found in the text" asks you to look at a value: HERD did not find it as a word of its own in what you wrote. You may have typed it all the same, inside a longer entry such as 10,20. A value without this mark can still be wrong or belong to another device.',
    );
    expect(await cellsOf(1)).toEqual(["1", `${stored("leaf-01")}not found in the text`, `${stored("10.0.0.1")}not found in the textstarts or ends with a space`, "missing", ACCEPTED]);
    expect(await cellsOf(2)).toEqual(["2", `${stored(" leaf ")}starts or ends with a spaceholds characters that do not show`, "missing", stored(long), ACCEPTED]);
    expect(await cellsOf(3)).toEqual(["3", "no name", stored("10.0.0.3"), stored("n"), "Left outDevice name is required"]);
    const shared = screen.getByText("The same for every device").parentElement as HTMLElement;
    expect(within(shared).getByText("Login").closest("div")).toHaveTextContent("Loginvalue admin");
    expect(within(shared).getByText("Password").closest("div")).toHaveTextContent("Passwordyou type it below");
    expect(button("Create 2 devices")).toBeInTheDocument();
    expect(screen.getByText(/1 device left out|Type the missing/)).toBeVisible();
    // A mark asks for a look and holds nothing: only the missing password held the button.
    await user.type(await passwordBox(), "typed");
    expect(button("Create 2 devices")).toBeEnabled();
  });

  // jsdom lays nothing out, so this reads what the page asks of the browser.
  it("asks the browser to keep a value's spaces, wrap it, isolate its direction, and never clip it", async () => {
    fakeService(plan({ rows: [row(1, { name: "a  b", values: { ip: "x  y", login: "s  t" } }), row(2, { values: { ip: "z", login: "s  t" } })] }));
    const { container } = renderCreateWithAI(PLAN_A);
    await cellsOf(1);
    for (const text of ["a  b", "x  y", "s  t"]) {
      const shown = [...container.querySelectorAll("bdi")].filter((element) => element.textContent === text);
      expect(shown).toHaveLength(1);
      expect(shown[0]).toHaveClass("whitespace-break-spaces", "[overflow-wrap:anywhere]");
      for (let at: Element | null = shown[0]; at !== null && !at.matches("tr, dl"); at = at.parentElement) {
        expect(at.className).not.toMatch(/truncate|line-clamp|text-ellipsis|text-clip|overflow-(x-|y-)?hidden|(^| )(max-)?h-\d|sr-only/);
      }
    }
  });

  it("shares a value only when every row has it with the same marks, and never in a plan of one row", async () => {
    const service = fakeService(
      plan({ rows: [row(1, { values: { ip: "10.0.0.1" } }), row(2, { values: { ip: "10.0.0.1" }, marks: { name: [], values: { ip: ["not_in_text"] }, from_template: [], missing: [] } })] }),
    );
    const { unmount } = renderCreateWithAI(PLAN_A);
    expect((await cellsOf(1))[2]).toBe(stored("10.0.0.1"));
    expect((await cellsOf(2))[2]).toBe(`${stored("10.0.0.1")}not found in the text`);
    unmount();
    service.stored.set(PLAN_A, plan({ rows: [row(1)] }));
    renderCreateWithAI(PLAN_A);
    expect(await cellsOf(1)).toEqual(["1", stored("leaf-01"), stored("10.0.0.1"), stored("admin"), ACCEPTED]);
  });

  it("says what the template fills, with its default, and of a password only that it does", async () => {
    fakeService(
      plan({
        fields: [FIELDS[0], FIELDS[1], { ...FIELDS[2], has_default: true }, { ...FIELDS[2], key: "enable", label: "Enable", required: false }],
        rows: [
          row(1, { values: { ip: "a" }, waits_for: [], marks: { name: [], values: {}, from_template: ["login", "password"], missing: [] } }),
          row(2, { values: { ip: "b", login: "x" }, waits_for: [], marks: { name: [], values: {}, from_template: ["password"], missing: [] } }),
        ],
      }),
    );
    renderCreateWithAI(PLAN_A);
    expect((await cellsOf(1))[3]).toBe(`from the template: ${stored("root")}`);
    expect(screen.getByText("Password").closest("div")).toHaveTextContent("Passwordfrom the template");
    expect(screen.getByText("Enable").closest("div")).toHaveTextContent("Enablenot set");
    expect(screen.queryByPlaceholderText("password")).toBeNull();
    expect(button("Create 2 devices")).toBeEnabled();
  });

  it("renders nothing the model or inventory wrote as markup, and reads odd keys as keys", async () => {
    const markup = '<img src=x onerror="boom()"><b>bold</b> [link](http://x)';
    fakeService(
      plan({
        template_name: markup,
        explanation: markup,
        fields: [{ ...FIELDS[0], key: "constructor", label: markup }],
        rows: [
          row(1, { name: markup, values: { constructor: markup } as never, waits_for: [], refused: markup }),
          row(2, { values: {}, waits_for: [] }),
        ],
      }),
    );
    const { container } = renderCreateWithAI(PLAN_A);
    expect(await cellsOf(1)).toEqual(["1", stored(markup), stored(markup), `Left out${markup}`]);
    expect((await cellsOf(2))[2]).toBe("not given");
    expect(container.querySelector("img, b, a[href='http://x']")).toBeNull();
    const words = screen.getByRole("heading", { name: "What the assistant wrote" }).closest("div")?.parentElement;
    expect(words).toHaveTextContent(markup);
  });

  it("shows the assistant's words to the person who reviews the plan, and to nobody after", async () => {
    const service = fakeService(plan({ explanation: "I read the table.", mine: false }));
    const { unmount } = renderCreateWithAI(PLAN_A);
    await cellsOf(1);
    expect(screen.queryByText("I read the table.")).toBeNull();
    unmount();
    service.stored.set(PLAN_A, done({ explanation: "I read the table." }));
    renderCreateWithAI(PLAN_A);
    await cellsOf(1);
    expect(screen.queryByText("I read the table.")).toBeNull();
  });

  it("shows names and never an id, in the list, on a plan, and in a failed read", async () => {
    const service = fakeService(plan(), done({ id: PLAN_B }));
    const { user, container } = renderCreateWithAI();
    await screen.findAllByRole("link", { name: "2 devices from Leaf switch" });
    const read = () => container.textContent?.replace(screen.getByTestId("location").textContent ?? "", "") ?? "";
    expect(read()).toMatch(/alice/);
    expect(read()).not.toMatch(UUID);
    await user.click(screen.getAllByRole("link", { name: "2 devices from Leaf switch" })[0]);
    await screen.findByText("2 created.");
    expect(read()).not.toMatch(UUID);
    service.stored.clear();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(await screen.findByText("No plans yet")).toBeVisible();
    expect(read()).not.toMatch(UUID);
  });

  it("a confirmed plan of another person is read, with who made it, and offers nothing", async () => {
    fakeService(plan({ mine: false, person: "bob", rows: [row(1, { result: "refused", reason: "taken" })] }));
    const { unmount } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/Made by/)).toHaveTextContent("Made by bob");
    expect(await cellsOf(1)).toEqual(["1", stored("leaf-01"), stored("10.0.0.1"), stored("admin"), "Refusedtaken"]);
    expect(screen.queryByText(/^Compare every row/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Refine|Create|Plan the rest/ })).toBeNull();
    unmount();
    fakeService(plan({ mine: false, person: "bob" }));
    renderCreateWithAI(PLAN_A);
    await cellsOf(1);
    expect(screen.queryByRole("button", { name: /Refine|Create|Plan the rest/ })).toBeNull();
  });
});

describe("Create with AI: what a refinement changed (AI-PLAN-20)", () => {
  const OPS_FOR_ADMIN = `${stored("ops")}changed, was ${stored("admin")}${givenText(3)}`;
  const earlier = plan({ rows: [row(1), row(2), row(3)] });
  const refined = plan({
    id: PLAN_B,
    from_plan_id: PLAN_A,
    rows: [row(1, { values: { ip: "10.0.0.1", login: "ops" } }), row(2, { values: { login: "ops" } }), row(3, { name: "spine-01", values: { ip: "10.0.0.3", login: "ops" } })],
  });

  it("marks each value and row the plan before had not, names the rows gone, and the plan by its time", async () => {
    fakeService(earlier, refined);
    renderCreateWithAI(PLAN_B);
    expect(await screen.findByText(/^Made from the plan of/)).toHaveTextContent(
      `Made from the plan of ${new Date(earlier.created_at).toLocaleString()}. What is new or changed since is marked in the list. No longer in the plan: ${stored("leaf-03")}.`,
    );
    // A value every row holds alike stays in the list when it is a change.
    expect((await cellsOf(1)).slice(1, 4)).toEqual([stored("leaf-01"), stored("10.0.0.1"), OPS_FOR_ADMIN]);
    expect((await cellsOf(2)).slice(1, 4)).toEqual([stored("leaf-02"), `not givenchanged, was ${stored("10.0.0.2")}`, OPS_FOR_ADMIN]);
    expect((await cellsOf(3)).slice(1, 4)).toEqual([`${stored("spine-01")}${givenText(1)}new row`, stored("10.0.0.3"), `${stored("ops")}${givenText(3)}`]);
  });

  it("says of an unchanged value that lost its mark that only the remark holds it", async () => {
    const marked = { name: ["not_in_text" as const, "outer_space" as const], values: { login: ["not_in_text" as const], ip: ["not_in_text" as const] }, from_template: [], missing: [] };
    const none = { name: [], values: {}, from_template: [], missing: [] };
    const before = plan({ rows: [row(1, { marks: marked }), row(2, { marks: { ...marked, name: [] } })] });
    const after = plan({
      id: PLAN_B,
      from_plan_id: PLAN_A,
      rows: [row(1, { marks: { ...none, name: ["outer_space"], values: { ip: ["not_in_text"] } } }), row(2, { values: { ip: "10.9.9.9", login: "admin" }, marks: none })],
    });
    const service = fakeService(before, after);
    const { unmount } = renderCreateWithAI(PLAN_B);
    await screen.findByText(/^Made from the plan of/);
    // The login is the same on every row and still stands in the list, where the note can be read.
    expect((await cellsOf(1)).slice(1, 4)).toEqual([`${stored("leaf-01")}starts or ends with a space${LOST_MARK_TEXT}`, `${stored("10.0.0.1")}not found in the text`, `${stored("admin")}${LOST_MARK_TEXT}`]);
    expect((await cellsOf(2)).slice(1, 4)).toEqual([stored("leaf-02"), `${stored("10.9.9.9")}changed, was ${stored("10.0.0.2")}${givenText(1)}`, `${stored("admin")}${LOST_MARK_TEXT}`]);
    unmount();
    // With the plan before gone, nothing is known of its marks and nothing is said.
    service.stored.delete(PLAN_A);
    renderCreateWithAI(PLAN_B);
    await cellsOf(1);
    expect(screen.queryByText(LOST_MARK_TEXT)).toBeNull();
  });

  it("says that nothing is marked when the plan before is gone, and the plan can still be confirmed", async () => {
    fakeService(refined);
    const { user } = renderCreateWithAI(PLAN_B);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /Could not load the plan this one was made from\. There is no such plan\. *What this plan changed in it is not marked, nor is a value that a remark of yours has\./,
    );
    expect(screen.queryByText(/^Made from the plan of/)).toBeNull();
    await user.type(await passwordBox(), "typed");
    expect(button("Create 3 devices")).toBeEnabled();
  });

  it("names that differ only in case are pointed at", async () => {
    fakeService(plan({ rows: [row(1, { name: "Leaf-1" }), row(2, { name: "leaf-1" }), row(3), row(4, { name: "leaf-03" })] }));
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/^Names that differ only in case/)).toHaveTextContent(
      "Names that differ only in case are different devices: value Leaf-1, value leaf-1.",
    );
  });

  it("the list tells an open plan from the one that replaced it, and calls no confirmed one replaced", async () => {
    const third = "dddddddd-4444-4444-8444-444444444444";
    fakeService(done(), plan({ id: PLAN_B, from_plan_id: PLAN_A }), plan({ id: third, from_plan_id: PLAN_B }));
    renderCreateWithAI();
    const listed = (await screen.findAllByRole("link", { name: /2 devices from/ })).map((link) => link.closest("tr"));
    const states = listed.map((line) => within(line as HTMLElement).getAllByRole("cell")[2].textContent);
    expect(states).toEqual(["Not confirmed", "Not confirmedreplaced by a later plan", "Done"]);
  });

  // The service's next kind of plan: the page has no place for a device group.
  it.each([
    ["on a stored template", plan()],
    ["on a template of its own", planOfBoth()],
  ])("a plan with a device group, %s, is in the list, and opened it is neither shown nor confirmed", async (_how, made) => {
    const service = fakeService({ ...made, groups: 1, new_groups: [{ name: "Leaves" }] } as never);
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/Could not load the plan.*could not be read/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^(Create \d|Refine)/ })).toBeNull();
    expect(screen.queryByRole("heading", { name: /^Plan of/ })).toBeNull();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(await screen.findByRole("link", { name: /2 devices/ })).toBeInTheDocument();
    expect(service.bodiesOf("confirm")).toEqual([]);
  });

  it("a plan that creates a device group is in the list, and opened it is neither shown nor confirmed", async () => {
    const service = fakeService(plan({ groups: 1, new_groups: [plannedGroup()] }));
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/Could not load the plan.*could not be read/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^(Create \d|Refine)/ })).toBeNull();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(await screen.findByRole("link", { name: /devices? from/ })).toBeInTheDocument();
    expect(service.bodiesOf("confirm")).toEqual([]);
  });

  it("a plan of the rest names no created device as gone", async () => {
    const before = plan({ rows: [row(1, { result: "created" }), row(2, { result: "refused", reason: "x" }), row(3, { result: "not_known", reason: "y" })] });
    fakeService(before, plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1, { name: "leaf-02", values: { ip: "10.0.0.2", login: "admin" } })] }));
    renderCreateWithAI(PLAN_B);
    expect(await screen.findByText(/^Made from the plan of/)).not.toHaveTextContent(/No longer/);
    expect(await cellsOf(1)).toEqual(["1", stored("leaf-02"), stored("10.0.0.2"), stored("admin"), ACCEPTED]);
  });

  it("a whole number the browser rounds is said not to be shown exactly", async () => {
    const odd = JSON.parse(JSON.stringify(plan({ rows: [row(1, { values: { ip: "AS" as never } })] })).replace('"AS"', "12345678901234567890"));
    fakeService(odd);
    renderCreateWithAI(PLAN_A);
    expect((await cellsOf(1))[2]).toBe("value 12345678901234567000the browser cannot show this number exactly");
  });

  it("two whole numbers the browser rounds alike are not the same for every device, and a rounded default says so", async () => {
    const serial = { ...FIELDS[0], key: "serial", label: "Serial", type: "number" };
    const text = JSON.stringify(
      plan({
        fields: [serial, { ...serial, key: "asset", label: "Asset", default: 333, has_default: true }],
        rows: [1, 2].map((n) => row(n, { values: { serial: n * 111 }, waits_for: [], marks: { name: [], values: {}, from_template: ["asset"], missing: [] } })),
      }),
    )
      .replace('"serial":111', '"serial":12345678901234567890')
      .replace('"serial":222', '"serial":12345678901234567891')
      .replace('"default":333', `"default":${"9".repeat(309)}`);
    const service = fakeService(plan());
    service.answers.read = () => new HttpResponse(text, { headers: { "Content-Type": "application/json" } });
    renderCreateWithAI(PLAN_A);
    const inexact = "the browser cannot show this number exactly";
    expect((await cellsOf(1))[2]).toBe(`${stored("12345678901234567000")}${inexact}`);
    expect(screen.getByText("Asset").closest("div")).toHaveTextContent(`Assetfrom the template: ${stored("Infinity")}${inexact}`);
  });

  it.each([
    ["fewer rows than it counts", { devices: 3 }],
    ["a value under a password field", { rows: [row(1, { values: { ip: "a", password: "from-the-model" } })] }],
  ])("a plan with %s is said not to be read, and offers nothing to confirm", async (_what, over) => {
    fakeService(plan(over));
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not load the plan\./);
    expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
    expect(screen.queryByText("from-the-model")).toBeNull();
  });
});

describe("Create with AI: one button writes, once, the plan on screen (AI-PLAN-21)", () => {
  it("sends the plan's id and fingerprint and the typed password, once for a double click", async () => {
    const service = fakeService(plan());
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("button", { name: "Create 2 devices" })).toBeDisabled();
    await user.type(await passwordBox(), "typed{Enter}");
    await flushPending();
    expect(service.bodiesOf("confirm")).toEqual([]);
    await user.dblClick(button("Create 2 devices"));
    expect(await screen.findByText("2 created.")).toBeVisible();
    expect(service.sent.filter((request) => request.route === "confirm")).toEqual([
      { route: "confirm", path: `/api/ai/admin/plans/${PLAN_A}/confirm`, body: { fingerprint: "fingerprint-a", passwords: { password: "typed" }, row_passwords: {} } },
    ]);
    expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
  });

  it("no other control of the page sends a confirm", async () => {
    const service = fakeService(plan({ rows: [row(1, { result: "not_known", reason: "lost" }), row(2, { result: "refused", reason: "taken" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Look again" }));
    await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
    await user.type(await screen.findByLabelText("What should change"), "more{Enter}");
    await user.click(button("Refine plan"));
    await waitFor(() => expect(service.bodiesOf("refine")).toHaveLength(1));
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    await draftWith(user, "leaf-01");
    await waitFor(() => expect(service.bodiesOf("draft")).toHaveLength(1));
    await flushPending();
    expect(service.bodiesOf("confirm")).toEqual([]);
  });

  it("while a refinement is out nothing can be confirmed, and then only the plan that replaced the list", async () => {
    const service = fakeService(plan());
    let arrive: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => (arrive = resolve));
    const refined = plan({ id: PLAN_B, fingerprint: "fingerprint-b", from_plan_id: PLAN_A, rows: [row(1, { name: "spine-01" })] });
    service.answers.refine = async () => {
      await arrived;
      service.stored.set(PLAN_B, refined);
      return HttpResponse.json(refined, { status: 201 });
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed-for-a");
    await user.type(screen.getByLabelText("What should change"), "one spine");
    await user.click(button("Refine plan"));
    expect(button("Create 2 devices")).toBeDisabled();
    await user.click(button("Create 2 devices"));
    arrive();
    expect(await screen.findByRole("button", { name: "Create 1 device" })).toBeDisabled();
    expect(service.bodiesOf("refine")).toEqual([{ remark: "one spine" }]);
    // What was typed for the old plan is not carried over to one the person has not read.
    expect(await passwordBox()).toHaveValue("");
    await user.type(await passwordBox(), "typed-for-b");
    await user.click(button("Create 1 device"));
    expect(await screen.findByText("1 created.")).toBeVisible();
    expect(service.sent.filter((r) => r.route === "confirm").map((r) => [r.path.split("/").at(-2), r.body])).toEqual([
      [PLAN_B, { fingerprint: "fingerprint-b", passwords: { password: "typed-for-b" }, row_passwords: {} }],
    ]);
  });

  it("while a confirm is out nothing of the plan can be changed or refined", async () => {
    const service = fakeService(plan());
    service.answers.confirm = () => new Promise<Response>(() => undefined);
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await screen.findByLabelText("What should change"), "one spine");
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    await waitFor(() => expect(service.bodiesOf("confirm")).toHaveLength(1));
    expect(button("Creating...")).toBeDisabled();
    expect(button("Refine plan")).toBeDisabled();
    expect(screen.getByLabelText("What should change")).toBeDisabled();
    expect(await passwordBox()).toBeDisabled();
    expect(screen.getByLabelText("A device with a password of its own")).toBeDisabled();
  });

  it("a plan whose every row was refused has no button to create anything", async () => {
    fakeService(plan({ rows: [row(1, { refused: "taken" })] }));
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByText(/Every device of this plan is left out/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
    expect(screen.queryByPlaceholderText("password")).toBeNull();
  });
});

describe("Create with AI: a typed password (AI-PLAN-22)", () => {
  it("one box serves every row, a row can have its own, and a refused row is asked for none", async () => {
    const service = fakeService(plan({ rows: [row(1), row(2), row(3, { refused: "taken" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    expect(await passwordBox()).toHaveAttribute("type", "password");
    expect(await passwordBox()).toHaveAttribute("placeholder", "password");
    const chooser = screen.getByLabelText("A device with a password of its own");
    expect(within(chooser).queryByRole("option", { name: /leaf-03/ })).toBeNull();
    await user.selectOptions(chooser, "2");
    await user.click(button("Add"));
    expect(await passwordBox("row 2: leaf-02")).toHaveFocus();
    await user.type(await passwordBox("every other device"), "shared");
    // A device with its own box never falls back to the shared one without a word.
    expect(button("Create 2 devices")).toBeDisabled();
    await user.type(await passwordBox("row 2: leaf-02"), "own");
    await user.click(button("Create 2 devices"));
    await screen.findByText(/2 created/);
    expect(service.bodiesOf("confirm")).toEqual([
      { fingerprint: "fingerprint-a", passwords: { password: "shared" }, row_passwords: { "2": { password: "own" } } },
    ]);
  });

  it("asks password managers to leave each box alone", async () => {
    fakeService(plan());
    const { user } = renderCreateWithAI(PLAN_A);
    await user.selectOptions(await screen.findByLabelText("A device with a password of its own"), "1");
    await user.click(button("Add"));
    for (const whose of ["every other device", "row 1: leaf-01"]) {
      const box = await passwordBox(whose);
      for (const [name, value] of Object.entries(PASSWORD_MANAGER_OPT_OUT)) expect(box).toHaveAttribute(name.toLowerCase(), value);
    }
  });

  it("a device gives its own password up again", async () => {
    const service = fakeService(plan());
    const { user } = renderCreateWithAI(PLAN_A);
    await user.selectOptions(await screen.findByLabelText("A device with a password of its own"), "1");
    await user.click(button("Add"));
    await user.type(await passwordBox("row 1: leaf-01"), "own");
    await user.click(button("Use the shared password for row 1: leaf-01"));
    expect(screen.getByLabelText("A device with a password of its own")).toHaveFocus();
    await user.type(await passwordBox(), "shared");
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    expect(service.bodiesOf("confirm")).toEqual([{ fingerprint: "fingerprint-a", passwords: { password: "shared" }, row_passwords: {} }]);
  });

  const SECRET = "Vx9-typed-password-4Kq";
  const ends: [string, Answer | null, RegExp][] = [
    ["done", null, /2 created/],
    ["refused", coded(409, "template_changed", "The template was changed."), /The template was changed/],
    ["refused by the bounds of the body", refusedWith(422, [{ loc: ["body", "passwords", "password"], msg: "String should have at most 1024 characters", input: SECRET }]), /at most 1024/],
    ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 }), /No usable answer came back/],
    ["no answer", () => HttpResponse.error(), /No usable answer came back/],
    ["another shape", () => HttpResponse.json({ ok: true, echo: SECRET }), /No usable answer came back/],
  ];
  it.each(ends)("is nowhere but in its box, and nowhere at all after the end: %s", async (_end, answer, said) => {
    const service = fakeService(plan());
    if (answer) service.answers.confirm = answer;
    const { user, client } = renderCreateWithAI(PLAN_A);
    const places = (shownField: string) => placesHoldingSecret(SECRET, { client, toastCalls, watch, shownField });
    await user.type(await passwordBox(), SECRET);
    // Only the box itself, whose value React mirrors in its attribute.
    expect(places("none")).toEqual(["document"]);
    await user.click(button("Create 2 devices"));
    expect((await screen.findAllByText(said))[0]).toBeVisible();
    await flushPending();
    expect(service.bodiesOf("confirm")).toHaveLength(1);
    expect(places("none")).toEqual([]);
    const box = screen.queryByLabelText("Password for every device");
    if (box) expect(box).toHaveValue("");
  });

  it("is forgotten when the page was left before the confirm ended, and the end is told", async () => {
    const service = fakeService(plan());
    let arrive: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => (arrive = resolve));
    service.answers.confirm = async () => {
      await arrived;
      return HttpResponse.json(done());
    };
    const { user, client } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), SECRET);
    await user.click(button("Create 2 devices"));
    await user.click(button("go elsewhere"));
    expect(placesHoldingSecret(SECRET, { client, toastCalls, watch, shownField: "none" })).toEqual([]);
    arrive();
    await waitFor(() => expect(toastCalls.map((call) => call[0])).toEqual(["Create with AI: 2 created."]));
    expect(placesHoldingSecret(SECRET, { client, toastCalls, watch, shownField: "none" })).toEqual([]);
  });
});

describe("Create with AI: what became of each row (AI-PLAN-23)", () => {
  it("says each result with its reason, and a changed device loudly on the plan", async () => {
    fakeService(
      plan({
        problem: "The inventory changed devices that existed already: leaf-05.",
        rows: [
          row(1, { result: "created" }),
          row(2, { result: "refused", reason: "Device with name 'leaf-02' already exists" }),
          row(3, { result: "not_known", reason: "The answer was lost." }),
          row(4, { result: "not_tried", reason: "taken", refused: "taken" }),
          row(5, { result: "changed_existing", reason: "It existed." }),
        ],
      }),
    );
    renderCreateWithAI(PLAN_A);
    const ends = [];
    for (const number of [1, 2, 3, 4, 5]) ends.push((await cellsOf(number)).at(-1));
    expect(ends).toEqual([
      "Created",
      "RefusedDevice with name 'leaf-02' already exists",
      "Not knownThe answer was lost.",
      "Not triedtaken",
      "Existing device changedIt existed.",
    ]);
    expect(screen.getByRole("alert")).toHaveTextContent("The inventory changed devices that existed already: leaf-05.");
    expect(screen.getByText("1 existing device changed, 1 created, 1 refused, 1 not tried, 1 not known.")).toBeVisible();
  });

  it("a plan is read again each time it is opened", async () => {
    const service = fakeService(plan({ rows: [row(1, { result: "not_known", reason: "lost" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    await screen.findByText("1 not known.");
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    service.stored.set(PLAN_A, plan({ rows: [row(1, { result: "created" })] }));
    await user.click(await screen.findByRole("link", { name: /1 device from/ }));
    expect(await screen.findByText("1 created.")).toBeVisible();
  });

  it("Look again reads the plan, which settles what was not known", async () => {
    const service = fakeService(plan({ rows: [row(1, { result: "not_known", reason: "lost" })] }));
    const { user } = renderCreateWithAI(PLAN_A);
    await screen.findByText("1 not known.");
    service.stored.set(PLAN_A, plan({ rows: [row(1, { result: "created" })] }));
    await user.click(button("Look again"));
    expect(await screen.findByText("1 created.")).toBeVisible();
    expect(screen.queryByRole("button", { name: "Look again" })).toBeNull();
  });

  it("Plan the rest again shows the new plan of the rows not created; none is offered when nothing is left", async () => {
    const service = fakeService(plan({ rows: [row(1, { result: "created" }), row(2, { result: "refused", reason: "taken" })] }));
    const rest = plan({ id: PLAN_B, rows: [row(1, { name: "leaf-02" })] });
    service.answers.again = () => {
      service.stored.set(PLAN_B, rest);
      return HttpResponse.json(rest, { status: 201 });
    };
    const { user, unmount } = renderCreateWithAI(PLAN_A);
    await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
    expect(await screen.findByRole("button", { name: "Create 1 device" })).toBeVisible();
    expect((await cellsOf(1))[1]).toBe(stored("leaf-02"));
    unmount();
    service.stored.set(PLAN_A, done());
    renderCreateWithAI(PLAN_A);
    await screen.findByText("2 created.");
    expect(screen.queryByRole("button", { name: "Plan the rest again" })).toBeNull();
  });
});

// Every refusal of the six routes (AI-PLAN-24): the service's own sentence, on the page.
const NOT_FOUND = coded(404, "plan_not_found", "There is no such plan. A plan that nobody confirms is deleted after 24 hours.");
const OFF = refusedWith(403, "The AI assistant for administrators is disabled");
const ROLE = refusedWith(403, "Admin access required");
const UNREACHABLE = coded(503, "inventory_unreachable", "The template could not be read from the inventory. Nothing was created. Try again.");
const UNCHECKED = coded(502, "list_not_checked", "Your sign-in ended before the check. The list could not be checked, so no plan was made. Try again.");
const CHANGED = coded(409, "template_changed", "The template 'Leaf switch' was changed since this plan was made. Nothing was created. Refine the plan or draft it again.");
const GONE = coded(409, "template_gone", "The template 'Leaf switch' was deleted since this plan was made. Nothing was created.");
const REFUSED = coded(403, "inventory_refused", "The inventory refused to show the template: Admin access required");
const HONORED = coded(502, "create_only_not_honored", "The inventory would change devices that exist instead of refusing their names: leaf-01. No plan was made and nothing was changed.");
const UNUSABLE = coded(422, "template_not_usable", "No device can be made from the template 'Leaf switch': its vendor or model is not known; set both first.");
const FROM_THE_MODEL: [string, Answer, RegExp][] = [
  ["assistant_failed", coded(502, "assistant_failed", "The assistant did not answer, so no plan was made. Try again."), /did not answer, so no plan/],
  ["answer_cut", coded(502, "answer_cut", "The assistant's answer was too long and was cut off, so no plan was made."), /was cut off/],
  ["answer_unreadable", coded(502, "answer_unreadable", "The assistant's answer could not be read as a list of devices, so no plan was made. Try again."), /could not be read as a list/],
  ["answer_held_a_password", coded(502, "answer_held_a_password", "The assistant filled in a password field, which it must never do, so no plan was made."), /filled in a password field/],
  ["no_devices", coded(422, "no_devices", "The assistant found no device in the text, so no plan was made."), /found no device/],
  ["too_many_devices", coded(422, "too_many_devices", "The text describes more than 50 devices, and one plan holds at most 50. No plan was made."), /more than 50 devices/],
  ["the daily quota", refusedWith(429, { limit: 5, used: 5, remaining: 0, reset_at: "2030-01-03T00:00:00Z" }), /Daily AI limit reached; it resets at/],
  ["no provider", refusedWith(503, "AI orchestrator is not configured"), /AI orchestrator is not configured/],
  ["the provider down", refusedWith(503, "AI provider is unreachable"), /AI provider is unreachable/],
  ["the text too long", refusedWith(422, [{ loc: ["body", "text"], msg: "String should have at most 20000 characters" }]), /at most 20000 characters/],
];
const SHARED: [string, Answer, RegExp][] = [
  ["the feature off", OFF, /assistant for administrators is disabled/],
  ["not an admin", ROLE, /Admin access required/],
  ["inventory_refused", REFUSED, /refused to show the template/],
  ["inventory_unreachable", UNREACHABLE, /could not be read from the inventory/],
];
const REHEARSED: [string, Answer, RegExp][] = [
  ["list_not_checked", UNCHECKED, /Your sign-in ended before the check/],
  ["create_only_not_honored", HONORED, /would change devices that exist/],
  ["template_not_usable", UNUSABLE, /vendor or model is not known; set/],
];
const OF_A_PLAN: [string, Answer, RegExp][] = [
  ["plan_not_found", NOT_FOUND, /There is no such plan/],
  ["template_gone", GONE, /was deleted since/],
];
const REFUSALS: [Exclude<RouteName, "list" | "read">, [string, Answer, RegExp][]][] = [
  ["draft", [["template_not_found", coded(404, "template_not_found", "This template does not exist any more."), /does not exist any more/], ...SHARED, ...FROM_THE_MODEL, ...REHEARSED]],
  ["refine", [...SHARED, ...OF_A_PLAN, ...FROM_THE_MODEL, ...REHEARSED]],
  [
    "again",
    [
      ...SHARED, ...OF_A_PLAN, ...REHEARSED,
      ["template_changed", CHANGED, /was changed since/],
      ["plan_not_finished", coded(409, "plan_not_finished", "This plan is not confirmed, or its devices are still being written."), /still being written/],
      ["nothing_left", coded(409, "nothing_left", "No device of this plan was refused or not tried."), /was refused or not tried/],
    ],
  ],
  [
    "confirm",
    [
      ...SHARED, ...OF_A_PLAN,
      ["template_changed", CHANGED, /was changed since/],
      ["another_plan", coded(409, "another_plan", "This is not the plan that was shown. Nothing was created. Open the plan again."), /not the plan that was shown/],
      ["nothing_to_create", coded(409, "nothing_to_create", "The inventory refused every device of this plan, so there is nothing to create."), /refused every device/],
      ["password_missing", coded(422, "password_missing", "Type the missing passwords first: password (row 1). Nothing was created."), /password \(row 1\)/],
      ["unknown_password_field", coded(422, "unknown_password_field", "A password was sent for a field or a row this plan does not ask one for. Nothing was created."), /does not ask one for/],
    ],
  ],
];

/** Brings the page to where `route` is sent, and sends it. */
async function send(route: Exclude<RouteName, "list" | "read">, service: ReturnType<typeof fakeService>) {
  const { user } = renderCreateWithAI(route === "draft" ? undefined : PLAN_A);
  if (route === "draft") await draftWith(user, "leaf-01");
  else if (route === "again") await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
  else if (route === "refine") {
    await user.type(await screen.findByLabelText("What should change"), "more");
    await user.click(button("Refine plan"));
  } else {
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
  }
  await waitFor(() => expect(service.bodiesOf(route)).toHaveLength(1));
  return user;
}
const planFor = (route: RouteName) => (route === "again" ? plan({ rows: [row(1, { result: "refused", reason: "x" })] }) : plan());
const ACTION: Record<string, RegExp> = { draft: /^Draft plan$/, refine: /^Refine plan$/, again: /^Plan the rest again$/, confirm: /^Create 2 devices$/ };

describe.each(REFUSALS)("Create with AI: a refused %s (AI-PLAN-24)", (route, refusals) => {
  it.each(refusals)("%s is told in the service's words, and the page stays usable", async (_code, answer, sentence) => {
    const service = fakeService(planFor(route));
    service.answers[route] = answer;
    await send(route, service);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(sentence);
    expect(alert).not.toHaveTextContent(/may have been/);
    expect(button(ACTION[route])).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /\.\.\.$/ })).toBeNull();
    expect(toastCalls).toEqual([]);
  });
});

describe("Create with AI: a lost, late, or wrong-shaped answer of each request (AI-PLAN-25)", () => {
  const nothing: [string, Answer][] = [
    ["no answer", () => HttpResponse.error()],
    ["a 500 in plain text", () => new HttpResponse("Internal Server Error", { status: 500 })],
    ["the gateway's 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["a 503 that says nothing", () => new HttpResponse("", { status: 503 })],
    ["a 504 with a text", () => HttpResponse.json({ detail: "timed out" }, { status: 504 })],
    ["a 2xx of another shape", () => HttpResponse.json({ id: PLAN_A })],
    ["a 2xx with a row that cannot be read", () => HttpResponse.json({ ...plan(), rows: [{ number: 1, name: { a: 1 } }] })],
    ["a 2xx of a plan with a device group", () => HttpResponse.json({ ...plan(), groups: 1, new_groups: [plannedGroup()] })],
    ["a page of HTML", () => new HttpResponse("<html></html>", { headers: { "Content-Type": "text/html" } })],
  ];
  const writes = ["draft", "refine", "again", "confirm"] as const;

  const everyWrite = writes.flatMap((route) => nothing.map(([what, answer]) => [route, what, answer] as const));
  it.each(everyWrite)(
    "%s with %s is said to be not known, never to have failed, and is not sent again",
    async (route, _what, answer) => {
      const service = fakeService(planFor(route));
      service.answers[route] = answer;
      await send(route, service);
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(route === "confirm" ? /the devices may have been created/ : /the plan may have been made/);
      expect(alert).not.toHaveTextContent(/fail/i);
      expect(service.bodiesOf(route)).toHaveLength(1);
    },
  );

  it.each(["refine", "confirm"] as const)("%s with a 4xx that says nothing is a refusal", async (route) => {
    const service = fakeService(plan());
    service.answers[route] = refusedWith(400, undefined);
    await send(route, service);
    expect(await screen.findByRole("alert")).toHaveTextContent("The server refused the request.");
  });

  it("a confirm answered with another plan is no answer", async () => {
    const service = fakeService(plan());
    service.answers.confirm = () => HttpResponse.json(done({ id: PLAN_B }));
    await send("confirm", service);
    expect(await screen.findByRole("alert")).toHaveTextContent(/may have been created/);
  });

  it("a confirm answered while the devices are still being written is read again until it is done", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const service = fakeService(plan());
    const writing = plan({ state: "confirmed", confirmed_by: "alice", confirmed_at: new Date().toISOString() });
    service.answers.confirm = () => {
      service.stored.set(PLAN_A, writing);
      return HttpResponse.json(writing);
    };
    await send("confirm", service);
    expect(await screen.findByText(/The devices are being created/)).toBeVisible();
    service.stored.set(PLAN_A, done());
    await vi.advanceTimersByTimeAsync(4_500);
    expect(await screen.findByText("2 created.")).toBeVisible();
    expect(service.bodiesOf("confirm")).toHaveLength(1);
  });

  it("a confirm that was answered is shown also when the plan cannot be read after it", async () => {
    const service = fakeService(plan());
    service.answers.confirm = () => {
      service.answers.read = () => HttpResponse.error();
      return HttpResponse.json(done());
    };
    await send("confirm", service);
    expect(await screen.findByText("2 created.")).toBeVisible();
    expect(await screen.findByText(/Could not refresh the plan/)).toBeVisible();
  });

  it("a confirm whose answer was lost shows what the service recorded", async () => {
    const service = fakeService(plan());
    service.answers.confirm = () => {
      service.stored.set(PLAN_A, done());
      return HttpResponse.error();
    };
    await send("confirm", service);
    expect(await screen.findByText("2 created.")).toBeVisible();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("after a lost confirm the page keeps reading an open plan until the service has marked it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const service = fakeService(plan());
    service.answers.confirm = () => HttpResponse.error();
    await send("confirm", service);
    await screen.findByRole("alert");
    service.stored.set(PLAN_A, plan({ state: "confirmed", confirmed_by: "alice", confirmed_at: new Date().toISOString() }));
    await vi.advanceTimersByTimeAsync(4_500);
    expect(await screen.findByText(/The devices are being created/)).toBeVisible();
    expect((await cellsOf(1)).at(-1)).toBe("Being created");
    service.stored.set(PLAN_A, done());
    await vi.advanceTimersByTimeAsync(4_500);
    expect(await screen.findByText("2 created.")).toBeVisible();
    const reads = service.bodiesOf("read").length;
    await vi.advanceTimersByTimeAsync(20_000);
    expect(service.bodiesOf("read")).toHaveLength(reads);
    expect(service.bodiesOf("confirm")).toHaveLength(1);
  });

  it("a draft whose answer was lost shows in the list when the service has made it, until the next draft", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const service = fakeService();
    service.answers.draft = () => HttpResponse.error();
    const user = await send("draft", service);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "No usable answer came back, so the plan may have been made, or may still be made. Check the list of plans before trying again.",
    );
    expect(await screen.findByText("No plans yet")).toBeVisible();
    service.stored.set(PLAN_A, plan());
    await vi.advanceTimersByTimeAsync(4_500);
    expect(await screen.findByRole("link", { name: "2 devices from Leaf switch" })).toBeVisible();
    expect(service.bodiesOf("draft")).toHaveLength(1);
    // A refusal says that no plan was made, so there is none to wait for.
    service.answers.draft = coded(422, "no_devices", "The assistant found no device in the text, so no plan was made.");
    await user.click(button("Draft plan"));
    expect(await screen.findByText(/found no device/)).toBeVisible();
    await flushPending();
    const reads = service.bodiesOf("list").length;
    await vi.advanceTimersByTimeAsync(20_000);
    expect(service.bodiesOf("list")).toHaveLength(reads);
  });

  it.each(nothing)("the list with %s is said not to be read, never to be empty, and Retry brings it", async (_what, answer) => {
    const service = fakeService(plan());
    service.answers.list = answer;
    const { user } = renderCreateWithAI();
    expect(await screen.findByRole("alert")).toHaveTextContent(/Could not load the plans\./);
    expect(screen.queryByText("No plans yet")).toBeNull();
    expect(screen.queryByText("Loading plans...")).toBeNull();
    delete service.answers.list;
    await user.click(button("Retry loading the plans"));
    expect(await screen.findByRole("link", { name: /2 devices from/ })).toBeVisible();
  });

  it.each([...nothing, ["a refusal", NOT_FOUND] as [string, Answer]])(
    "a plan with %s is said not to be read, offers nothing to confirm, and Retry brings it",
    async (_what, answer) => {
      const service = fakeService(plan());
      service.answers.read = answer;
      const { user } = renderCreateWithAI(PLAN_A);
      expect(await screen.findByRole("alert")).toHaveTextContent(/Could not load the plan\./);
      expect(screen.queryByText("Loading the plan...")).toBeNull();
      expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
      delete service.answers.read;
      await user.click(button("Retry loading the plan"));
      expect(await screen.findByRole("button", { name: "Create 2 devices" })).toBeInTheDocument();
    },
  );

  const afterLeaving: [Exclude<RouteName, "list" | "read">, string, Answer | undefined, string][] = [
    ["draft", "made", undefined, "The plan of 2 devices is ready. It is in the list under Create with AI."],
    ["refine", "made", undefined, "The plan of 2 devices is ready. It is in the list under Create with AI."],
    ["again", "made", undefined, "The plan of 2 devices is ready. It is in the list under Create with AI."],
    ["draft", "refused", coded(422, "no_devices", "No device in the text."), "Create with AI: No device in the text."],
    ["confirm", "that changed a device", () => HttpResponse.json(done({ problem: "The inventory changed devices that existed: leaf-01." })), "Create with AI: The inventory changed devices that existed: leaf-01."],
    ["confirm", "refused", CHANGED, "Create with AI: The template 'Leaf switch' was changed"],
    ["confirm", "lost", () => HttpResponse.error(), "Create with AI: No usable answer came back, so the devices may have been created. Open the plan"],
  ];
  it.each(afterLeaving)(
    "%s %s after the person left the page is told in a toast and moves nobody",
    async (route, _end, answer, said) => {
      const service = fakeService(planFor(route));
      let arrive: () => void = () => undefined;
      const arrived = new Promise<void>((resolve) => (arrive = resolve));
      service.answers[route] = async () => {
        await arrived;
        return answer ? answer() : HttpResponse.json(plan({ id: PLAN_B }), { status: 201 });
      };
      const user = await send(route, service);
      await user.click(button("go elsewhere"));
      arrive();
      await waitFor(() => expect(toastCalls).toHaveLength(1));
      expect(toastText(toastCalls[0][0])).toContain(said);
      expect(screen.getByText("elsewhere page")).toBeVisible();
    },
  );

  it("a draft that ends while another plan is on screen leaves that plan there, and holds a second draft until then", async () => {
    const service = fakeService(done({ id: PLAN_B }));
    let arrive: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => (arrive = resolve));
    service.answers.draft = async () => {
      await arrived;
      service.stored.set(PLAN_A, plan());
      return HttpResponse.json(plan(), { status: 201 });
    };
    const user = await send("draft", service);
    await user.click(screen.getByRole("link", { name: /2 devices from/ }));
    await screen.findByText("2 created.");
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    expect(button("Drafting...")).toBeDisabled();
    await user.click(await screen.findByRole("link", { name: /2 devices from/ }));
    arrive();
    await waitFor(() => expect(toastCalls).toHaveLength(1));
    expect(screen.getByText("2 created.")).toBeVisible();
    expect(screen.getByTestId("location")).toHaveTextContent(PLAN_B);
  });
});

describe("Create with AI: somebody else acts between two steps (AI-PLAN-21, AI-PLAN-25)", () => {
  it("another tab confirmed the plan: this one's confirm shows what became of the first", async () => {
    const service = fakeService(plan());
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    const first = plan({ rows: [row(1, { result: "created" }), row(2, { result: "refused", reason: "taken" })] });
    service.answers.confirm = () => {
      service.stored.set(PLAN_A, first);
      return HttpResponse.json(first);
    };
    await user.click(button("Create 2 devices"));
    expect(await screen.findByText("1 created, 1 refused.")).toBeVisible();
  });

  it("another tab confirmed the plan and this one reads it: nothing is left to confirm, and what was typed is gone", async () => {
    const service = fakeService(plan());
    const { user, client } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed-here");
    service.stored.set(PLAN_A, done());
    await client.invalidateQueries();
    expect(await screen.findByText("2 created.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
    expect(screen.queryByPlaceholderText("password")).toBeNull();
    // A late answer from before that confirm brings the boxes back, and they are empty.
    service.stored.set(PLAN_A, plan());
    await client.invalidateQueries();
    expect(await passwordBox()).toHaveValue("");
  });

  it("the plan was refined in another tab: this tab still confirms what it shows and nothing else", async () => {
    const service = fakeService(plan());
    const { user, client } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    service.stored.set(PLAN_B, plan({ id: PLAN_B, fingerprint: "fingerprint-b", from_plan_id: PLAN_A }));
    await client.invalidateQueries();
    await user.click(button("Create 2 devices"));
    await screen.findByText("2 created.");
    expect(service.bodiesOf("confirm")).toEqual([{ fingerprint: "fingerprint-a", passwords: { password: "typed" }, row_passwords: {} }]);
  });

  it("the feature is switched off while the page is open: the confirm says so, and the next status takes the page away", async () => {
    const service = fakeService(plan());
    const { user, client } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    service.answers.confirm = OFF;
    service.status = { enabled: true, admin_assistant: false };
    await user.click(button("Create 2 devices"));
    expect(await screen.findByRole("alert")).toHaveTextContent("The AI assistant for administrators is disabled");
    await client.invalidateQueries({ queryKey: ["ai", "status"] });
    expect(await screen.findByText(/The AI assistant for administrators is off/)).toBeVisible();
    expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
  });

  it("the template was deleted: the form no longer holds it, and a confirm of a plan of it is refused", async () => {
    const service = fakeService(plan());
    const { user, client } = renderCreateWithAI();
    await screen.findByRole("option", { name: /Leaf switch/ });
    await user.selectOptions(screen.getByLabelText("Template"), screen.getByRole("option", { name: /Leaf switch/ }));
    await user.type(screen.getByLabelText("Devices"), "leaf-01");
    expect(button("Draft plan")).toBeEnabled();
    service.templates = [];
    await client.invalidateQueries({ queryKey: ["templates"] });
    expect(await screen.findByText(/No device template with a known vendor/)).toBeVisible();
    expect(button("Draft plan")).toBeDisabled();
    await user.click(screen.getByRole("link", { name: /2 devices from/ }));
    await user.type(await passwordBox(), "typed");
    service.answers.confirm = GONE;
    await user.click(button("Create 2 devices"));
    expect(await screen.findByRole("alert")).toHaveTextContent(/was deleted since this plan was made/);
    expect((await cellsOf(1))[1]).toBe(stored("leaf-01"));
  });

  it("the session ended between the review and the confirm: one confirm, one refresh, and what is said is a refusal", async () => {
    const service = fakeService(plan());
    const { user, client } = renderCreateWithAI(PLAN_A);
    localStorage.setItem("access_token", useAuthStore.getState().accessToken ?? "");
    localStorage.setItem("refresh_token", "r");
    let refreshes = 0;
    server.use(
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ detail: "Refresh token was revoked" }, { status: 401 });
      }),
    );
    service.answers.confirm = refusedWith(401, "Token has expired");
    await user.type(await passwordBox(), "typed-secret");
    await user.click(button("Create 2 devices"));
    const said = () => [...toastCalls.map((call) => toastText(call[0])), ...screen.queryAllByRole("alert").map((a) => a.textContent)].join(" ");
    await waitFor(() => expect(said()).toMatch(/revoked|expired/), { timeout: 5000 });
    expect(said()).not.toMatch(/may have been created/);
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
    expect([service.bodiesOf("confirm").length, refreshes]).toEqual([1, 1]);
    expect(placesHoldingSecret("typed-secret", { client, toastCalls, watch, shownField: "none" })).toEqual([]);
  });
});
