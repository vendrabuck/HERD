import { act, screen } from "@testing-library/react";
import { HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { devicePlanKey } from "@/api/devicePlans";
import { PLAN_GONE_TEXT } from "@/lib/devicePlans";
import { button, done, fakeService, passwordBox, plan, PLAN_A, renderCreateWithAI } from "../fixtures/devicePlans";

const realTimeout = globalThis.setTimeout;
/** Lets `ms` pass on the page's clock, second by second, with time for each answer to arrive. */
const pass = (ms: number) =>
  act(async () => {
    for (let left = ms; left > 0; left -= 1000) {
      await vi.advanceTimersByTimeAsync(Math.min(left, 1000));
      await new Promise((resolve) => realTimeout(resolve, 8));
    }
  });

const MINUTES_PASS = { timeout: 20_000 };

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
