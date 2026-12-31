import { focusManager } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { act, cleanup, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { EARLIER_PLANS_MAX } from "@/api/devicePlans";
import { COPIED_TEXT, givenText, LOST_MARK_TEXT, MARK_LABELS, OUTCOME_LABELS, PAGE_WORDS } from "@/lib/devicePlans";
import { useAuthStore } from "@/stores/authStore";
import type { DevicePlan } from "@/types/devicePlan.types";
import { flushPending } from "../flushPending";
import { server } from "../mocks/server";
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
  PLAN_A,
  PLAN_B,
  renderCreateWithAI,
  row,
  type Answer,
  type FakeService,
} from "../fixtures/devicePlans";

const PLAN_C = "cccccccc-4444-4222-8222-222222222222";
const none = { name: [], values: {}, from_template: [], missing: [] };

beforeEach(() => {
  localStorage.clear();
  sessionStorage.clear();
});
afterEach(() => {
  vi.useRealTimers();
});

describe("Create with AI: what the page says stays true (AI-PLAN-20, AI-PLAN-25)", () => {
  it("a mark that an earlier refinement took off is still told on the plan after it", async () => {
    const marked = { ...none, values: { ip: ["not_in_text" as const] } };
    fakeService(
      plan({ rows: [row(1, { marks: marked }), row(2)] }),
      plan({ id: PLAN_B, from_plan_id: PLAN_A }),
      plan({ id: PLAN_C, from_plan_id: PLAN_B }),
    );
    renderCreateWithAI(PLAN_C);
    await screen.findByText(/^Made from the plan of/);
    expect((await cellsOf(1))[2]).toContain(LOST_MARK_TEXT);
  });

  it("while the plan before is being read the page says so, or holds the button", async () => {
    const refined = plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1, { waits_for: [] })] });
    const service = fakeService(refined);
    service.answers.read = () =>
      service.sent.at(-1)?.path.endsWith(PLAN_A) ? new Promise<Response>(() => undefined) : HttpResponse.json(refined);
    renderCreateWithAI(PLAN_B);
    await cellsOf(1);
    await flushPending();
    const isSaid = screen.queryByText(/plan this one was made from/) !== null;
    expect(isSaid || button("Create 1 device").matches(":disabled")).toBe(true);
  });

  it("a stored text that equals a word of the page reads otherwise than that word", async () => {
    fakeService(
      plan({
        rows: [
          row(1, { values: { ip: "missing", login: "not given" } }),
          row(2, { values: {}, marks: { ...none, missing: ["ip"] } }),
          row(3, { name: "no name", values: { ip: "x", login: "from the template: root" } }),
          row(4, { name: "", values: { ip: "x" }, marks: { ...none, from_template: ["login"] }, refused: "Device name is required" }),
        ],
        fields: FIELDS,
      }),
    );
    renderCreateWithAI(PLAN_A);
    const [one, two, three, four] = [await cellsOf(1), await cellsOf(2), await cellsOf(3), await cellsOf(4)];
    expect.soft(one[2]).not.toBe(two[2]);
    expect.soft(one[3]).not.toBe(two[3]);
    expect.soft(three[1]).not.toBe(four[1]);
    expect.soft(three[3]).not.toBe(four[3]);
  });

  it("two devices whose names read alike can be told apart where a password is given to one", async () => {
    fakeService(plan({ rows: [row(1, { name: "leaf 1" }), row(2, { name: "leaf  1" })] }));
    renderCreateWithAI(PLAN_A);
    const chooser = await screen.findByLabelText("A device with a password of its own");
    // A list of choices collapses white space.
    const read = within(chooser).getAllByRole("option").slice(1).map((option) => option.textContent?.replace(/\s+/g, " "));
    expect(new Set(read).size).toBe(2);
  });

  it("after a confirm and the read after it were both lost the page keeps reading the plan, as it says", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const service = fakeService(plan());
    service.answers.confirm = () => {
      service.answers.read = () => HttpResponse.error();
      service.stored.set(PLAN_A, done());
      return HttpResponse.error();
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    expect(await screen.findByText(/This page keeps reading the plan/)).toBeVisible();
    await flushPending();
    delete service.answers.read;
    await vi.advanceTimersByTimeAsync(60_000);
    await flushPending();
    expect(screen.queryByText("2 created.")).not.toBeNull();
  });

  it("after a refinement whose answer was lost the list is read until the plan is there", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const service = fakeService(plan());
    service.answers.refine = () => HttpResponse.error();
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await screen.findByLabelText("What should change"), "one spine");
    await user.click(button("Refine plan"));
    await screen.findByText(/may still be made/);
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await screen.findByRole("link", { name: "2 devices from Leaf switch" });
    service.stored.set(PLAN_B, plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1)] }));
    await vi.advanceTimersByTimeAsync(9_000);
    expect(screen.queryByRole("link", { name: "1 device from Leaf switch" })).not.toBeNull();
  });
});

// What stands outside the boxes of stored texts is what the page says itself. A list of choices
// can hold no box: there the number of the row comes before a name.
function saidByThePage(element: Element): string[] {
  const walker = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
  const said: string[] = [];
  while (walker.nextNode()) {
    if (walker.currentNode.parentElement?.closest("[data-stored], option") === null) said.push(walker.currentNode.textContent ?? "");
  }
  return said;
}

describe("Create with AI: a stored text and a word of the page are never one another (AI-PLAN-20)", () => {
  const WORDS = [...Object.values(PAGE_WORDS), ...Object.values(MARK_LABELS), ...Object.values(OUTCOME_LABELS), LOST_MARK_TEXT, givenText(1), givenText(2), COPIED_TEXT];

  /** Everywhere the review shows a stored text, with `text` in each place. */
  async function reviewOf(text: string) {
    const every = { name: ["not_in_text" as const], values: { ip: ["outer_space" as const, "hidden_characters" as const] }, from_template: ["login"], missing: [] };
    fakeService(
      plan({ rows: [row(1, { name: text, values: { ip: "x", note: text } }), row(2, { name: `${text} gone` })] }),
      plan({
        id: PLAN_B,
        from_plan_id: PLAN_A,
        fields: [...FIELDS.slice(0, 1), { ...FIELDS[1], default: text }, FIELDS[2], { ...FIELDS[0], key: "note", label: "Note" }],
        rows: [
          row(1, { name: text, values: { ip: text }, marks: every }),
          row(2, { name: "new", values: { ip: "y" }, marks: { ...none, from_template: ["login"], missing: ["note"] } }),
          row(3, { name: "", values: { ip: "", note: text }, marks: { ...none, from_template: ["login"] }, refused: "No name" }),
        ],
      }),
    );
    const { container } = renderCreateWithAI(PLAN_B);
    await screen.findByText(/^Made from the plan of/);
    const page = container.querySelector("table")?.parentElement?.parentElement as HTMLElement;
    const options = within(screen.getByLabelText("A device with a password of its own")).getAllByRole("option");
    const boxes = [...page.querySelectorAll("[data-stored]")].map((box) => box.textContent);
    const read = {
      page: saidByThePage(page),
      boxes,
      options: options.map((option) => option.textContent),
    };
    cleanup();
    return read;
  }

  it.each(WORDS)("a stored text that is %j changes nothing the page says, and is read as a value", async (word) => {
    const [plain, same] = [await reviewOf("qqqq"), await reviewOf(word)];
    expect(same.page).toEqual(plain.page);
    expect(same.boxes).toEqual(plain.boxes.map((box) => box?.split("qqqq").join(word)));
    expect(same.boxes.filter((box) => box === `value ${word}`)).toHaveLength(5);
    expect(same.options[1]).toMatch(/^Row 1: /);
  });

  it("the page puts no word of its own among the values that is not in that list, and none reads as a value", async () => {
    fakeService(
      plan({
        rows: [
          row(1, { values: { ip: "" }, marks: { name: ["not_in_text"], values: { ip: ["outer_space", "hidden_characters"] }, from_template: ["login"], missing: [] } }),
          row(2, { name: "", values: {}, marks: { ...none, missing: ["ip"] }, refused: "reason" }),
          row(3, { result: "created" }),
        ],
        state: "open",
      }),
    );
    renderCreateWithAI(PLAN_A);
    const table = await screen.findByRole("table", { name: "Devices of this plan" });
    const others = ["Row", "Name", "Inventory", "Values", "IP address", "Login", "reason", ": ", "1", "2", "3"];
    expect(saidByThePage(table).filter((said) => said.trim() !== "" && !others.includes(said) && !(WORDS as string[]).includes(said))).toEqual([]);
    expect(WORDS.filter((word) => /^value/i.test(word))).toEqual([]);
  });

  it("no word of the page calls a row right: one that inventory took says that", async () => {
    fakeService(plan());
    renderCreateWithAI(PLAN_A);
    expect((await cellsOf(1)).at(-1)).toBe("Accepted by inventory");
    expect(screen.getByRole("table", { name: "Devices of this plan" })).not.toHaveTextContent(/\b(ready|correct|valid|ok|checked)\b/i);
  });

  it("an empty stored text is said, since its box would show nothing", async () => {
    fakeService(plan({ rows: [row(1, { values: { ip: "", login: "a" } }), row(2)] }));
    renderCreateWithAI(PLAN_A);
    expect((await cellsOf(1))[2]).toBe("an empty text");
  });

  it("a device named like the words of the box for all has a box of its own that reads otherwise", async () => {
    fakeService(plan({ rows: [row(1, { name: "every other device" }), row(2)] }));
    const { user } = renderCreateWithAI(PLAN_A);
    await user.selectOptions(await screen.findByLabelText("A device with a password of its own"), "1");
    await user.click(button("Add"));
    expect(await passwordBox("row 1: every other device")).not.toBe(await passwordBox("every other device"));
  });

  it("the count on the button is of the rows, whatever the plan counts", async () => {
    fakeService(plan({ rows: [row(1, { waits_for: [] }), row(2, { refused: "taken" })], refused: 0 }));
    renderCreateWithAI(PLAN_A);
    expect(await screen.findByRole("button", { name: "Create 1 device" })).toBeEnabled();
    expect(screen.getByText("1 device left out. The list says why.")).toBeVisible();
  });
});

describe("Create with AI: the plans a plan came from (AI-PLAN-20)", () => {
  const marked = { ...none, values: { ip: ["not_in_text" as const] } };
  const id = (n: number) => `${String(n).padStart(8, "0")}-4444-4222-8222-222222222222`;
  /** A draft with an invented value, then `count` refinements, the first of which takes the mark off. */
  const chain = (count: number): DevicePlan[] => [
    plan({ id: id(0), rows: [row(1, { marks: marked }), row(2)] }),
    ...Array.from({ length: count }, (_, at) => plan({ id: id(at + 1), from_plan_id: id(at) })),
  ];

  it("follows them back to the first draft, and reads each once", async () => {
    const service = fakeService(...chain(6));
    renderCreateWithAI(id(6));
    await screen.findByText(/^Made from the plan of/);
    expect((await cellsOf(1))[2]).toContain(LOST_MARK_TEXT);
    expect((await cellsOf(2))[2]).not.toContain(LOST_MARK_TEXT);
    expect(screen.queryByText(/too far back to be read/)).toBeNull();
    expect(service.bodiesOf("read")).toHaveLength(7);
  });

  it("says how far back it knows when an earlier one is gone, and marks what it can", async () => {
    const plans = chain(4);
    fakeService(...plans.slice(2));
    renderCreateWithAI(id(4));
    expect(await screen.findByText(/are gone or too far back to be read\./)).toHaveTextContent(
      `The plans before the one of ${new Date(plans[2].created_at).toLocaleString()} are gone or too far back to be read. If a value came in with a remark before then, the list does not say so.`,
    );
    expect(await screen.findByText(/^Made from the plan of/)).toBeVisible();
    expect((await cellsOf(1))[2]).not.toContain(LOST_MARK_TEXT);
  });

  it("reads no more than its bound, and says so", async () => {
    const service = fakeService(...chain(EARLIER_PLANS_MAX + 3));
    renderCreateWithAI(id(EARLIER_PLANS_MAX + 3));
    expect(await screen.findByText(/are gone or too far back to be read\./, undefined, { timeout: 5000 })).toBeVisible();
    expect(service.bodiesOf("read")).toHaveLength(EARLIER_PLANS_MAX + 1);
  });

  it("holds the button until they are read, frees it when they cannot be, and a Retry holds nothing again", async () => {
    const plans = chain(2).map((each) => ({ ...each, rows: each.rows.map((one) => ({ ...one, waits_for: [] })) }));
    const service = fakeService(...plans);
    let answer: Answer = () => HttpResponse.error();
    let arrive: () => void = () => undefined;
    let arrived = new Promise<void>((resolve) => (arrive = resolve));
    // The draft is asked for last.
    service.answers.read = async () => {
      const asked = service.sent.filter((each) => each.route === "read").at(-1)?.path.split("/").at(-1) ?? "";
      if (asked === id(0)) {
        await arrived;
        return answer();
      }
      return HttpResponse.json(service.stored.get(asked));
    };
    const { user } = renderCreateWithAI(id(2));
    expect(await screen.findByText(/^Reading the plans this one was made from/)).toBeVisible();
    expect(button("Create 2 devices")).toBeDisabled();
    expect(screen.getByText("Wait until the list shows what changed.")).toBeVisible();
    arrive();
    expect(await screen.findByText(/Could not load the plan this one was made from/)).toHaveTextContent("The server did not answer.");
    expect(button("Create 2 devices")).toBeEnabled();
    expect(screen.queryByText(/^Reading the plans/)).toBeNull();
    arrived = new Promise<void>((resolve) => (arrive = resolve));
    answer = () => HttpResponse.json(plans[0]);
    await user.click(button("Retry loading the plan this one was made from"));
    expect(button("Create 2 devices")).toBeEnabled();
    arrive();
    expect(await screen.findByText(/^Made from the plan of/)).toBeVisible();
    expect((await cellsOf(1))[2]).toContain(LOST_MARK_TEXT);
  });
});

const realTimeout = globalThis.setTimeout;
const STEP = 1_000;
/** Such a test lets minutes of the page go by, which takes real seconds on a busy host. */
const MINUTES_PASS = { timeout: 20_000 };
/** Lets `ms` pass on the page's clock, second by second, with time for each answer to arrive. */
const pass = (ms: number) =>
  act(async () => {
    for (let left = ms; left > 0; left -= STEP) {
      await vi.advanceTimersByTimeAsync(Math.min(left, STEP));
      await new Promise((resolve) => realTimeout(resolve, 8));
    }
  });

describe("Create with AI: a read that is never answered (AI-PLAN-21, AI-PLAN-25)", MINUTES_PASS, () => {
  const never = () => new Promise<Response>(() => undefined);
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });

  it("does not hold the button for good", async () => {
    const refined = plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1, { waits_for: [] })] });
    const service = fakeService(refined);
    service.answers.read = () => (service.sent.at(-1)?.path.endsWith(PLAN_A) ? never() : HttpResponse.json(refined));
    renderCreateWithAI(PLAN_B);
    await screen.findByText(/^Reading the plans/);
    await pass(55_000);
    expect(button("Create 1 device")).toBeDisabled();
    await pass(7_000);
    expect(screen.getByText(/Could not load the plan this one was made from/)).toBeVisible();
    expect(button("Create 1 device")).toBeEnabled();
  });

  it("does not end the reading after a lost answer", async () => {
    const { service } = await loses("draft");
    service.answers.list = never;
    await pass(5_000);
    delete service.answers.list;
    isMade.draft(service);
    await pass(95_000);
    expect(endIsShown("draft")).toBe(true);
  });
});

type Lost = "draft" | "refine" | "again" | "confirm";
const planBefore = (route: Lost) => (route === "again" ? plan({ rows: [row(1, { result: "refused", reason: "x" })] }) : plan());
/** What the service does with the request whose answer was lost, once it has. */
const isMade: Record<Lost, (service: FakeService) => void> = {
  draft: (service) => service.stored.set(PLAN_B, plan({ id: PLAN_B, rows: [row(1), row(2), row(3)] })),
  refine: (service) => service.stored.set(PLAN_B, plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1), row(2), row(3)] })),
  again: (service) => service.stored.set(PLAN_B, plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1), row(2), row(3)] })),
  confirm: (service) => service.stored.set(PLAN_A, done()),
};

/** Sends the request, loses its answer, and goes to where its end is looked for. */
async function loses(route: Lost) {
  const service = fakeService(planBefore(route));
  service.answers[route] = () => HttpResponse.error();
  const rendered = renderCreateWithAI(route === "draft" ? undefined : PLAN_A);
  const { user } = rendered;
  if (route === "draft") await draftWith(user, "leaf-01");
  else if (route === "again") await user.click(await screen.findByRole("button", { name: "Plan the rest again" }));
  else if (route === "refine") {
    await user.type(await screen.findByLabelText("What should change"), "more");
    await user.click(button("Refine plan"));
  } else {
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
  }
  await screen.findByText(route === "confirm" ? /the devices may have been created/ : /the plan may have been made/);
  if (route === "refine" || route === "again") {
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await screen.findByText(/^(Refinement|Plan of the rest) of .*This page keeps reading the list/);
  }
  await flushPending();
  return { service, reads: route === "confirm" ? ("read" as const) : ("list" as const), ...rendered };
}
const endIsShown = (route: Lost) =>
  route === "confirm" ? screen.queryByText("2 created.") !== null : screen.queryByRole("link", { name: "Open the plan of 3 devices from Leaf switch" }) !== null;

describe.each(["draft", "refine", "again", "confirm"] as const)("Create with AI: a lost %s is followed until its end is known (AI-PLAN-25)", MINUTES_PASS, (route) => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    act(() => focusManager.setFocused(undefined));
  });

  it.each([
    ["no read", 0, () => HttpResponse.error()],
    ["one read", 1, () => HttpResponse.error()],
    ["six reads", 6, () => HttpResponse.error()],
    ["three reads with the gateway's answer", 3, () => new HttpResponse("Bad Gateway", { status: 502 })],
    ["three reads with an answer of another shape", 3, () => HttpResponse.json({ ok: true })],
  ] as [string, number, Answer][])("when %s after it fail too", async (_what, count, failure) => {
    const { service, reads } = await loses(route);
    let failed = 0;
    let together = 0;
    let most = 0;
    if (count > 0) {
      service.answers[reads] = async () => {
        together += 1;
        most = Math.max(most, together);
        await Promise.resolve();
        together -= 1;
        failed += 1;
        if (failed >= count) {
          delete service.answers[reads];
          isMade[route](service);
        }
        return failure();
      };
    } else isMade[route](service);
    for (let waited = 0; failed < count && waited < 180; waited += 2) {
      await pass(2_000);
      expect(screen.queryByText(/tries again by itself/) !== null, "the page says so while the last read failed").toBe(failed > 0);
    }
    expect([failed, most]).toEqual([count, count > 0 ? 1 : 0]);
    await pass(31_000);
    expect(endIsShown(route)).toBe(true);
    expect(screen.queryByText(/tries again by itself/)).toBeNull();
    expect(service.bodiesOf(route)).toHaveLength(1);
    // The end is known: nothing is read any more.
    const before = service.sent.length;
    await pass(70_000);
    expect(service.sent).toHaveLength(before);
  });

  it("waits longer after each failed read, and at most 30 seconds", async () => {
    const { service, reads } = await loses(route);
    const at: number[] = [];
    service.answers[reads] = () => {
      at.push(Date.now());
      return HttpResponse.error();
    };
    await pass(150_000);
    const waits = at.slice(1).map((time, index) => time - at[index]);
    expect(waits[0]).toBeGreaterThanOrEqual(3_900);
    waits.slice(1).forEach((wait, index) => expect(wait).toBeGreaterThanOrEqual(waits[index] - 200));
    expect(waits.at(-1)).toBeGreaterThanOrEqual(29_000);
    expect(waits.at(-1)).toBeLessThanOrEqual(31_000);
  });

  it("reads nothing behind a hidden tab, and goes on when it is shown again", async () => {
    const { service } = await loses(route);
    act(() => focusManager.setFocused(false));
    const before = service.sent.length;
    isMade[route](service);
    await pass(60_000);
    expect(service.sent).toHaveLength(before);
    act(() => focusManager.setFocused(true));
    await pass(5_000);
    expect(endIsShown(route)).toBe(true);
  });

  it.each([
    ["renewed: it goes on", true],
    ["refused: the page is left, and nothing is read", false],
  ])("when the sign-in ends and is %s", async (_what, isRenewed) => {
    const { service, reads } = await loses(route);
    localStorage.setItem("access_token", useAuthStore.getState().accessToken ?? "");
    localStorage.setItem("refresh_token", "r");
    const token = useAuthStore.getState().accessToken;
    server.use(
      http.post("/api/auth/refresh", () =>
        isRenewed
          ? HttpResponse.json({ access_token: token, refresh_token: "r2" })
          : HttpResponse.json({ detail: "Refresh token was revoked" }, { status: 401 }),
      ),
    );
    service.answers[reads] = () => {
      if (isRenewed) {
        delete service.answers[reads];
        isMade[route](service);
      }
      return HttpResponse.json({ detail: "Token has expired" }, { status: 401 });
    };
    await pass(8_000);
    if (isRenewed) {
      await waitFor(() => expect(endIsShown(route)).toBe(true));
      return;
    }
    expect(await screen.findByText("sign-in page")).toBeVisible();
    const before = service.sent.length;
    await pass(70_000);
    expect(service.sent).toHaveLength(before);
  });

  it("reads nothing once the page is left", async () => {
    const { service, user } = await loses(route);
    await user.click(button("go elsewhere"));
    await flushPending();
    const before = service.sent.length;
    await pass(70_000);
    expect(service.sent).toHaveLength(before);
  });
});

describe("Create with AI: what is told of lost answers (AI-PLAN-25)", MINUTES_PASS, () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  const back = () => screen.getByRole("link", { name: "Back to all plans" });

  it("a failed read of a plan that nothing waits for is not said to be tried again", async () => {
    const service = fakeService(plan());
    const { client } = renderCreateWithAI(PLAN_A);
    await cellsOf(1);
    service.answers.read = () => HttpResponse.error();
    await act(() => client.invalidateQueries());
    expect(await screen.findByText(/Could not refresh the plan\./)).toBeVisible();
    expect(screen.queryByText(/tries again by itself/)).toBeNull();
    const before = service.bodiesOf("read").length;
    await pass(40_000);
    expect(service.bodiesOf("read")).toHaveLength(before);
  });

  it("a lost confirm is still followed after a look at the list", async () => {
    const { service, user } = await loses("confirm");
    await user.click(back());
    await user.click(await screen.findByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByText(/This page keeps reading the plan/)).toBeVisible();
    isMade.confirm(service);
    await pass(4_500);
    expect(await screen.findByText("2 created.")).toBeVisible();
  });

  it("a confirm that is lost after the person went to the list is followed when the plan is opened again", async () => {
    const service = fakeService(plan());
    let arrive: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => (arrive = resolve));
    service.answers.confirm = async () => {
      await arrived;
      return HttpResponse.error();
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    await user.click(back());
    arrive();
    await flushPending();
    await user.click(await screen.findByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByText(/This page keeps reading the plan/)).toBeVisible();
    isMade.confirm(service);
    await pass(5_000);
    expect(await screen.findByText("2 created.")).toBeVisible();
  });

  it("a lost refinement is told on the plan it was asked from, and on no other", async () => {
    const { service, user } = await loses("refine");
    service.stored.set(PLAN_C, plan({ id: PLAN_C, rows: [row(1)] }));
    await pass(5_000);
    await user.click(await screen.findByRole("link", { name: "1 device from Leaf switch" }));
    await cellsOf(1);
    expect(screen.queryByText(/^Refinement of/)).toBeNull();
    await user.click(back());
    await user.click(await screen.findByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByText(/^Refinement of/)).toBeVisible();
  });

  it("one read runs at a time when a refinement and then a confirm of one plan were lost", async () => {
    const { service, user } = await loses("refine");
    service.answers.confirm = () => HttpResponse.error();
    await user.click(await screen.findByRole("link", { name: "2 devices from Leaf switch" }));
    // On the plan the list is not read, and the page does not say that it is.
    expect(await screen.findByText(/^Refinement of/)).not.toHaveTextContent(/keeps reading/);
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    await screen.findByText(/This page keeps reading the plan/);
    await flushPending();
    const lists = service.bodiesOf("list").length;
    await pass(20_000);
    expect(service.bodiesOf("list")).toHaveLength(lists);
    await user.click(back());
    await screen.findByText(/This page keeps reading the list/);
    await flushPending();
    const reads = service.bodiesOf("read").length;
    await pass(20_000);
    expect(service.bodiesOf("read")).toHaveLength(reads);
  });

  it("a draft that was answered is not taken for the lost one before it, which is still looked for", async () => {
    const { service, user } = await loses("draft");
    // A plan the page had not seen before, as every new one is.
    service.stored.clear();
    service.answers.draft = () => {
      service.stored.set(PLAN_C, plan({ id: PLAN_C }));
      return HttpResponse.json(plan({ id: PLAN_C }), { status: 201 });
    };
    await user.click(button("Draft plan"));
    await screen.findByRole("heading", { name: /Plan of 2 devices/ });
    await user.click(back());
    await screen.findByRole("link", { name: "2 devices from Leaf switch" });
    await pass(9_000);
    expect(screen.getByText(/^Draft of/)).toHaveTextContent(/may still be made/);
    isMade.draft(service);
    await pass(4_500);
    await user.click(await screen.findByRole("link", { name: "Open the plan of 3 devices from Leaf switch" }));
    await user.click(await screen.findByRole("link", { name: "Back to all plans" }));
    await screen.findAllByRole("link", { name: /devices from Leaf switch/ });
    expect(screen.queryByText(/^Draft of/)).toBeNull();
  });

  it("finds the plan while another page of the list is on screen", async () => {
    const { service, user } = await loses("draft");
    const page = (items: number) => HttpResponse.json({ items: items ? [...service.stored.values()] : [], total: 45, skip: 0, limit: 20 });
    service.answers.list = () => page(1);
    await pass(4_500);
    await user.click(await screen.findByRole("button", { name: /next/i }));
    await flushPending();
    isMade.draft(service);
    await pass(4_500);
    expect(await screen.findByRole("link", { name: "Open the plan of 3 devices from Leaf switch" })).toBeVisible();
  });

  it("says after 15 minutes of reading that it was probably not made, and reads on", async () => {
    const { service } = await loses("draft");
    // The clock is moved on, and then a read or two arrive.
    vi.setSystemTime(Date.now() + 14 * 60_000);
    await pass(5_000);
    expect(screen.getByText(/^Draft of/)).toHaveTextContent(/may still be made/);
    vi.setSystemTime(Date.now() + 2 * 60_000);
    await pass(5_000);
    expect(screen.getByText(/^Draft of/)).toHaveTextContent(/probably not made/);
    expect(screen.getByText(/^Draft of/)).not.toHaveTextContent(/may still be made|keeps reading/);
    isMade.draft(service);
    await pass(31_000);
    expect(endIsShown("draft")).toBe(true);
  });
});

describe("Create with AI: the focus after a request that ended without what was asked (AI-PLAN-24)", () => {
  const refusal = coded(409, "x", "The service says no.");
  it.each(["confirm", "refine", "again", "draft"] as const)("is where the refused %s is told, each time", async (route) => {
    const service = fakeService(planBefore(route));
    let arrive: () => void = () => undefined;
    service.answers[route] = async () => {
      await new Promise<void>((resolve) => (arrive = resolve));
      return refusal();
    };
    const { user } = renderCreateWithAI(route === "draft" ? undefined : PLAN_A);
    if (route === "draft") await draftWith(user, "leaf-01");
    if (route === "refine") await user.type(await screen.findByLabelText("What should change"), "more");
    if (route === "confirm") await user.type(await passwordBox(), "typed");
    const name = { confirm: "Create 2 devices", refine: "Refine plan", again: "Plan the rest again", draft: "Draft plan" }[route];
    for (const time of [1, 2]) {
      if (time === 2 && route === "confirm") await user.type(await passwordBox(), "typed");
      if (route !== "draft" || time === 2) await user.click(await screen.findByRole("button", { name }));
      // Chromium takes the focus from a button that goes off; jsdom leaves it there.
      await waitFor(() => expect(service.bodiesOf(route)).toHaveLength(time));
      act(() => (document.activeElement as HTMLElement).blur());
      arrive();
      const said = await screen.findByText("The service says no.");
      await waitFor(() => expect(said.closest("[tabindex='-1']")).toHaveFocus());
    }
  });

  it("stays with a control the person went on to", async () => {
    const service = fakeService(plan());
    let arrive: () => void = () => undefined;
    const arrived = new Promise<void>((resolve) => (arrive = resolve));
    service.answers.confirm = async () => {
      await arrived;
      return refusal();
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    act(() => screen.getByRole("link", { name: "Back to all plans" }).focus());
    arrive();
    await screen.findByText("The service says no.");
    expect(screen.getByRole("link", { name: "Back to all plans" })).toHaveFocus();
  });
});
