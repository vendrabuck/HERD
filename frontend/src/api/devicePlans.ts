import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { isDevicePlan, isDevicePlanPage, planInFlightSince, type EarlierPlans } from "@/lib/devicePlans";
import { isProposal } from "@/lib/templateDrafts";
import { isColumnsAnswerTo, type DraftFromTableRequest, type ReadColumnsRequest } from "@/lib/devicePlanTables";
import { hasFields, responseDetail, responseStatus } from "@/lib/errors";
import { usableAnswer } from "@/lib/removalOutcome";
import { pollUntilKnown } from "@/lib/statusPolling";
import type {
  ConfirmDevicePlanRequest,
  DevicePlan,
  DevicePlanPage,
  DevicePlanTableColumns,
  DraftDevicePlanRequest,
  DraftDevicesOnPlanRequest,
  PlanTemplateRequest,
  ProposedTemplate,
  RefineDevicePlanRequest,
} from "@/types/devicePlan.types";
import { LONG_WRITE_LIMIT_MS, MODEL_LIMIT_MS } from "./boundWrites";
import apiClient, { keepSignedInFor, withClientTimeout } from "./client";
import { useOneTimeSecretRequest } from "./oneTimeSecret";

// ai-orchestrator's plans of devices and of a new template for them (AI-PLAN-1 to AI-PLAN-17
// and AI-NEW-1 to AI-NEW-24 in docs/specs/ai-features.md).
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
async function fetchDevicePlans(skip: number, limit: number, limitMs = PLAN_READ_LIMIT_MS): Promise<DevicePlanPage> {
  const resp = await withClientTimeout(limitMs, (signal) =>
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
 * `waitingSince` is when the last one still looked for was lost; null reads nothing.
 */
export function useNewestPlans(waitingSince: number | null) {
  return useQuery({
    ...plansQuery(0),
    enabled: waitingSince !== null,
    refetchInterval: pollUntilKnown<DevicePlanPage>(() => waitingSince),
  });
}

/** How long the read below may hold up the request it comes before. */
const PLANS_BEFORE_LIMIT_MS = 10_000;

/**
 * The newest plans as the service has them now, for a request about to be sent, or null when
 * they could not be read. Not through the query cache, which may hand out an answer or a
 * read of before.
 */
export async function readPlansBeforeARequest(): Promise<DevicePlanPage | null> {
  try {
    return await fetchDevicePlans(0, PLANS_PAGE_SIZE, PLANS_BEFORE_LIMIT_MS);
  } catch {
    return null;
  }
}

const isPlanGone = (err: unknown) =>
  responseStatus(err) === 404 && hasFields(responseDetail(err), { code: (code) => code === "plan_not_found" });

/**
 * One plan, read again whenever it is opened, since reading it is what looks for its
 * devices that are not known (AI-PLAN-14), and by itself while it is being written.
 * `confirmLostAt` is when a confirm of this page got no usable answer, or null. `isGone` once
 * the service says that there is no such plan (AI-PLAN-16): it never comes back, so it is not
 * read by itself any more. A 404 of the gateway, which has no such code, says nothing of the plan.
 */
export function useDevicePlan(id: string, confirmLostAt: number | null) {
  const whileInFlight = pollUntilKnown<DevicePlan>((plan) => planInFlightSince(plan, confirmLostAt));
  const query = useQuery({
    queryKey: devicePlanKey(id),
    queryFn: () => fetchDevicePlan(id),
    staleTime: 0,
    refetchInterval: (query) => (isPlanGone(query.state.error) ? false : whileInFlight(query)),
  });
  return { query, isGone: isPlanGone(query.error) };
}

/** How many plans back the page reads. */
export const EARLIER_PLANS_MAX = 50;

async function fetchEarlierPlans(from: string, signal: AbortSignal): Promise<EarlierPlans> {
  const plans: DevicePlan[] = [];
  let next: string | null = from;
  while (next !== null && plans.length < EARLIER_PLANS_MAX) {
    let plan: DevicePlan;
    try {
      plan = await fetchDevicePlan(next, signal);
    } catch (err: unknown) {
      // Any other failure can be tried again.
      if (plans.length > 0 && isPlanGone(err)) break;
      throw err;
    }
    // It holds no list, so the plan after it was the first draft and no remark was sent for it.
    if (plan.new_template !== undefined && plan.devices === 0) return { plans, base: plan, isWhole: true };
    plans.push(plan);
    next = plan.from_plan_id;
  }
  return { plans, isWhole: next === null };
}

export const EARLIER_PLANS_KEY = ["ai", "device-plans-before"] as const;

/**
 * The plans `plan` came from, back to the first draft; `null` reads nothing. They are read
 * once: what a plan shows never changes (AI-PLAN-9), so no write of this page has them read again.
 */
export function useEarlierDevicePlans(from: string | null) {
  return useQuery({
    queryKey: [...EARLIER_PLANS_KEY, from ?? "none"],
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

/** Devices on the template that the plan `id` creates (AI-NEW-19). */
async function draftDevicesOnPlan({ id, body }: { id: string; body: DraftDevicesOnPlanRequest }): Promise<DevicePlan> {
  await keepSignedInFor(DRAFT_NEEDS_TOKEN_MS);
  const resp = await apiClient.post<DevicePlan>(`${planPath(id)}/devices`, body, { limitMs: MODEL_LIMIT_MS });
  return resp.data;
}

// --- A new template (AI-NEW-1, AI-NEW-10) ------------------------------------------------

/**
 * A structure for a template, to be corrected. HERD stores nothing of it, so it is handed to its
 * caller and kept in no cache. The service needs the sign-in when the request arrives and not
 * after that, so none is renewed for it.
 */
export async function proposeTemplate(text: string, signal: AbortSignal): Promise<ProposedTemplate> {
  const resp = await apiClient.post<ProposedTemplate>("/ai/admin/plans/template/proposal", { text }, { limitMs: MODEL_LIMIT_MS, signal });
  return usableAnswer(resp.data, isProposal);
}

async function planTemplate(body: PlanTemplateRequest): Promise<DevicePlan> {
  await keepSignedInFor(DRAFT_BY_HAND_NEEDS_TOKEN_MS);
  return (await apiClient.post<DevicePlan>("/ai/admin/plans/template", body, { limitMs: LONG_WRITE_LIMIT_MS })).data;
}

/** A plan that creates a template says so; an answer without `new_template` is not the one asked for. */
const isPlanOfTemplate = (answer: unknown) => isDevicePlan(answer) && (answer as DevicePlan).new_template !== undefined;

// --- From a table (AI-TABLE-1) --------------------------------------------------------

/** The table and how it is to be read. The file goes under one name: its own is the person's. */
function tableForm({ template_id, plan_id, file, separator, header_line }: ReadColumnsRequest): FormData {
  const form = new FormData();
  form.append("file", file, "table.csv");
  if (template_id !== undefined) form.append("template_id", template_id);
  if (plan_id !== undefined) form.append("plan_id", plan_id);
  if (separator !== null) form.append("separator", separator);
  if (header_line !== null) form.append("header_line", String(header_line));
  return form;
}

const MULTIPART = { "Content-Type": "multipart/form-data" };

/**
 * What HERD reads in a table. It asks no model and stores nothing, and its answer holds
 * headers of the person's table, so it is handed to its caller and kept in no cache.
 */
export async function readTableColumns(request: ReadColumnsRequest, signal: AbortSignal): Promise<DevicePlanTableColumns> {
  const resp = await apiClient.post<DevicePlanTableColumns>("/ai/admin/plans/table/columns", tableForm(request), {
    headers: MULTIPART,
    signal,
  });
  return usableAnswer(resp.data, isColumnsAnswerTo(request));
}

/** What a plan needs its sender's token for when no model is asked: the template, or its driver, and the rehearsal. */
const DRAFT_BY_HAND_NEEDS_TOKEN_MS = DRAFT_NEEDS_TOKEN_MS - 600_000;

async function draftDevicePlanFromTable(request: DraftFromTableRequest): Promise<DevicePlan> {
  const form = tableForm(request);
  form.append("topology_type", request.topology_type);
  for (const column of request.held_back) form.append("held_back", String(column));
  if (Object.keys(request.fill).length > 0) form.append("fill", JSON.stringify(request.fill));
  if (request.mapping === null) {
    await keepSignedInFor(DRAFT_NEEDS_TOKEN_MS);
    return (await apiClient.post<DevicePlan>("/ai/admin/plans/table", form, { headers: MULTIPART, limitMs: MODEL_LIMIT_MS })).data;
  }
  form.append("mapping", JSON.stringify(request.mapping));
  await keepSignedInFor(DRAFT_BY_HAND_NEEDS_TOKEN_MS);
  return (await apiClient.post<DevicePlan>("/ai/admin/plans/table", form, { headers: MULTIPART, limitMs: LONG_WRITE_LIMIT_MS })).data;
}

/** A plan from a table says so; an answer without `source_table` is not the one asked for. */
const isPlanFromTable = (answer: unknown) => isDevicePlan(answer) && (answer as DevicePlan).source_table !== undefined;

// The rehearsal alone may take 120 s, after the template and the names not known (AI-PLAN-8).
async function planDevicesAgain(id: string): Promise<DevicePlan> {
  const resp = await apiClient.post<DevicePlan>(`${planPath(id)}/again`, undefined, { limitMs: LONG_WRITE_LIMIT_MS });
  return resp.data;
}

/**
 * How long the confirm of a plan that creates a template may take, by the service's own limits:
 * the driver (15 s), the template's step (150 s), the devices' import (120 s), and looking for
 * what is not known and for the template once more (30 s and 15 s). A sign-in that ended between
 * the two steps would leave the devices not tried, so it has to last as long.
 */
export const CONFIRM_WITH_TEMPLATE_MS = 330_000;

// The import alone may take 120 s; an answer about another plan is no answer to this one.
async function confirmDevicePlan({ id, body }: { id: string; body: ConfirmDevicePlanRequest }): Promise<DevicePlan> {
  const hasTemplate = body.writes !== undefined && body.writes.template > 0;
  if (hasTemplate) await keepSignedInFor(CONFIRM_WITH_TEMPLATE_MS);
  const limitMs = hasTemplate ? CONFIRM_WITH_TEMPLATE_MS : LONG_WRITE_LIMIT_MS;
  const resp = await apiClient.post<DevicePlan>(`${planPath(id)}/confirm`, body, { limitMs });
  return usableAnswer(resp.data, (answer) => isDevicePlan(answer) && (answer as DevicePlan).id === id);
}

export const useDraftDevicePlan = () => useOneTimeSecretRequest(draftDevicePlan, DEVICE_PLANS_KEY, isDevicePlan);
export const useDraftDevicePlanFromTable = () =>
  useOneTimeSecretRequest(draftDevicePlanFromTable, DEVICE_PLANS_KEY, isPlanFromTable);
export const useDraftDevicesOnPlan = () => useOneTimeSecretRequest(draftDevicesOnPlan, DEVICE_PLANS_KEY, isPlanOfTemplate);
export const usePlanTemplate = () => useOneTimeSecretRequest(planTemplate, DEVICE_PLANS_KEY, isPlanOfTemplate);
export const useRefineDevicePlan = () => useOneTimeSecretRequest(refineDevicePlan, DEVICE_PLANS_KEY, isDevicePlan);
export const usePlanDevicesAgain = () => useOneTimeSecretRequest(planDevicesAgain, DEVICE_PLANS_KEY, isDevicePlan);
export const useConfirmDevicePlan = () => useOneTimeSecretRequest(confirmDevicePlan, DEVICE_PLANS_KEY, isDevicePlan);
