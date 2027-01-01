import { QueryClientProvider } from "@tanstack/react-query";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { HttpResponse } from "msw";
import { Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { devicePlanKey } from "@/api/devicePlans";
import { createQueryClient } from "@/lib/createQueryClient";
import { PLAN_GONE_TEXT } from "@/lib/devicePlans";
import { CreateWithAIPage } from "@/pages/admin/CreateWithAIPage";
import { MemoryDataRouter } from "../dataRouter";
import {
  button,
  coded,
  done,
  draftWith,
  fakeService,
  passwordBox,
  plan,
  PLAN_A,
  PLAN_B,
  renderCreateWithAI,
  row,
  type FakeService,
  type User,
} from "../fixtures/devicePlans";
import { flushPending } from "../flushPending";

const PLAN_C = "cccccccc-4444-4222-8222-222222222222";
const realTimeout = globalThis.setTimeout;
/** Lets `ms` pass on the page's clock, second by second, with time for each answer to arrive. */
const pass = (ms: number) =>
  act(async () => {
    for (let left = ms; left > 0; left -= 1000) {
      await vi.advanceTimersByTimeAsync(Math.min(left, 1000));
      await new Promise((resolve) => realTimeout(resolve, 8));
    }
  });
const MEANWHILE = /a plan was made meanwhile/;

async function refineAndLose(user: User) {
  await user.type(await screen.findByLabelText("What should change"), "one spine");
  await user.click(button("Refine plan"));
  await screen.findByText(/may still be made/);
  await user.click(screen.getByRole("link", { name: "Back to all plans" }));
  await pass(5_000);
}

describe("Create with AI: a plan made before a request is not said to be made by it (AI-PLAN-25)", { timeout: 20_000 }, () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("a refinement from before the page was reloaded, and the lost one is still found", async () => {
    const service = fakeService(plan(), plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1)], created_at: "2030-01-01T00:00:00Z" }));
    service.answers.refine = () => HttpResponse.error();
    const { user } = renderCreateWithAI(PLAN_A);
    await refineAndLose(user);
    expect.soft(screen.queryByText(MEANWHILE)).toBeNull();
    service.stored.set(PLAN_C, plan({ id: PLAN_C, from_plan_id: PLAN_A, rows: [row(1), row(2), row(3)], created_at: new Date().toISOString() }));
    await pass(10_000);
    expect(screen.queryByRole("link", { name: "Open the plan of 3 devices from Leaf switch" })).not.toBeNull();
  });

  it("a refinement this page showed, left with the browser's Back more than five minutes before", async () => {
    const service = fakeService(plan({ rows: [row(1)] }));
    const refined = plan({ id: PLAN_B, from_plan_id: PLAN_A });
    service.answers.refine = () => {
      service.stored.set(PLAN_B, refined);
      return HttpResponse.json(refined, { status: 201 });
    };
    renderCreateWithAI().unmount(); // Signs in.
    const Back = () => {
      const go = useNavigate();
      return <button onClick={() => void go(-1)}>Back</button>;
    };
    render(
      <QueryClientProvider client={createQueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryDataRouter initialEntries={["/admin/create-with-ai"]}>
          <CreateWithAIPage />
          <Back />
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    const user = userEvent.setup();
    await user.click(await screen.findByRole("link", { name: "1 device from Leaf switch" }));
    await user.type(await screen.findByLabelText("What should change"), "one");
    await user.click(button("Refine plan"));
    await screen.findByText(/^Made from the plan of/);
    await user.click(button("Back"));
    await screen.findByRole("heading", { name: /Plan of 1 device/ });
    await pass(6 * 60_000);
    service.answers.refine = () => HttpResponse.error();
    await refineAndLose(user);
    expect(screen.queryByText(MEANWHILE)).toBeNull();
  });

  it("an old draft of the list, which could not be read when the draft was sent", async () => {
    const service = fakeService(plan({ id: PLAN_B, rows: [row(1)] }));
    service.answers.list = () => HttpResponse.error();
    service.answers.draft = () => HttpResponse.error();
    const { user } = renderCreateWithAI();
    await draftWith(user, "leaf-01");
    await screen.findByText(/the plan may have been made/);
    delete service.answers.list;
    await pass(40_000);
    expect(screen.queryByText(MEANWHILE)).toBeNull();
  });

  it("two lost drafts and one plan: neither is said to be probably not made, since the page cannot tell whose it is", async () => {
    const service = fakeService();
    service.answers.draft = () => HttpResponse.error();
    const { user } = renderCreateWithAI();
    await draftWith(user, "leaf-01");
    await screen.findByText(/the plan may have been made/);
    await pass(10_000);
    await user.click(button("Draft plan"));
    await flushPending();
    service.stored.set(PLAN_C, plan({ id: PLAN_C }));
    await pass(5_000);
    vi.setSystemTime(Date.now() + 16 * 60_000);
    await pass(35_000);
    expect(screen.queryByText(/probably not made/)).toBeNull();
  });
});

const MINUTES_PASS = { timeout: 20_000 };
const noticeOf = (text: RegExp) => screen.getByText(text).closest("[tabindex='-1']") as HTMLElement;

describe("Create with AI: what may be the plan of a lost request (AI-PLAN-25)", MINUTES_PASS, () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("is shown with its own time where the list could not be read before, opens as itself, and is still told of then", async () => {
    const old = plan({ id: PLAN_B, rows: [row(1)], created_at: "2030-01-01T10:00:00Z" });
    const service = fakeService(old);
    service.answers.list = service.answers.draft = () => HttpResponse.error();
    const { user } = renderCreateWithAI();
    await draftWith(user, "leaf-01");
    await screen.findByText(/the plan may have been made/);
    delete service.answers.list;
    await pass(35_000);
    const notice = noticeOf(/^Draft of/);
    expect(notice).toHaveTextContent(/The list holds a plan that may be the one it made, but this page cannot be certain/);
    expect(notice).toHaveTextContent(/This page keeps reading the list/);
    expect(notice).toHaveTextContent(`Open the plan of 1 device from Leaf switch, made on ${new Date(old.created_at).toLocaleString()}.`);

    await user.click(screen.getByRole("link", { name: "Open the plan of 1 device from Leaf switch" }));
    await waitFor(() => expect(screen.getByRole("heading", { name: /Plan of 1 device/ })).toHaveFocus());
    expect(service.bodiesOf("confirm")).toEqual([]);
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    // Looking at it settles nothing: the one that was paid for is still looked for.
    service.stored.set(PLAN_C, plan({ id: PLAN_C, rows: [row(1), row(2), row(3)], created_at: "2030-01-01T11:00:00Z" }));
    await pass(35_000);
    expect(noticeOf(/^Draft of/)).toHaveTextContent(/The list holds 2 plans that may be the one it made, newest first/);
    expect(screen.getAllByRole("link", { name: /^Open the plan of/ }).map((link) => link.textContent)).toEqual([
      "Open the plan of 3 devices from Leaf switch",
      "Open the plan of 1 device from Leaf switch",
    ]);
  });

  it("is told on the plan it was asked from too, where the page does not say that it reads", async () => {
    const service = fakeService(plan(), plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1)] }));
    service.answers.list = service.answers.refine = () => HttpResponse.error();
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await screen.findByLabelText("What should change"), "one spine");
    await user.click(button("Refine plan"));
    await screen.findByText(/may still be made/);
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    delete service.answers.list;
    await pass(35_000);
    await user.click(screen.getByRole("link", { name: "2 devices from Leaf switch" }));
    expect(await screen.findByText(/^Refinement of/)).toHaveTextContent(/may be the one it made/);
    expect(screen.getByText(/^Refinement of/)).not.toHaveTextContent(/keeps reading/);
  });

  it("a request that was refused made no plan, so one after it is the lost one's", async () => {
    const service = fakeService(plan());
    const { user } = renderCreateWithAI(PLAN_A);
    service.answers.refine = coded(409, "x", "The service says no.");
    await user.type(await screen.findByLabelText("What should change"), "one spine");
    await user.click(button("Refine plan"));
    await screen.findByText("The service says no.");
    service.answers.refine = () => HttpResponse.error();
    await user.click(button("Refine plan"));
    await screen.findByText(/may still be made/);
    service.stored.set(PLAN_C, plan({ id: PLAN_C, from_plan_id: PLAN_A, rows: [row(1)] }));
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await pass(5_000);
    expect(screen.getByText(/^Refinement of/)).toHaveTextContent(MEANWHILE);
  });
});

describe("Create with AI: the list is read just before a request for a new plan (AI-PLAN-25)", MINUTES_PASS, () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });
  const routes = (service: FakeService) => service.sent.map((request) => request.route);

  it("while it is, the button is held, a second click sends nothing, and nothing can be confirmed", async () => {
    const service = fakeService(plan({ rows: [row(1, { waits_for: [] })] }));
    let arrive: () => void = () => undefined;
    service.answers.list = async () => {
      await new Promise<void>((resolve) => (arrive = resolve));
      return HttpResponse.error();
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await screen.findByLabelText("What should change"), "one spine");
    await waitFor(() => expect(button("Create 1 device")).toBeEnabled());
    await user.dblClick(button("Refine plan"));
    await waitFor(() => expect(routes(service)).toContain("list"));
    expect(button("Refining...")).toBeDisabled();
    expect(button("Create 1 device")).toBeDisabled();
    expect(routes(service)).not.toContain("refine");
    arrive();
    await screen.findByText(/^Made from the plan of/);
    expect(routes(service).filter((route) => route === "refine" || route === "confirm")).toEqual(["refine"]);
    expect(routes(service).indexOf("list")).toBeLessThan(routes(service).indexOf("refine"));
  });

  it("a read that is not answered holds the request up for ten seconds, and then it is sent", async () => {
    const service = fakeService();
    const { user } = renderCreateWithAI();
    await screen.findByText("No plans yet");
    service.answers.list = () => new Promise<Response>(() => undefined);
    await draftWith(user, "leaf-01");
    await pass(8_000);
    expect(button("Drafting...")).toBeDisabled();
    expect(routes(service)).not.toContain("draft");
    await pass(4_000);
    expect(await screen.findByRole("heading", { name: /Plan of 2 devices/ })).toBeVisible();
    expect(routes(service).filter((route) => route === "draft")).toHaveLength(1);
  });
});

describe("Create with AI: the focus when the end of a lost request arrives (AI-PLAN-24)", MINUTES_PASS, () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  async function loseDraft() {
    const service = fakeService();
    let lose: () => void = () => undefined;
    service.answers.draft = async () => {
      await new Promise<void>((resolve) => (lose = resolve));
      return HttpResponse.error();
    };
    const { user } = renderCreateWithAI();
    await draftWith(user, "leaf-01");
    await waitFor(() => expect(service.bodiesOf("draft")).toHaveLength(1));
    // Chromium takes the focus from a button that goes off; jsdom leaves it there.
    act(() => (document.activeElement as HTMLElement).blur());
    lose();
    await screen.findByText(/the plan may have been made/);
    await waitFor(() => expect(noticeOf(/^Draft of/)).toHaveFocus());
    return { service, user };
  }

  it("stays on the notice, which then says that a plan was made", async () => {
    const { service } = await loseDraft();
    service.stored.set(PLAN_B, plan({ id: PLAN_B, rows: [row(1)] }));
    await pass(5_000);
    expect(noticeOf(MEANWHILE)).toHaveFocus();
  });

  it("is not taken from a control the person went on to", async () => {
    const { service, user } = await loseDraft();
    await user.click(screen.getByLabelText("Devices"));
    service.stored.set(PLAN_B, plan({ id: PLAN_B, rows: [row(1)] }));
    await pass(5_000);
    expect(screen.getByText(MEANWHILE)).toBeVisible();
    expect(screen.getByLabelText("Devices")).toHaveFocus();
  });

  it("stays on the link of a plan that may be it when another shows beside it", async () => {
    const service = fakeService(plan({ id: PLAN_B, rows: [row(1)], created_at: "2030-01-01T10:00:00Z" }));
    service.answers.list = service.answers.draft = () => HttpResponse.error();
    const { user } = renderCreateWithAI();
    await draftWith(user, "leaf-01");
    await screen.findByText(/the plan may have been made/);
    delete service.answers.list;
    await pass(35_000);
    act(() => screen.getByRole("link", { name: /^Open the plan of 1 device/ }).focus());
    service.stored.set(PLAN_C, plan({ id: PLAN_C, created_at: "2030-01-01T11:00:00Z" }));
    await pass(35_000);
    expect(screen.getByRole("link", { name: /^Open the plan of 2 devices/ })).toBeVisible();
    expect(screen.getByRole("link", { name: /^Open the plan of 1 device/ })).toHaveFocus();
  });

  async function loseConfirm() {
    const service = fakeService(plan());
    let lose: () => void = () => undefined;
    service.answers.confirm = async () => {
      await new Promise<void>((resolve) => (lose = resolve));
      return HttpResponse.error();
    };
    const { user } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    await waitFor(() => expect(service.bodiesOf("confirm")).toHaveLength(1));
    act(() => (document.activeElement as HTMLElement).blur());
    lose();
    await waitFor(() => expect(noticeOf(/This page keeps reading the plan/)).toHaveFocus());
    return { service, user };
  }

  const isWritten = () => plan({ state: "confirmed", confirmed_by: "alice", confirmed_at: new Date().toISOString() });
  it.each([["is being written", isWritten], ["is done", done]] as const)("goes to the heading above the results when a plan whose confirm was lost %s", async (_what, now) => {
    const { service } = await loseConfirm();
    service.stored.set(PLAN_A, now());
    await pass(5_000);
    expect(screen.queryByText(/This page keeps reading the plan/)).toBeNull();
    expect(screen.getByRole("heading", { name: /Plan of 2 devices/ })).toHaveFocus();
  });

  it("is not taken from a control when the plan is done", async () => {
    const { service } = await loseConfirm();
    act(() => screen.getByRole("link", { name: "Back to all plans" }).focus());
    service.stored.set(PLAN_A, done());
    await pass(5_000);
    expect(screen.getByText("2 created.")).toBeVisible();
    expect(screen.getByRole("link", { name: "Back to all plans" })).toHaveFocus();
  });
});

describe("Create with AI: a followed plan that is gone (AI-PLAN-25)", MINUTES_PASS, () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });
  async function loseConfirm() {
    const service = fakeService(plan());
    service.answers.confirm = () => HttpResponse.error();
    const { user, client } = renderCreateWithAI(PLAN_A);
    await user.type(await passwordBox(), "typed");
    await user.click(button("Create 2 devices"));
    await screen.findByText(/This page keeps reading the plan/);
    return { service, user, client };
  }

  it("is read no more, the page says that it is gone, and offers nothing to confirm", async () => {
    const { service } = await loseConfirm();
    service.stored.delete(PLAN_A);
    await pass(5_000);
    expect(await screen.findByText(PLAN_GONE_TEXT)).toBeVisible();
    expect(screen.queryByText(/keeps reading|tries again by itself|Could not refresh/)).toBeNull();
    expect(screen.queryByRole("button", { name: /Create \d/ })).toBeNull();
    const reads = service.bodiesOf("read").length;
    await pass(70_000);
    expect(service.bodiesOf("read")).toHaveLength(reads);
  });

  it("is read no more either when it is opened again and nothing of it is held", async () => {
    const { service, user, client } = await loseConfirm();
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    const link = await screen.findByRole("link", { name: "2 devices from Leaf switch" });
    client.removeQueries({ queryKey: devicePlanKey(PLAN_A) });
    service.stored.delete(PLAN_A);
    await user.click(link);
    expect(await screen.findByText(/There is no such plan\./)).toBeVisible();
    expect(screen.queryByText(/tries again by itself/)).toBeNull();
    const reads = service.bodiesOf("read").length;
    await pass(70_000);
    expect(service.bodiesOf("read")).toHaveLength(reads);
  });

  it("a 404 of the gateway is no word of the plan: it is still shown, and read on", async () => {
    const { service } = await loseConfirm();
    service.answers.read = () => new HttpResponse("404 page not found", { status: 404 });
    await pass(9_000);
    expect(screen.queryByText(PLAN_GONE_TEXT)).toBeNull();
    expect(screen.getByText(/tries again by itself/)).toBeVisible();
    delete service.answers.read;
    service.stored.set(PLAN_A, done());
    await pass(31_000);
    expect(screen.getByText("2 created.")).toBeVisible();
  });
});

describe("Create with AI: the page was left and opened again while a request was out (AI-PLAN-25)", MINUTES_PASS, () => {
  beforeEach(() => {
    localStorage.clear();
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  const ASKED = { draft: "Draft plan", refine: "Refine plan", again: "Plan the rest again" } as const;
  const WAYS = ["the menu", "the browser's Back and Forward", "a switch of the feature"] as const;
  const states = WAYS.flatMap((way) => (["draft", "refine", "again"] as const).map((route) => ({ way, route })));

  it.each(states)("by $way: the plan of the first $route is not said to be made for the second, whose answer was lost", async ({ way, route }) => {
    const before = plan(route === "again" ? { rows: [row(1, { result: "refused", reason: "x" })] } : {});
    const service = fakeService(...(route === "draft" ? [] : [before]));
    const { client, unmount } = renderCreateWithAI(); // Signs in.
    unmount();
    const address = `/admin/create-with-ai${route === "draft" ? "" : `?plan=${PLAN_A}`}`;
    const Browser = () => {
      const go = useNavigate();
      return (
        <>
          <button onClick={() => void go(-1)}>Back</button>
          <button onClick={() => void go(1)}>Forward</button>
          <button onClick={() => void go("/elsewhere")}>Reservations</button>
          <button onClick={() => void go(address)}>Create with AI</button>
        </>
      );
    };
    render(
      <QueryClientProvider client={client}>
        <MemoryDataRouter initialEntries={["/elsewhere", address]} initialIndex={1}>
          <Routes>
            <Route path="/elsewhere" element={<p>elsewhere page</p>} />
            <Route path="/admin/create-with-ai" element={<CreateWithAIPage />} />
          </Routes>
          <Browser />
        </MemoryDataRouter>
      </QueryClientProvider>,
    );
    const user = userEvent.setup();
    const ask = async () => {
      if (route === "draft") return draftWith(user, "leaf-01");
      if (route === "refine") await user.type(await screen.findByLabelText("What should change"), "one spine");
      await user.click(await screen.findByRole("button", { name: ASKED[route] }));
    };

    let answer = (_plan: Response) => {};
    service.answers[route] = () => new Promise<Response>((resolve) => (answer = resolve));
    await ask();
    await pass(1_000);
    expect(service.bodiesOf(route)).toHaveLength(1);

    if (way === "a switch of the feature") {
      act(() => client.setQueryData(["ai", "status"], { enabled: true, admin_assistant: false }));
      expect(await screen.findByText(/The AI assistant for administrators is off/)).toBeVisible();
      act(() => client.setQueryData(["ai", "status"], service.status));
    } else {
      await user.click(button(way === "the menu" ? "Reservations" : "Back"));
      expect(await screen.findByText("elsewhere page")).toBeVisible();
      await user.click(button(way === "the menu" ? "Create with AI" : "Forward"));
    }

    service.answers[route] = () => HttpResponse.error();
    await ask();
    await screen.findByText(/^(Draft|Refinement|Plan of the rest) of/);
    expect(service.bodiesOf(route)).toHaveLength(2);
    const source = route === "draft" ? null : PLAN_A;
    const first = plan({ id: PLAN_B, from_plan_id: source, rows: [row(1)], created_at: "2030-01-03T00:00:00Z" });
    service.stored.set(PLAN_B, first);
    act(() => answer(HttpResponse.json(first, { status: 201 })));
    if (route !== "draft") await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await pass(9_000);
    expect(screen.queryByText(MEANWHILE)).toBeNull();
    expect(noticeOf(/^(Draft|Refinement|Plan of the rest) of/)).toHaveTextContent(/The list holds a plan that may be the one it made, but this page cannot be certain/);

    // The second one's is still looked for, and shown beside it.
    service.stored.set(PLAN_C, plan({ id: PLAN_C, from_plan_id: source, rows: [row(1), row(2), row(3)], created_at: "2030-01-03T01:00:00Z" }));
    await pass(9_000);
    expect(screen.getAllByRole("link", { name: /^Open the plan of/ }).map((link) => link.textContent)).toEqual([
      "Open the plan of 3 devices from Leaf switch",
      "Open the plan of 1 device from Leaf switch",
    ]);
  });

  it("a plan opened and left again is the same opening: the first one's plan is not taken for the second's", async () => {
    const service = fakeService(plan());
    const { user } = renderCreateWithAI(PLAN_A);
    let answer = (_plan: Response) => {};
    service.answers.refine = () => new Promise<Response>((resolve) => (answer = resolve));
    await user.type(await screen.findByLabelText("What should change"), "one spine");
    await user.click(button("Refine plan"));
    await pass(1_000);
    await user.click(screen.getByRole("link", { name: "Back to all plans" }));
    await user.click(await screen.findByRole("link", { name: "2 devices from Leaf switch" }));
    service.answers.refine = () => HttpResponse.error();
    await refineAndLose(user);
    const first = plan({ id: PLAN_B, from_plan_id: PLAN_A, rows: [row(1)], created_at: "2030-01-03T00:00:00Z" });
    service.stored.set(PLAN_B, first);
    await pass(5_000);
    expect(noticeOf(/^Refinement of/)).toHaveTextContent(/may be the one it made/);
    act(() => answer(HttpResponse.json(first, { status: 201 })));
    await pass(5_000);
    expect(noticeOf(/^Refinement of/)).toHaveTextContent(/may still be made/);
    expect(screen.queryByText(MEANWHILE)).toBeNull();
  });
});
