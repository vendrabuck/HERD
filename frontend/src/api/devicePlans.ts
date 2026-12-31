import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { isDevicePlan, isDevicePlanPage, planInFlightSince } from "@/lib/devicePlans";
import { responseStatus } from "@/lib/errors";
import { usableAnswer } from "@/lib/removalOutcome";
import { pollUntilKnown } from "@/lib/statusPolling";
import type {
  ConfirmDevicePlanRequest,
  DevicePlan,
  DevicePlanPage,
  DraftDevicePlanRequest,
  RefineDevicePlanRequest,
} from "@/types/devicePlan.types";
import { LONG_WRITE_LIMIT_MS, MODEL_LIMIT_MS } from "./boundWrites";
import apiClient, { keepSignedInFor, withClientTimeout } from "./client";
import { useOneTimeSecretRequest } from "./oneTimeSecret";

// ai-orchestrator's plans of devices (AI-PLAN-1 to AI-PLAN-17 in docs/specs/ai-features.md).
// Every write goes through `useOneTimeSecretRequest`, which keeps neither its body nor its
// answer: a confirm's body holds the passwords the person typed, and the text of a draft or
// a refinement may hold a credential by mistake. Each reads the plans again, however it ends.

export const DEVICE_PLANS_KEY = ["ai", "device-plans"] as const;

export const devicePlanKey = (id: string) => [...DEVICE_PLANS_KEY, "one", id] as const;

const planPath = (id: string) => `/ai/admin/plans/${encodeURIComponent(id)}`;

/**
 * How long one read of the plans may take. Reading a plan can look for its devices in
 * inventory first, which the service bounds well below this. Without a bound a read that is
 * never answered would stop the reads after it, and hold the button that waits for it.
 */
const PLAN_READ_LIMIT_MS = 60_000;

/** An answer of another shape is a read that failed: what was read before stays on screen. */
async function fetchDevicePlans(skip: number, limit: number): Promise<DevicePlanPage> {
  const resp = await withClientTimeout(PLAN_READ_LIMIT_MS, (signal) =>
    apiClient.get<DevicePlanPage>("/ai/admin/plans", { params: { skip, limit }, signal }),
  );
  return usableAnswer(resp.data, (answer) => isDevicePlanPage(answer as DevicePlanPage));
}

async function fetchDevicePlan(id: string, outer?: AbortSignal): Promise<DevicePlan> {
  const resp = await withClientTimeout(
    PLAN_READ_LIMIT_MS,
    (signal) => apiClient.get<DevicePlan>(planPath(id), { signal }),
    outer,
  );
  return usableAnswer(resp.data, isDevicePlan);
}

/** How many plans the page asks the list for at once. */
export const PLANS_PAGE_SIZE = 20;

const plansQuery = (skip: number) => ({
  queryKey: [...DEVICE_PLANS_KEY, "list", skip, PLANS_PAGE_SIZE],
  queryFn: () => fetchDevicePlans(skip, PLANS_PAGE_SIZE),
  staleTime: 0,
});

/** A page of the plans, newest first. */
export function useDevicePlans(skip: number) {
  return useQuery({ ...plansQuery(skip), placeholderData: keepPreviousData });
}

/**
 * The newest plans, read again by itself until every plan of a lost request is there to find.
 * `waitingSince` is when the oldest one still looked for was lost; null reads nothing.
 */
export function useNewestPlans(waitingSince: number | null) {
  return useQuery({
    ...plansQuery(0),
    enabled: waitingSince !== null,
    refetchInterval: pollUntilKnown<DevicePlanPage>(() => waitingSince),
  });
}

/**
 * One plan, read again whenever it is opened, since reading it is what looks for its
 * devices that are not known (AI-PLAN-14), and by itself while it is being written.
 * `confirmLostAt` is when a confirm of this page got no usable answer, or null.
 */
export function useDevicePlan(id: string, confirmLostAt: number | null) {
  return useQuery({
    queryKey: devicePlanKey(id),
    queryFn: () => fetchDevicePlan(id),
    staleTime: 0,
    refetchInterval: pollUntilKnown<DevicePlan>((plan) => planInFlightSince(plan, confirmLostAt)),
  });
}

/** The plans before one, for what changed and which marks a remark took off (AI-PLAN-20). */
export interface EarlierPlans {
  /** The one it was made from first. */
  plans: DevicePlan[];
  /** Whether the last of them is the first draft; else the ones before it are not told. */
  isWhole: boolean;
}

/** How many plans back the page reads. */
export const EARLIER_PLANS_MAX = 50;

async function fetchEarlierPlans(from: string, signal: AbortSignal): Promise<EarlierPlans> {
  const plans: DevicePlan[] = [];
  let next: string | null = from;
  while (next !== null && plans.length < EARLIER_PLANS_MAX) {
    try {
      plans.push(await fetchDevicePlan(next, signal));
    } catch (err: unknown) {
      // Deleted 24 hours after it was made (AI-PLAN-16); any other failure can be tried again.
      if (plans.length > 0 && responseStatus(err) === 404) break;
      throw err;
    }
    next = plans[plans.length - 1].from_plan_id;
  }
  return { plans, isWhole: next === null };
}

/**
 * The plans `plan` came from, back to the first draft; `null` reads nothing. They are read
 * once: what a plan shows never changes (AI-PLAN-9), so no write of this page has them read again.
 */
export function useEarlierDevicePlans(from: string | null) {
  return useQuery({
    queryKey: ["ai", "device-plans-before", from ?? "none"],
    queryFn: () => withClientTimeout(PLAN_READ_LIMIT_MS, (signal) => fetchEarlierPlans(from ?? "", signal)),
    staleTime: Infinity,
    enabled: from !== null,
  });
}

/**
 * How long a draft or a refinement needs its sender's token: the model's 600 s
 * (`AI_STRUCTURED_DEADLINE_S`), then the template and the rehearsal with the same token.
 * One that ends sooner costs its tokens and makes no plan (AI-PLAN-8).
 */
export const DRAFT_NEEDS_TOKEN_MS = 735_000;

async function draftDevicePlan(body: DraftDevicePlanRequest): Promise<DevicePlan> {
  await keepSignedInFor(DRAFT_NEEDS_TOKEN_MS);
  const resp = await apiClient.post<DevicePlan>("/ai/admin/plans", body, { limitMs: MODEL_LIMIT_MS });
  return resp.data;
}

async function refineDevicePlan({ id, body }: { id: string; body: RefineDevicePlanRequest }): Promise<DevicePlan> {
  await keepSignedInFor(DRAFT_NEEDS_TOKEN_MS);
  const resp = await apiClient.post<DevicePlan>(`${planPath(id)}/refine`, body, { limitMs: MODEL_LIMIT_MS });
  return resp.data;
}

// The rehearsal alone may take 120 s, after the template and the names not known (AI-PLAN-8).
async function planDevicesAgain(id: string): Promise<DevicePlan> {
  const resp = await apiClient.post<DevicePlan>(`${planPath(id)}/again`, undefined, { limitMs: LONG_WRITE_LIMIT_MS });
  return resp.data;
}

// The import alone may take 120 s; an answer about another plan is no answer to this one.
async function confirmDevicePlan({ id, body }: { id: string; body: ConfirmDevicePlanRequest }): Promise<DevicePlan> {
  const resp = await apiClient.post<DevicePlan>(`${planPath(id)}/confirm`, body, { limitMs: LONG_WRITE_LIMIT_MS });
  return usableAnswer(resp.data, (answer) => isDevicePlan(answer) && (answer as DevicePlan).id === id);
}

export const useDraftDevicePlan = () => useOneTimeSecretRequest(draftDevicePlan, DEVICE_PLANS_KEY, isDevicePlan);
export const useRefineDevicePlan = () => useOneTimeSecretRequest(refineDevicePlan, DEVICE_PLANS_KEY, isDevicePlan);
export const usePlanDevicesAgain = () => useOneTimeSecretRequest(planDevicesAgain, DEVICE_PLANS_KEY, isDevicePlan);
export const useConfirmDevicePlan = () => useOneTimeSecretRequest(confirmDevicePlan, DEVICE_PLANS_KEY, isDevicePlan);
