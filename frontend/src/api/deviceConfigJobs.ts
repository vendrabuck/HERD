import {
  keepPreviousData,
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type Query,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";
import type { PaginatedResponse } from "@/types/pagination.types";
import apiClient from "./client";
import { responseDetail, responseStatus } from "@/lib/errors";
import { readAgainWithoutWaiting } from "./readAgain";

export interface ApplyJob {
  id: string;
  device_id: string;
  version_id: string;
  scheduled_for: string;
  reservation_id: string | null;
  dry_run: boolean;
  status: string;
  run_id: string | null;
  error: string | null;
  created_by: string;
  author_name: string;
  created_at: string;
  fired_at: string | null;
}

const TERMINAL_STATUSES = new Set(["success", "failed", "skipped", "cancelled"]);

async function fetchApplyJob(jobId: string): Promise<ApplyJob> {
  const resp = await apiClient.get<ApplyJob>(`/inventory/apply-jobs/${jobId}`);
  return resp.data;
}

async function confirmDryRunApply(jobId: string): Promise<ApplyJob> {
  const resp = await apiClient.post<ApplyJob>(`/inventory/apply-jobs/${jobId}/confirm`);
  return resp.data;
}

async function fetchJobs(
  deviceId: string,
  skip = 0,
  limit = 50,
): Promise<PaginatedResponse<ApplyJob>> {
  const resp = await apiClient.get<PaginatedResponse<ApplyJob>>(
    `/inventory/devices/${deviceId}/apply-jobs`,
    { params: { skip, limit } },
  );
  return resp.data;
}

async function scheduleJob(
  deviceId: string,
  versionId: string,
  body: { scheduled_for: string; reservation_id?: string },
): Promise<ApplyJob> {
  const resp = await apiClient.post<ApplyJob>(
    `/inventory/devices/${deviceId}/config-versions/${versionId}/schedule`,
    body,
  );
  return resp.data;
}

/**
 * The detail of the cancel route's 409 for a job that is already `cancelled`
 * (`cancel_apply_job` in services/inventory/app/routers/apply_jobs.py answers
 * `f"Job is {status!r}, not cancellable"`, CFG-JOB-10).
 * `tests/unit/test_apply_job_cancel_wording_parity.py` fails when this text and
 * the route's wording drift apart.
 */
export const ALREADY_CANCELLED_DETAIL = "Job is 'cancelled', not cancellable";

/**
 * Whether a failed cancel is the route's refusal of a job that is already
 * `cancelled`: a 409 whose detail is exactly `ALREADY_CANCELLED_DETAIL`. THE
 * one test of it (issue #1812); a 409 for any other status is a refusal.
 */
export function isAlreadyCancelled(err: unknown): boolean {
  return responseStatus(err) === 409 && responseDetail(err) === ALREADY_CANCELLED_DETAIL;
}

/**
 * Cancel an apply job. A refusal because the job is already `cancelled` reads
 * as done (issue #1812): the job the caller asked to cancel is cancelled,
 * whether an earlier cancel committed behind an answer that was lost or
 * another tab cancelled it, so both cancel hooks treat it as their 204.
 */
async function cancelJob(jobId: string): Promise<void> {
  try {
    await apiClient.delete(`/inventory/apply-jobs/${jobId}`);
  } catch (err) {
    if (!isAlreadyCancelled(err)) throw err;
  }
}

/**
 * Jobs the scheduled-applies panel reads on each 10-second poll: one page, the
 * latest scheduled first (the route orders by `scheduled_for DESC, id`). The
 * panel never walks every page on a poll; when more exist it says so through
 * `PageCapNotice`.
 */
export const APPLY_JOBS_PAGE_SIZE = 50;

export function useApplyJobs(deviceId: string | undefined, skip = 0, limit = 50) {
  return useQuery({
    queryKey: ["devices", deviceId, "apply-jobs", skip, limit],
    queryFn: () => fetchJobs(deviceId!, skip, limit),
    enabled: !!deviceId,
    placeholderData: keepPreviousData,
    refetchInterval: 10_000,
  });
}

export function useScheduleApplyJob(deviceId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      versionId,
      ...body
    }: {
      versionId: string;
      scheduled_for: string;
      reservation_id?: string;
    }) => scheduleJob(deviceId!, versionId, body),
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["devices", deviceId, "apply-jobs"] }),
  });
}

// The mutation key both cancel hooks below share, so `useCancelsOut` sees a
// cancel from either. (No hook is named here: the removal route table's scan
// reads this comment as part of the declaration above it.)
const APPLY_JOB_CANCEL_KEY = ["apply-jobs", "cancel"] as const;

/**
 * The ids of the jobs whose cancel is out under this QueryClient, from either
 * cancel hook (issue #1812). It reads the mutation cache, not a page's own
 * mutation: one mutation serves every row of the scheduled-applies panel and
 * tracks only its latest call, and a cancel stays out when the page that sent
 * it is left, so a page opened again meanwhile still sees it. A cancel is out
 * from the moment it is sent until its hook's `onSuccess` or `onError` has run.
 */
export function useCancelsOut(): ReadonlySet<string> {
  const ids = useMutationState({
    filters: { mutationKey: APPLY_JOB_CANCEL_KEY, status: "pending" },
    select: (mutation) => mutation.state.variables as string,
  });
  return new Set(ids);
}

/**
 * Whether a cancel of `jobId` is out now, read from the mutation cache at the
 * moment of the call. A control drawn from `useCancelsOut` lags: the cache
 * marks a cancel pending as it is sent but tells its subscribers in a later
 * task, so a second click in a fast double click can meet the control as it
 * was drawn before the first. A cancel control's click checks this first.
 */
export function isCancelOut(queryClient: QueryClient, jobId: string): boolean {
  return queryClient
    .getMutationCache()
    .findAll({ mutationKey: APPLY_JOB_CANCEL_KEY, status: "pending" })
    .some((mutation) => mutation.state.variables === jobId);
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/** `job` with its status `cancelled` when it is the job `jobId`, else undefined. */
function cancelledJob(job: unknown, jobId: string): Record<string, unknown> | undefined {
  return isObject(job) && job.id === jobId ? { ...job, status: "cancelled" } : undefined;
}

/** A list page with the job `jobId` shown `cancelled`, or undefined when the page does not hold it. */
function pageWithJobCancelled(data: unknown, jobId: string): unknown {
  if (!isObject(data) || !Array.isArray(data.items)) return undefined;
  const items: unknown[] = data.items;
  const at = items.findIndex((item) => cancelledJob(item, jobId) !== undefined);
  if (at < 0) return undefined;
  return { ...data, items: items.map((item, i) => (i === at ? cancelledJob(item, jobId) : item)) };
}

/** The job's own read (`useApplyJob`): `["apply-jobs", jobId]`. */
function isJobKey(key: QueryKey, jobId: string): boolean {
  return key[0] === "apply-jobs" && key[1] === jobId;
}

/** A device's apply job list page (`useApplyJobs`): `["devices", deviceId, "apply-jobs", skip, limit]`. */
function isDeviceJobsKey(key: QueryKey): boolean {
  return key[0] === "devices" && key[2] === "apply-jobs";
}

/** Every query that can hold the job `jobId`: its own read and every device's job list page. */
function readsOfJob(jobId: string) {
  return { predicate: (query: Query) => isJobKey(query.queryKey, jobId) || isDeviceJobsKey(query.queryKey) };
}

/**
 * Show the job `jobId` `cancelled` in every cached copy that holds it: its own
 * read and every device job list page (issue #1812). Called on a 204, or on
 * the route's refusal of a job already `cancelled` (`isAlreadyCancelled`):
 * either answer means the job is `cancelled` now, a status that offers no
 * Cancel (CFG-STATE-4), so the control stops offering a cancel before the
 * mutation settles, without waiting for the read after it, which may fail and
 * leave the old data. Any read of those queries still out is cancelled first,
 * so an answer read before the cancel committed cannot land over the new
 * status; the caller's hook then reads them again.
 */
function showCancelled(queryClient: QueryClient, jobId: string): void {
  void queryClient.cancelQueries(readsOfJob(jobId));
  queryClient.setQueriesData({ predicate: (query) => isJobKey(query.queryKey, jobId) }, (data) =>
    cancelledJob(data, jobId),
  );
  queryClient.setQueriesData({ predicate: (query) => isDeviceJobsKey(query.queryKey) }, (data) =>
    pageWithJobCancelled(data, jobId),
  );
}

/**
 * The scheduled-applies panel's cancel (CFG-UI-5). A cancel that took, or
 * found the job already cancelled, shows it `cancelled` in every cached copy
 * at once (`showCancelled`); every read that can hold the job is read again
 * after any outcome, without making the caller wait for that read (issue #1812).
 */
export function useCancelApplyJob() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: APPLY_JOB_CANCEL_KEY,
    mutationFn: (jobId: string) => cancelJob(jobId),
    onSuccess: (_data, jobId) => {
      showCancelled(queryClient, jobId);
      readAgainWithoutWaiting(queryClient, readsOfJob(jobId));
    },
    onError: (_err, jobId) => readAgainWithoutWaiting(queryClient, readsOfJob(jobId)),
  });
}

export function useApplyJob(jobId: string | undefined, enabled = true) {
  return useQuery({
    queryKey: ["apply-jobs", jobId],
    queryFn: () => fetchApplyJob(jobId!),
    enabled: !!jobId && enabled,
    refetchInterval: (query) => {
      const job = query.state.data as ApplyJob | undefined;
      if (!job) return 2000;
      return TERMINAL_STATUSES.has(job.status) ? false : 2000;
    },
  });
}

export function useConfirmDryRunApply() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (jobId: string) => confirmDryRunApply(jobId),
    onSettled: () => {
      readAgainWithoutWaiting(queryClient, { queryKey: ["apply-jobs"] });
      readAgainWithoutWaiting(queryClient, { queryKey: ["devices"] });
    },
  });
}

/**
 * The dry-run review's cancel (CFG-UI-6). As the panel's (`showCancelled` on
 * a cancel that took or found the job already cancelled); the job and the
 * device lists are read again after any outcome, without making the caller
 * wait (issue #1812).
 */
export function useCancelApplyJobById() {
  const queryClient = useQueryClient();
  const readAgain = () => {
    readAgainWithoutWaiting(queryClient, { queryKey: ["apply-jobs"] });
    readAgainWithoutWaiting(queryClient, { queryKey: ["devices"] });
  };
  return useMutation({
    mutationKey: APPLY_JOB_CANCEL_KEY,
    mutationFn: (jobId: string) => cancelJob(jobId),
    onSuccess: (_data, jobId) => {
      showCancelled(queryClient, jobId);
      readAgain();
    },
    onError: readAgain,
  });
}
