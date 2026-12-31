import type { ReactNode } from "react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { act, cleanup, render, renderHook, screen, within } from "@testing-library/react";
import { HttpResponse } from "msw";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { DEVICE_PLANS_KEY, devicePlanKey, EARLIER_PLANS_KEY } from "@/api/devicePlans";
import { LostPlans } from "@/components/admin/device-plans/LostAnswers";
import { useLostAnswers, type LostAnswers } from "@/hooks/useLostAnswers";
import { usePlansRead } from "@/hooks/usePlansRead";
import { createQueryClient } from "@/lib/createQueryClient";
import type { NewPlanKind } from "@/lib/lostPlans";
import type { DevicePlan } from "@/types/devicePlan.types";
import { fakeService, plan, type FakeService } from "../fixtures/devicePlans";

const inClient = (client: QueryClient) => ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={client}>{children}</QueryClientProvider>
);
const page = (...items: DevicePlan[]) => ({ items, total: 21, skip: 0, limit: 20 });

describe("which plans the page has read (AI-PLAN-25)", () => {
  it("the page knows every plan it has read, in any page of the list or alone (AI-PLAN-25)", () => {
    const client = createQueryClient();
    client.setQueryData([...DEVICE_PLANS_KEY, "list", 0, 20], page(plan({ id: "listed" })));
    client.setQueryData([...DEVICE_PLANS_KEY, "list", 20, 20], page(plan({ id: "on page two" })));
    client.setQueryData(devicePlanKey("opened"), plan({ id: "opened" }));
    client.setQueryData([...EARLIER_PLANS_KEY, "opened"], { plans: [plan({ id: "before it" })], isWhole: true });
    client.setQueryData(["ai", "status"], { id: "no plan" });
    const { result } = renderHook(() => usePlansRead(), { wrapper: inClient(client) });
    expect([...result.current()].sort()).toEqual(["before it", "listed", "on page two", "opened"]);
  });

  it("and keeps each when the cache has another read in its place, or none", () => {
    const client = createQueryClient();
    const { result } = renderHook(() => usePlansRead(), { wrapper: inClient(client) });
    const early = result.current();
    act(() => {
      client.setQueryData([...DEVICE_PLANS_KEY, "list", 0, 20], page(plan({ id: "first" })));
      client.setQueryData([...DEVICE_PLANS_KEY, "list", 0, 20], page(plan({ id: "second" })));
      client.setQueryData(devicePlanKey("opened"), plan({ id: "opened" }));
      client.clear();
    });
    expect([...result.current()].sort()).toEqual(["first", "opened", "second"]);
    // What was known before a request is not changed by what is read after it.
    expect([...early]).toEqual([]);
  });
});

const realTimeout = globalThis.setTimeout;
/** Lets `ms` pass on the page's clock, one wait between two reads at a time, with time for each answer to arrive. */
const pass = (ms: number) =>
  act(async () => {
    for (let left = ms; left > 0; left -= 4_000) {
      await vi.advanceTimersByTimeAsync(Math.min(left, 4_000));
      await new Promise((resolve) => realTimeout(resolve, 3));
    }
  });

/** The page's notices and its requests, with no screen around them. */
function followed(client = createQueryClient({ defaultOptions: { queries: { retry: false } } })) {
  const held: { lost?: LostAnswers } = {};
  function Page() {
    const lost = useLostAnswers(null);
    held.lost = lost;
    return <LostPlans lost={lost.plans} reading={lost.reading} />;
  }
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <Page />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  const lost = () => held.lost as LostAnswers;
  return {
    client,
    lost,
    ask: (kind: NewPlanKind, from: string | null) => act(() => lost().planAsked(kind, from)),
    lose: (id: number) => act(() => lost().planLost(id)),
    end: (id: number, made: string | null) => act(() => lost().planEnded(id, made)),
  };
}

/** What each notice says, in order: that a plan was made, which may be it, or neither. */
const said = () =>
  screen.queryAllByText(/^(Draft|Refinement|Plan of the rest) of /).map((text) => {
    const notice = text.closest("[tabindex='-1']") as HTMLElement;
    const ids = within(notice).queryAllByRole("link").map((link) => new URL((link as HTMLAnchorElement).href).searchParams.get("plan"));
    const words = text.textContent ?? "";
    const isFound = /a plan was made meanwhile/.test(words);
    const isUnsure = /may be the one it made/.test(words);
    const isLate = /probably not made/.test(words);
    expect([isFound, isUnsure, isLate, /may still be made/.test(words)].filter(Boolean)).toHaveLength(1);
    expect(/keeps reading the list|still reads the list/.test(words)).toBe(!isFound);
    return `${isFound ? "made" : isUnsure ? "may be" : isLate ? "probably not" : "waiting"}${ids.map((id) => ` ${id}`).join("")}`;
  });

const minute = (n: number) => new Date(Date.UTC(2030, 0, 1, 0, n)).toISOString();
const from = { draft: null, refinement: "p", rest: "p" } as const;
const fails = () => HttpResponse.error();
const store = (service: FakeService, id: string, source: string | null, at: number, over: Partial<DevicePlan> = {}) =>
  service.stored.set(id, plan({ id, from_plan_id: source, created_at: minute(at), ...over }));

const KINDS = ["draft", "refinement", "rest"] as const;
/** What the page had read of the plans before, and whether it can read the list just before it asks. */
const BEFORE = ["the list on screen", "nothing yet, opened at a plan", "the list, and the cache dropped it"] as const;
const LISTS = ["read", "failed"] as const;
const LOST = ["one", "two from one plan", "two from different plans"] as const;
const HOLDS = ["none", "one", "two", "one of another tab"] as const;

describe("which plan the page says a lost request made (AI-PLAN-25)", { timeout: 20_000 }, () => {
  beforeEach(() => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  /**
   * Every state: an older plan "old" of the same source is always there, which no request made.
   * A plan "tab" is one the person made from the same source in another tab after the list was
   * read: nothing the page can read tells it from the request's.
   */
  const states = KINDS.flatMap((kind) =>
    BEFORE.flatMap((before) => LISTS.flatMap((list) => LOST.flatMap((lost) => HOLDS.map((holds) => ({ kind, before, list, lost, holds }))))),
  );
  it.each(states)("$kind; read before: $before; list just before: $list; lost: $lost; then made: $holds", async ({ kind, before, list, lost, holds }) => {
    const source = from[kind];
    const service = fakeService(plan({ id: "old", from_plan_id: source, created_at: minute(1) }));
    const { client, ask, lose } = followed();
    const isOldKnown = before !== "nothing yet, opened at a plan" || list === "read";
    if (before !== "nothing yet, opened at a plan") act(() => void client.setQueryData([...DEVICE_PLANS_KEY, "list", 0, 20], page(...service.stored.values())));
    if (before === "the list, and the cache dropped it") act(() => client.clear());
    if (list === "failed") service.answers.list = fails;

    const second = lost === "two from different plans" ? "other" : source;
    const requests = [await ask(kind, source), ...(lost === "one" ? [] : [await ask(second === "other" ? "refinement" : kind, second)])];
    requests.forEach(lose);
    await pass(1_000);
    delete service.answers.list;
    const made = { none: [], one: ["x"], two: ["x", "y"], "one of another tab": ["tab"] }[holds];
    made.forEach((id, index) => store(service, id, source, 10 + index));
    // The wait after a failed read is 30 seconds at most.
    await pass(list === "failed" ? 32_000 : 8_000);

    // What may be the plan of a request from this source, newest first.
    const may = [...[...made].reverse(), ...(isOldKnown ? [] : ["old"])];
    const isAlone = lost !== "two from one plan";
    const end = may.length === 0 ? "waiting" : may.length === 1 && list === "read" && isAlone ? `made ${may[0]}` : `may be ${may.join(" ")}`;
    const others = lost === "one" ? [] : [isAlone ? "waiting" : end];
    expect(said()).toEqual([end, ...others]);

    // Long after: only a request with no plan that may be its own was probably not made.
    vi.setSystemTime(Date.now() + 16 * 60_000);
    await pass(31_000);
    expect(said()).toEqual([end, ...others].map((each) => (each === "waiting" ? "probably not" : each)));
    // And it is still looked for, unless every end is known.
    const reads = service.bodiesOf("list").length;
    await pass(62_000);
    expect(service.bodiesOf("list").length > reads).toBe([end, ...others].some((each) => !each.startsWith("made")));
  });

  it("a plan that was there before the second request was sent is the first one's, and the next is the second's", async () => {
    const service = fakeService();
    const { ask, lose } = followed();
    lose(await ask("draft", null));
    await pass(1_000);
    store(service, "x", null, 1);
    lose(await ask("draft", null));
    // The next read by itself is seconds away: this is known from the one before the request.
    expect(said()).toEqual(["made x", "waiting"]);
    store(service, "y", null, 2);
    await pass(5_000);
    expect(said()).toEqual(["made x", "made y"]);
  });

  it("while another request from the same plan is out, a new plan may be that one's, and its end decides", async () => {
    for (const [its, then] of [["x", "waiting"], ["y", "made x"], [null, "made x"]] as const) {
      const service = fakeService();
      const { ask, lose, end } = followed();
      const out = await ask("refinement", "p");
      lose(await ask("refinement", "p"));
      store(service, "x", "p", 1);
      await pass(5_000);
      expect(said()).toEqual(["may be x"]);
      end(out, its);
      expect(said()).toEqual([then]);
      cleanup();
    }
  });

  it("two plans that came at once, for one request, are both shown and neither is picked", async () => {
    const service = fakeService();
    const { ask, lose } = followed();
    lose(await ask("refinement", "p"));
    store(service, "x", "p", 1);
    store(service, "tab", "p", 2);
    await pass(5_000);
    expect(said()).toEqual(["may be tab x"]);
  });

  it("a plan older than what the list showed then may have been on a later page of it", async () => {
    for (const [at, end] of [[4, "may be x"], [5, "may be x"], [6, "made x"]] as const) {
      const service = fakeService();
      service.answers.list = () => HttpResponse.json(page(plan({ id: "a", created_at: minute(9) }), plan({ id: "b", created_at: minute(5) })));
      const { ask, lose } = followed();
      lose(await ask("draft", null));
      service.answers.list = () => HttpResponse.json(page(plan({ id: "a", created_at: minute(9) }), plan({ id: "x", created_at: minute(at) })));
      await pass(5_000);
      expect(said()).toEqual([end]);
      cleanup();
    }
  });

  it.each([["years behind", "2020-01-01T00:00:00Z"], ["years ahead", "2090-01-01T00:00:00Z"]])(
    "a browser whose clock is %s of the service's says the same",
    async (_what, now) => {
      vi.setSystemTime(new Date(now));
      const service = fakeService(plan({ id: "old", created_at: minute(1) }));
      const { ask, lose } = followed();
      lose(await ask("draft", null));
      await pass(5_000);
      expect(said()).toEqual(["waiting"]);
      store(service, "x", null, 2);
      await pass(5_000);
      expect(said()).toEqual(["made x"]);
    },
  );

  it("a request sent before the page was left and opened again may have made the plan, unless it had ended before the next was sent", async () => {
    // After the second was sent it is answered with "x", is lost, or is still out; or it was refused before.
    for (const [its, then] of [["answered", "may be x"], ["lost", "may be x"], ["out", "may be x"], ["refused before", "made x"]] as const) {
      const service = fakeService();
      const first = followed();
      const sent = await first.ask("draft", null);
      const other = await first.ask("refinement", "p");
      cleanup();
      if (its === "refused before") first.end(sent, null);
      const { ask, lose } = followed(first.client);
      lose(await ask("draft", null));
      store(service, "x", null, 1);
      if (its === "answered") first.end(sent, "x");
      if (its === "lost") first.lose(sent);
      first.end(other, null);
      await pass(5_000);
      expect(said()).toEqual([then]);
      cleanup();
    }
  });

  /** A request that was out when the page was left, then one lost after it was opened again, each with the plan it was asked from. */
  const EARLIER = [["draft", null], ["refinement", "p"], ["rest", "p"], ["refinement", "q"]] as const;
  const afterEarlier = EARLIER.flatMap(([kind, source]) => KINDS.map((next) => ({ kind, source, next })));
  it.each(afterEarlier)("after a $kind of $source that was out when the page was left, a lost $next is certain only when it was asked from another plan", async ({ kind, source, next }) => {
    const service = fakeService();
    const first = followed();
    await first.ask(kind, source);
    cleanup();
    const { ask, lose } = followed(first.client);
    lose(await ask(next, from[next]));
    store(service, "x", from[next], 1);
    await pass(5_000);
    expect(said()).toEqual([source === from[next] ? "may be x" : "made x"]);
  });

  it("nor is it certain when that request still waited for its own read of the list, or when the page was opened in between", async () => {
    const service = fakeService();
    service.answers.list = () => new Promise<Response>(() => undefined);
    const first = followed();
    void first.lost().planAsked("draft", null);
    cleanup();
    delete service.answers.list;
    followed(first.client);
    cleanup();
    const { ask, lose } = followed(first.client);
    lose(await ask("draft", null));
    store(service, "x", null, 1);
    await pass(5_000);
    expect(said()).toEqual(["may be x"]);
  });

  it("one that was answered while the list was read for the next leaves no doubt", async () => {
    const service = fakeService();
    const first = followed();
    const sent = await first.ask("draft", null);
    cleanup();
    let answer = (_list: Response) => {};
    service.answers.list = () => new Promise<Response>((resolve) => (answer = resolve));
    const { lost, lose, client } = followed(first.client);
    let next = 0;
    void lost().planAsked("draft", null).then((id) => (next = id));
    await pass(1_000);
    store(service, "x", null, 1);
    client.setQueryData(devicePlanKey("x"), service.stored.get("x"));
    first.end(sent, "x");
    answer(HttpResponse.json({ items: [], total: 0, skip: 0, limit: 20 }));
    delete service.answers.list;
    await pass(1_000);
    lose(next);
    await pass(5_000);
    expect(said()).toEqual(["waiting"]);
    store(service, "y", null, 2);
    await pass(5_000);
    expect(said()).toEqual(["made y"]);
  });

  it("one that was lost leaves the doubt after its own plan was found too", async () => {
    const service = fakeService();
    const first = followed();
    first.lose(await first.ask("draft", null));
    store(service, "x", null, 1);
    await pass(5_000);
    expect(said()).toEqual(["made x"]);
    cleanup();
    const { ask, lose } = followed(first.client);
    lose(await ask("draft", null));
    await pass(5_000);
    expect(said()).toEqual(["waiting"]);
    store(service, "y", null, 2);
    await pass(5_000);
    expect(said()).toEqual(["may be y"]);
  });

  it("a plan that the read before an earlier request held, and that is deleted since, is not a new one", async () => {
    const service = fakeService(plan({ id: "old", from_plan_id: "p", created_at: minute(1) }));
    const { ask, lose, end } = followed();
    end(await ask("rest", "p"), null);
    service.stored.delete("old");
    lose(await ask("rest", "p"));
    await pass(5_000);
    expect(said()).toEqual(["waiting"]);
  });

  it("another person's plan, and one from another plan, is never it", async () => {
    const service = fakeService();
    const { ask, lose } = followed();
    lose(await ask("refinement", "p"));
    store(service, "x", "p", 1, { mine: false });
    store(service, "y", "q", 2);
    store(service, "z", null, 3);
    await pass(5_000);
    expect(said()).toEqual(["waiting"]);
  });

  it("a request lost now is looked for every few seconds, however long another has been", async () => {
    const service = fakeService();
    const { ask, lose } = followed();
    lose(await ask("draft", null));
    vi.setSystemTime(Date.now() + 16 * 60_000);
    await pass(5_000);
    lose(await ask("refinement", "p"));
    await pass(30_000);
    const reads = service.bodiesOf("list").length;
    await pass(12_000);
    expect(service.bodiesOf("list").length - reads).toBeGreaterThanOrEqual(2);
  });

  it("the read before a request holds it up for ten seconds at most", async () => {
    const service = fakeService(plan({ id: "old" }));
    service.answers.list = () => new Promise<Response>(() => undefined);
    const { lost } = followed();
    let id: number | null = null;
    void lost().planAsked("draft", null).then((sent) => (id = sent));
    await pass(9_000);
    expect(id).toBeNull();
    await pass(2_000);
    expect(id).toBe(1);
  });
});
