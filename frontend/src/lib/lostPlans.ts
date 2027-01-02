import type { DevicePlanPage, DevicePlanSummary } from "@/types/devicePlan.types";

/**
 * Which plan a request of the Create with AI page made whose answer was lost (AI-PLAN-25).
 * The service writes on no plan which request made it, so the page works it out from what it
 * read itself, and says so where that leaves a doubt.
 */

/**
 * What the person asked for: a draft of devices, a refinement of a plan, a plan of the rest of
 * one, or a plan of a new template alone.
 */
export type NewPlanKind = "draft" | "refinement" | "rest" | "template";

/** A request of this page for a new plan, from just before it is sent until its end is known. */
export interface PlanRequest {
  id: number;
  kind: NewPlanKind;
  /** The plan it was asked from, or on whose new template; null for any other draft and for a template. */
  from: string | null;
  /** Every plan the page had read or was answered by then, or that another request made. */
  known: ReadonlySet<string>;
  /**
   * How far back the list was read just before it was sent (`listReadBackTo`): a plan made
   * after this instant, of the service's clock, that is not in `known` was made since. Null
   * when that read failed, so a plan the page does not know may be an older one, or when a
   * request sent before the page was left and opened again may still make one from the same plan.
   */
  readBackTo: number | null;
  /** When its answer was lost, by the browser's clock; null while it is out. */
  lostAt: number | null;
  /** The plan, once it is certain. */
  found: DevicePlanSummary | null;
}

/** The requests with no known end, and every plan the page read in the list since the first. */
export interface PlanLedger {
  requests: readonly PlanRequest[];
  read: ReadonlyMap<string, DevicePlanSummary>;
}

export const EMPTY_LEDGER: PlanLedger = { requests: [], read: new Map() };

/** A request whose answer was lost, and the plans that may be the one it made, newest first. */
export interface LostPlan extends PlanRequest {
  lostAt: number;
  candidates: readonly DevicePlanSummary[];
}

const madeAt = (plan: DevicePlanSummary) => Date.parse(plan.created_at);

/**
 * How far back a page of the list from its newest plan on shows every plan there is: for
 * ever when it holds them all, else to its oldest one, since older ones are on later pages.
 */
export const listReadBackTo = ({ items, total }: DevicePlanPage): number =>
  items.length >= total ? -Infinity : Math.min(...items.map(madeAt));

/** The ledger with the plans of a read of the list in it; itself when they all were. */
export function withRead(ledger: PlanLedger, items: readonly DevicePlanSummary[]): PlanLedger {
  const unread = items.filter((item) => !ledger.read.has(item.id));
  if (unread.length === 0) return ledger;
  return { ...ledger, read: new Map([...ledger.read, ...unread.map((item) => [item.id, item] as const)]) };
}

/** Of the plans made from none, those of a new template are made by another request than those of devices. */
const isKindOf = ({ kind, from }: PlanRequest, plan: DevicePlanSummary) =>
  from !== null || (kind === "template") === (plan.creates_template === true);

/** The plans that may be the one `request` made: the person's own, from the same plan, not known before, and not found to be another's. */
function candidatesOf(request: PlanRequest, { requests, read }: PlanLedger): DevicePlanSummary[] {
  const taken = new Set(requests.map((each) => each.found?.id));
  return [...read.values()]
    .filter((plan) => plan.mine && plan.from_plan_id === request.from && isKindOf(request, plan) && !request.known.has(plan.id) && !taken.has(plan.id))
    .sort((a, b) => madeAt(b) - madeAt(a));
}

/**
 * The ledger with the plan of each lost request that has become certain: the only one that may
 * be its plan, made after the list was read for that request, and that no other request whose
 * end is not known may have made, one still out included. Itself when none has.
 *
 * What stays possible is a plan the person made elsewhere, in another tab, from the same plan
 * between that read and this one. The page says that a plan was made meanwhile, which is true
 * of that one too.
 */
export function withFoundPlans(ledger: PlanLedger): PlanLedger {
  const open = ledger.requests.filter((each) => each.found === null).map((request) => ({ request, plans: candidatesOf(request, ledger) }));
  const isAnothers = (plan: DevicePlanSummary, mine: PlanRequest) =>
    open.some(({ request, plans }) => request !== mine && plans.some((each) => each.id === plan.id));
  const found = new Map<number, DevicePlanSummary>();
  for (const { request, plans } of open) {
    const [plan] = plans;
    if (request.lostAt === null || request.readBackTo === null || plans.length !== 1) continue;
    if (madeAt(plan) > request.readBackTo && !isAnothers(plan, request)) found.set(request.id, plan);
  }
  if (found.size === 0) return ledger;
  return { ...ledger, requests: ledger.requests.map((each) => ({ ...each, found: found.get(each.id) ?? each.found })) };
}

/** What there is to tell of the requests whose answer was lost, in the order they were sent. */
export const lostPlans = (ledger: PlanLedger): LostPlan[] =>
  ledger.requests.flatMap((request) =>
    request.lostAt === null
      ? []
      : [{ ...request, lostAt: request.lostAt, candidates: request.found === null ? candidatesOf(request, ledger) : [] }],
  );

// --- What the page says of them ---------------------------------------------------------

export const LOST_PLAN_KINDS: Record<NewPlanKind, string> = {
  draft: "Draft",
  refinement: "Refinement",
  rest: "Plan of the rest",
  template: "Plan of a new template",
};

/** After `NEW_PLAN_LOST_TEXT` where the list is on screen. */
export const LOST_PLAN_READING_TEXT = "This page keeps reading the list, and says so here when the plan is in it.";

/** In place of both once reads of the list have shown no plan for `STATUS_POLL_STALE_THRESHOLD_MS`. */
export const LOST_PLAN_LATE_TEXT =
  "No usable answer came back, and no plan of it was in the list 15 minutes later, so it was probably not made. This page still reads the list now and then.";

export const LOST_PLAN_FOUND_TEXT = "No usable answer came back, but a plan was made meanwhile.";

/** Of the plans that may be the one: made by the request, or by another, or before it. */
export const lostPlanUnsureText = (count: number) =>
  count === 1
    ? "No usable answer came back. The list holds a plan that may be the one it made, but this page cannot be certain: compare its time and its devices."
    : `No usable answer came back. The list holds ${count} plans that may be the one it made, newest first, but this page cannot tell which: compare their times and devices.`;

/** After `lostPlanUnsureText` where the list is on screen. */
export const LOST_PLAN_STILL_READING_TEXT = "This page keeps reading the list, and shows here every other plan that may be it.";
