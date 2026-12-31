import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { isDevicePlan, planInFlightSince } from "@/lib/devicePlans";
import { usableAnswer } from "@/lib/removalOutcome";
import { pollWhileInFlight } from "@/lib/statusPolling";
import type {
  ConfirmDevicePlanRequest,
  DevicePlan,
  DevicePlanPage,
  DraftDevicePlanRequest,
  RefineDevicePlanRequest,
} from "@/types/devicePlan.types";
import { LONG_WRITE_LIMIT_MS, MODEL_LIMIT_MS } from "./boundWrites";
import apiClient, { keepSignedInFor } from "./client";
import { useOneTimeSecretRequest } from "./oneTimeSecret";

// ai-orchestrator's plans of devices (AI-PLAN-1 to AI-PLAN-17 in docs/specs/ai-features.md).
// Every write goes through `useOneTimeSecretRequest`, which keeps neither its body nor its
// answer: a confirm's body holds the passwords the person typed, and the text of a draft or
// a refinement may hold a credential by mistake. Each reads the plans again, however it ends.

export const DEVICE_PLANS_KEY = ["ai", "device-plans"] as const;

export const devicePlanKey = (id: string) => [...DEVICE_PLANS_KEY, "one", id] as const;

const planPath = (id: string) => `/ai/admin/plans/${encodeURIComponent(id)}`;

async function fetchDevicePlans(skip: number, limit: number): Promise<DevicePlanPage> {
  const resp = await apiClient.get<DevicePlanPage>("/ai/admin/plans", { params: { skip, limit } });
  return resp.data;
}

async function fetchDevicePlan(id: string): Promise<DevicePlan> {
  const resp = await apiClient.get<DevicePlan>(planPath(id));
  return resp.data;
}

/**
 * A page of the plans. While a draft of this page is lost (`draftLostAt`) it is read again
 * every few seconds: the service may still be making that plan, minutes after the browser
 * gave up, and the person is told to look for it here before they draft again.
 */
export function useDevicePlans(skip: number, limit: number, draftLostAt: number | null) {
  return useQuery({
    queryKey: [...DEVICE_PLANS_KEY, "list", skip, limit],
    queryFn: () => fetchDevicePlans(skip, limit),
    placeholderData: keepPreviousData,
    staleTime: 0,
    refetchInterval: pollWhileInFlight<DevicePlanPage>(() => draftLostAt),
  });
}

/**
 * One plan, read again whenever it is opened, since reading it is what looks for its
 * devices that are not known (AI-PLAN-14), and every few seconds while it is being written.
 * `confirmLostAt` is when a confirm of this page got no usable answer, or null.
 */
export function useDevicePlan(id: string, confirmLostAt: number | null) {
  return useQuery({
    queryKey: devicePlanKey(id),
    queryFn: () => fetchDevicePlan(id),
    staleTime: 0,
    refetchInterval: pollWhileInFlight<DevicePlan>((plan) => planInFlightSince(plan, confirmLostAt)),
  });
}

/** The plan another was made from, for what changed; `null` reads nothing. */
export function useEarlierDevicePlan(id: string | null) {
  return useQuery({
    queryKey: devicePlanKey(id ?? "none"),
    queryFn: () => fetchDevicePlan(id ?? ""),
    enabled: id !== null,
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
