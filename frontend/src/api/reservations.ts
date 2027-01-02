import { useEffect, useRef, useState } from "react";
import {
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
  keepPreviousData,
  type QueryClient,
} from "@tanstack/react-query";
import { isAxiosError } from "axios";
import toast from "react-hot-toast";
import type {
  AvailabilityRequest,
  AvailabilityResponse,
  CalendarQueryParams,
  DeviceAvailability,
  ForkCanvasDraftResult,
  ForkConflictDetail,
  ForkDeviceNotMemberDetail,
  ForkL3ConfigUnavailableDetail,
  ForkL3IntentInvalidDetail,
  ForkL3IntentMalformedDetail,
  ForkSaveResult,
  ForkVersionChangedDetail,
  ForkVersionDetail,
  ForkVersionRestoreResult,
  LongRunningDeclaration,
  OwnerDeviceAccessResponse,
  PurposeBackfillResponse,
  PurposeCategoriesResponse,
  PurposeClassifyResponse,
  PurposeReviewResponse,
  Reservation,
  ReservationActivity,
  ReservationCreate,
  ReservationFork,
  ReservationSortDir,
  ReservationSortField,
  ReservationUpdate,
  TopologyRoutingIntentInvalidDetail,
  WiringRetryResponse,
  WiringStatusResponse,
} from "@/types/reservation.types";
import type { CanvasData } from "@/types/topology.types";
import type { PaginatedResponse } from "@/types/pagination.types";
import type { OwnerDeviceAnswer } from "@/lib/ownerDeviceAccess";
import type { ReservationReadMode } from "@/lib/reservationStatus";
import { genId } from "@/lib/id";
import { LONG_WRITE_LIMIT_MS, MODEL_LIMIT_MS } from "./boundWrites";
import apiClient, { rejectOnAbort, withClientTimeout } from "./client";
import { readAgainWithoutWaiting } from "./readAgain";
import {
  answerLostText,
  REFUSES_WITH_4XX_ONLY,
  REFUSES_WITH_4XX_OR_503,
  toastWriteFailure,
} from "@/lib/removalOutcome";
import {
  FirstSeenInFlight,
  newestInFlightSince,
  pollWhileInFlight,
  reservationDetailInFlightSince,
  reservationInFlightSince,
  wiringInFlightSince,
  wiringRowsInFlight,
  type WiringPollContext,
} from "@/lib/statusPolling";
import { forkCanvasOrigin } from "@/lib/forkCanvasOrigin";
import { nextForkWriteOrder } from "@/lib/forkWriteOrder";
import {
  hasFields,
  isInstantString,
  isInvalidRoute,
  isListOf,
  isOptionalString,
  isString,
  isStringList,
  structuredDetail,
} from "@/lib/errors";
import { appendReservationListFilters } from "@/lib/reservationFilters";
import { forTheAccountSignedIn, isSignedInAs } from "@/lib/signedInAccount";
import { useAuthStore } from "@/stores/authStore";
import { shownWiringRefusal } from "@/lib/wiringRefusal";
import type { ReservationListFilters } from "@/lib/reservationFilters";

export interface ReservationSort {
  sortBy: ReservationSortField;
  sortDir: ReservationSortDir;
}

async function fetchPaginatedReservations(
  skip = 0,
  limit = 50,
  all = false,
  sort?: ReservationSort,
  filters?: ReservationListFilters,
): Promise<PaginatedResponse<Reservation>> {
  // `all=true` is admin-only (the backend returns 403 for non-admins); it lists
  // every user's reservations instead of just the caller's own (issue #340).
  // sort_by/sort_dir are omitted entirely when no sort is chosen, so the
  // backend's own default (today's ordering) applies rather than this client
  // re-stating it (issue #844). Filters (issue #959) are sent only when set, and
  // `status` repeats, so the params are built as URLSearchParams rather than
  // left to axios's default array form (`status[]=`).
  const params = new URLSearchParams({ skip: String(skip), limit: String(limit) });
  if (all) params.set("all", "true");
  if (sort) {
    params.set("sort_by", sort.sortBy);
    params.set("sort_dir", sort.sortDir);
  }
  if (filters) appendReservationListFilters(params, filters);
  const resp = await apiClient.get<PaginatedResponse<Reservation>>("/reservations/", { params });
  return resp.data;
}

// One reservation by id (`GET /reservations/{id}`, owner only: anyone else,
// an admin included, gets 404 per RES-VIEW-1 and RES-VIEW-2).
async function fetchReservation(id: string): Promise<Reservation> {
  const resp = await apiClient.get<Reservation>(`/reservations/${id}`);
  return resp.data;
}

async function createReservation(data: ReservationCreate): Promise<Reservation> {
  const resp = await apiClient.post<Reservation>("/reservations/", data, { limitMs: LONG_WRITE_LIMIT_MS });
  return resp.data;
}

async function cancelReservation(id: string): Promise<void> {
  await apiClient.delete(`/reservations/${id}`, { limitMs: LONG_WRITE_LIMIT_MS });
}

async function releaseReservation(id: string): Promise<Reservation> {
  const resp = await apiClient.put<Reservation>(`/reservations/${id}/release`, undefined, {
    limitMs: LONG_WRITE_LIMIT_MS,
  });
  return resp.data;
}

/**
 * Fan a bulk Cancel or Release over the per-id endpoints (issue #843). Unlike
 * `useCancelReservation`/`useReleaseReservation` it neither toasts nor
 * invalidates per row: the caller reports one summary from the settled results,
 * and the reservation queries are invalidated ONCE when every call has settled.
 * Each status transition is a compare-and-swap server-side, so the parallel
 * calls are safe.
 */
export function useBulkReservationAction() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ action, ids }: { action: "cancel" | "release"; ids: string[] }) =>
      Promise.allSettled(
        ids.map((id) => (action === "cancel" ? cancelReservation(id) : releaseReservation(id))),
      ),
    // Every row's failure arrives on the success path (allSettled), so the
    // read is started and never returned: the page's summary does not wait
    // for it (issue #1782).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] }),
  });
}

async function fetchCalendarReservations(params: CalendarQueryParams): Promise<Reservation[]> {
  const search = new URLSearchParams();
  search.set("range_start", params.range_start);
  search.set("range_end", params.range_end);
  if (params.status) {
    for (const s of params.status) {
      search.append("status", s);
    }
  }
  if (params.device_id) {
    search.set("device_id", params.device_id);
  }
  const resp = await apiClient.get<Reservation[]>(`/reservations/calendar?${search.toString()}`);
  return resp.data;
}

export function useCalendarReservations(params: CalendarQueryParams) {
  return useQuery({
    queryKey: ["reservations", "calendar", params],
    queryFn: () => fetchCalendarReservations(params),
  });
}

/**
 * Exactly the reservation named, read by id (issue #1319), never found by
 * scanning a page of the caller's list. Keyed `["reservations", id]`, so every
 * mutation that invalidates `["reservations"]` refreshes it. Disabled (no
 * request) without an id. With `pollWhileInFlight`, it refreshes while the
 * reservation has a transition in flight (issue #1331,
 * `reservationInFlightSince`), every `STATUS_POLL_INTERVAL_MS` and every
 * `STATUS_POLL_SLOW_INTERVAL_MS` once that transition is older than
 * `STATUS_POLL_STALE_THRESHOLD_MS`; the detail modal asks for that, the
 * topology editor does not. `GET /reservations/{id}` answers only the owner,
 * every role included, so with `readMode: "admin"` (an admin or superadmin,
 * `reservationReadAs`) a 404 from it is followed by the admin lookup,
 * `fetchAnyReservation`, under the same key (issue #2164,
 * `fetchReservationAsAdmin`), and with `readMode: "admin-lookup"` (an admin on a
 * reservation known to be another user's) the admin lookup alone is sent. Every
 * mode answers the same stored row, so the key is shared. The detail modal
 * passes a null id, and makes no request, when no read would answer the caller.
 *
 * A wiring refusal the server retries (`wiring_refusal.retrying`) keeps the
 * polling going too (`reservationDetailInFlightSince`), dated from its
 * `refused_at`. When an answer no longer shows a refusal the one before it
 * showed, the fork now exists, so the Wiring tab's rows are read again; the
 * tab's fork read, held while the refusal showed, starts on its own.
 */
/** Thrown by the admin read of one reservation when no reservation has the id. */
export const RESERVATION_NOT_FOUND_TEXT = "Reservation not found";

/**
 * Any user's reservation by id, for an admin (`GET /reservations/?all=true` with
 * the exact `id` filter, RES-LIST-16, which keeps only the row with that id). The
 * one reservation `GET /reservations/{id}` would not give an admin, since that
 * route answers its owner only. Only a returned row whose id is the one asked for
 * is the answer; null when there is none.
 */
async function fetchAnyReservation(id: string): Promise<Reservation | null> {
  const params = new URLSearchParams({ skip: "0", limit: "1", all: "true", id });
  const resp = await apiClient.get<PaginatedResponse<Reservation>>("/reservations/", { params });
  return resp.data.items.find((r) => r.id === id) ?? null;
}

/** The admin lookup alone (`readMode: "admin-lookup"`): no row with the id is an error. */
async function fetchOtherUsersReservationAsAdmin(id: string): Promise<Reservation> {
  const reservation = await fetchAnyReservation(id);
  if (!reservation) throw new Error(RESERVATION_NOT_FOUND_TEXT);
  return reservation;
}

/**
 * One reservation for an admin or superadmin (issue #2164): the by-id read
 * first, which answers their own unchanged, and on its 404 the admin lookup,
 * which answers them whoever owns it. A lookup that finds nothing is an error,
 * as the by-id read's 404 is.
 */
async function fetchReservationAsAdmin(id: string): Promise<Reservation> {
  try {
    return await fetchReservation(id);
  } catch (err) {
    if (!(isAxiosError(err) && err.response?.status === 404)) throw err;
  }
  return fetchOtherUsersReservationAsAdmin(id);
}

const READ_BY_MODE: Record<ReservationReadMode, (id: string) => Promise<Reservation>> = {
  owner: fetchReservation,
  admin: fetchReservationAsAdmin,
  "admin-lookup": fetchOtherUsersReservationAsAdmin,
};

const adminLookup = (id: string) => ({
  queryKey: ["reservations", "admin-lookup", id],
  queryFn: () => fetchAnyReservation(id),
  staleTime: 60 * 1000,
});

/** The reservations behind a refusal's ids, for an admin to read them by name. */
export function useAdminReservationsByIds(ids: string[]) {
  return useQueries({ queries: ids.map(adminLookup) });
}

// The most ids one list read may name (the reservations service's
// RESERVATION_LIST_MAX_IDS, RES-LIST-16).
const RESERVATION_IDS_CHUNK = 100;

/** What names a reservation: its purpose and its owner's name. */
type ReservationNameParts = Pick<Reservation, "id" | "purpose" | "owner_name">;

/**
 * The reservations behind `ids`, for an admin to read by name (issue #2152):
 * the admin list with the repeated `id` filter (RES-LIST-16), one read per 100
 * distinct ids, never one per row. An id the answer leaves out has no
 * reservation, so the map does not hold it. An answer of another shape, or one
 * that holds an id that was not asked for (a service older than the filter),
 * fails the read, so a misread never reads as "no such reservation".
 */
export async function fetchAdminReservationNames(
  ids: readonly string[],
): Promise<Map<string, ReservationNameParts>> {
  const distinct = [...new Set(ids)];
  const found = new Map<string, ReservationNameParts>();
  for (let i = 0; i < distinct.length; i += RESERVATION_IDS_CHUNK) {
    const chunk = distinct.slice(i, i + RESERVATION_IDS_CHUNK);
    const params = new URLSearchParams({ all: "true", limit: String(chunk.length) });
    for (const id of chunk) params.append("id", id);
    const resp = await apiClient.get<{ items?: unknown }>("/reservations/", { params });
    const items = resp.data?.items;
    const asked = new Set(chunk);
    if (
      !isListOf(
        items,
        (r) =>
          hasFields(r, {
            id: (id) => typeof id === "string" && asked.has(id),
            purpose: (purpose) => purpose === null || typeof purpose === "string",
            owner_name: isString,
          }),
      )
    ) {
      throw new Error("The reservation names answer could not be read");
    }
    for (const r of items as ReservationNameParts[]) found.set(r.id, r);
  }
  return found;
}

/** `fetchAdminReservationNames` for a page of ids; asks nothing while `ids` is empty. */
export function useAdminReservationNames(ids: readonly string[]) {
  const key = [...new Set(ids)].sort();
  return useQuery({
    queryKey: ["reservations", "admin-names", key],
    queryFn: () => fetchAdminReservationNames(key),
    enabled: key.length > 0,
  });
}

/**
 * The same lookup outside a component (a refusal that arrives after its
 * dialog closed): each reservation that could be read, by id; one that could
 * not is left out, so it is named by its short id.
 */
export async function readAdminReservationsByIds(
  queryClient: QueryClient,
  ids: string[],
): Promise<Map<string, Reservation>> {
  const found = new Map<string, Reservation>();
  await Promise.all(
    ids.map(async (id) => {
      try {
        const reservation = await forTheAccountSignedIn(() =>
          queryClient.fetchQuery(adminLookup(id)),
        );
        if (reservation) found.set(id, reservation);
      } catch {
        // Left out: named by its short id.
      }
    }),
  );
  return found;
}

const reservationRead = (id: string, readMode: ReservationReadMode) => ({
  queryKey: ["reservations", id],
  queryFn: () => READ_BY_MODE[readMode](id),
});

/**
 * The devices a reservation holds now, read again whatever `useReservation` has cached
 * (a cached copy counts as fresh for 30 seconds and may miss a device added since); the
 * answer refreshes that cache. For a decision that must not rest on an older set: which
 * devices of a stored canvas are booked (issue #2228).
 */
export async function readReservationDeviceIds(
  queryClient: QueryClient,
  id: string,
  readMode: ReservationReadMode = "owner",
): Promise<string[]> {
  return (await readReservationAgain(queryClient, id, readMode)).device_ids;
}

/** The same read, for a caller that also needs when each device joined (issue #2320). */
export async function readReservationAgain(
  queryClient: QueryClient,
  id: string,
  readMode: ReservationReadMode = "owner",
): Promise<Reservation> {
  const read = await forTheAccountSignedIn(() =>
    queryClient.fetchQuery({ ...reservationRead(id, readMode), staleTime: 0 }),
  );
  // An answer with no list of ids is no answer: read as "none held", it would drop them.
  if (!isStringList(read?.device_ids)) throw new Error("The reservation answer could not be read");
  return read;
}

export function useReservation(
  id: string | null | undefined,
  options?: { pollWhileInFlight?: boolean; readMode?: ReservationReadMode },
) {
  const queryClient = useQueryClient();
  const readMode = options?.readMode ?? "owner";
  const query = useQuery({
    ...reservationRead(id ?? "", readMode),
    enabled: !!id,
    refetchInterval: options?.pollWhileInFlight
      ? pollWhileInFlight((reservation: Reservation) => reservationDetailInFlightSince(reservation))
      : false,
  });
  const refused = query.data === undefined ? null : shownWiringRefusal(query.data) !== null;
  const lastSeen = useRef<{ id: string; refused: boolean } | null>(null);
  useEffect(() => {
    if (!id || refused === null) return;
    const before = lastSeen.current;
    lastSeen.current = { id, refused };
    if (before?.id === id && before.refused && !refused) {
      readAgainWithoutWaiting(queryClient, { queryKey: wiringStatusKey(id) });
    }
  }, [id, refused, queryClient]);
  return query;
}

async function fetchReservationActivity(id: string): Promise<ReservationActivity> {
  const resp = await apiClient.get<ReservationActivity>(`/reservations/${id}/activity`);
  return resp.data;
}

/**
 * GET /reservations/{id}/activity (issue #1944, read by issue #1946's Details tab).
 * The route answers the owner or an admin only (RES-ACTIVITY-8), so the caller passes
 * null for anyone else and nothing is sent.
 */
export function useReservationActivity(id: string | null | undefined) {
  return useQuery({
    queryKey: ["reservations", id ?? "", "activity"],
    queryFn: () => fetchReservationActivity(id!),
    enabled: !!id,
  });
}

export function usePaginatedReservations(
  skip = 0,
  limit = 50,
  all = false,
  sort?: ReservationSort,
  filters?: ReservationListFilters,
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: [
      "reservations",
      "paginated",
      skip,
      limit,
      all,
      sort?.sortBy,
      sort?.sortDir,
      filters ?? null,
    ],
    queryFn: () => fetchPaginatedReservations(skip, limit, all, sort, filters),
    placeholderData: keepPreviousData,
    enabled: options?.enabled ?? true,
    // Issue #1331: the page refreshes itself while any row it lists has a
    // transition in flight, and stops once none has; the query key, and so
    // the page, sort, and filters, stay as they are. It slows down only once
    // every such row has been in flight past the threshold.
    refetchInterval: pollWhileInFlight((page: PaginatedResponse<Reservation>) =>
      newestInFlightSince(page.items.map((reservation) => reservationInFlightSince(reservation))),
    ),
  });
}

export function useCreateReservation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createReservation,
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] }),
  });
}

export const CANCEL_ANSWER_LOST_TEXT =
  "No usable answer came back, so the reservation may have been cancelled. Check the list before trying again.";
export const RELEASE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the reservation may have been released. Check the list before trying again.";

export function useCancelReservation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: cancelReservation,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["reservations"] });
      toast.success("Reservation cancelled");
    },
    // The route refuses with its 401, 404, and 422 before it acts and has no
    // 503 of its own, so the shared rule holds; the list is read again
    // whatever the failure, without making the message wait (issue #1782).
    onError: (err) => {
      toastWriteFailure(err, CANCEL_ANSWER_LOST_TEXT, "Failed to cancel reservation");
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
  });
}

export function useReleaseReservation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: releaseReservation,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["reservations"] });
      toast.success("Reservation released");
    },
    // As for a cancel (issue #1782).
    onError: (err) => {
      toastWriteFailure(err, RELEASE_ANSWER_LOST_TEXT, "Failed to release reservation");
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
  });
}

async function updateReservation({ id, data }: { id: string; data: ReservationUpdate }): Promise<Reservation> {
  const resp = await apiClient.patch<Reservation>(`/reservations/${id}`, data, {
    limitMs: LONG_WRITE_LIMIT_MS,
  });
  return resp.data;
}

export function useUpdateReservation() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateReservation,
    // A refusal changed nothing; any other failure may have, so what is stored is read.
    onError: (err) => {
      if (REFUSES_WITH_4XX_OR_503(err)) readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
    // The answer is the stored reservation: it goes into the reservation's
    // own cache entry before the update settles, so a caller that reads that
    // entry next (the editor's commit computes its device diff from it, the
    // detail modal shows it) never acts on the old one while the lists are
    // read again without waiting (issue #1799).
    onSuccess: (updated) => {
      queryClient.setQueryData<Reservation>(["reservations", updated.id], updated);
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
  });
}

// --- Availability over a window (issue #1939, RES-AVAIL-1 to RES-AVAIL-7) ----

/** The most `device_ids` one POST /reservations/availability takes (RES-AVAIL-1). */
export const AVAILABILITY_MAX_DEVICES = 200;

/**
 * The client-side limit on one availability check (issue #1971): the bound of
 * the refresh, login, and canvas batch calls. The API client has no timeout of
 * its own, so without this a request that never answers would leave the
 * dialog checking for as long as it stays open.
 */
export const AVAILABILITY_TIMEOUT_MS = 15000;

const isRun = (run: unknown) =>
  hasFields(run, { start_time: isInstantString, end_time: isInstantString });

/**
 * True for an availability answer the dialogs can render: a `start_time` and
 * an `end_time` that name instants, and a `devices` list whose every entry has
 * a string `device_id`, booleans `exclusive`, `free`, and
 * `free_at_is_lower_bound`, a `free_at` that is null or names an instant, and
 * a `busy` list of runs whose times name instants. Extra keys (an admin's
 * `reservation_ids`) are not looked at and never rendered.
 */
export function isAvailabilityResponse(data: unknown): data is AvailabilityResponse {
  return hasFields(data, {
    start_time: isInstantString,
    end_time: isInstantString,
    devices: (list) =>
      isListOf(list, (entry) =>
        hasFields(entry, {
          device_id: isString,
          exclusive: (v) => typeof v === "boolean",
          free: (v) => typeof v === "boolean",
          free_at: (v) => v === null || isInstantString(v),
          free_at_is_lower_bound: (v) => typeof v === "boolean",
          busy: (runs) => isListOf(runs, isRun),
        }),
      ),
  });
}

/**
 * True when `devices` holds exactly one entry for each id of `asked` (whose
 * ids are distinct): none left out, none added, none twice.
 */
export function answersEachAskedDevice(devices: DeviceAvailability[], asked: string[]): boolean {
  // As many entries as ids, and every id among them: so none is left out,
  // none is added, and none is named twice.
  const answered = new Set(devices.map((d) => d.device_id));
  return devices.length === asked.length && asked.every((id) => answered.has(id));
}

/**
 * Asks POST /reservations/availability about every distinct device of
 * `request`, in requests of at most AVAILABILITY_MAX_DEVICES ids each (the
 * route's bound), and answers one entry per device across them, in request
 * order. Every request must answer: one that fails fails the read, so part of
 * an answer is never shown as the whole. An answer that is not the expected
 * shape, or that does not hold exactly one entry per device it was asked
 * about, fails the read too, which the dialogs show as a check that could not
 * be made, never as a free device. A read that has not answered within
 * AVAILABILITY_TIMEOUT_MS, or whose `signal` fires, fails as one that got no
 * answer.
 */
export async function fetchAvailability(
  request: AvailabilityRequest,
  signal?: AbortSignal,
): Promise<DeviceAvailability[]> {
  const ids = [...new Set(request.device_ids)];
  const chunks: string[][] = [];
  for (let i = 0; i < ids.length; i += AVAILABILITY_MAX_DEVICES) {
    chunks.push(ids.slice(i, i + AVAILABILITY_MAX_DEVICES));
  }
  // One bound over the whole read (issue #1971): its requests are sent side by
  // side, so a read that has not answered within AVAILABILITY_TIMEOUT_MS, or
  // whose `signal` fired (a superseded query), aborts every request of it and
  // fails as a request that got no answer.
  const answers = await withClientTimeout(
    AVAILABILITY_TIMEOUT_MS,
    (bound) =>
      Promise.all(
        chunks.map(async (device_ids) => {
          const resp = await apiClient.post<unknown>(
            "/reservations/availability",
            { ...request, device_ids },
            { signal: bound },
          );
          if (
            !isAvailabilityResponse(resp.data) ||
            !answersEachAskedDevice(resp.data.devices, device_ids)
          ) {
            throw new Error("Unusable availability answer");
          }
          return resp.data.devices;
        }),
      ),
    signal,
  );
  return answers.flat();
}

/**
 * The availability of `request`'s devices over its window, or no request at
 * all while `request` is null (a dialog with no complete window, or no device
 * to ask about). Keyed under `["reservations"]`, so every reservation
 * mutation reads it again. Not retried: every failure it can meet (a 403,
 * 404, 422, or 503 of RES-AVAIL, or no answer) is the same on a second try,
 * and the dialog offers Retry. The query's signal reaches the requests, so a
 * request whose query lost its last observer (a dialog that moved on to
 * another window or device set, or closed) is aborted. The previous answer is
 * kept as placeholder data while the next window or device set is asked
 * about: Edit devices keeps it on its rows, and `WindowAvailability` shows its
 * checking line instead.
 */
export function useAvailability(request: AvailabilityRequest | null) {
  return useQuery({
    queryKey: ["reservations", "availability", request],
    queryFn: ({ signal }) => fetchAvailability(request!, signal),
    enabled: request !== null && request.device_ids.length > 0,
    retry: false,
    placeholderData: keepPreviousData,
  });
}

// --- The holder's long-running test declaration (issue #1943) ---------------
// Owner only, PENDING or ACTIVE only (RES-LONGRUN-1, RES-LONGRUN-2). Each answer
// is the stored reservation, written into the reservation's own cache entry
// before the mutation settles, so the detail modal shows it (and the Clear it
// offers is gone after a clear) while the lists are read again without waiting.

async function declareLongRunning({
  id,
  note,
}: {
  id: string;
  note: string | null;
}): Promise<Reservation> {
  const body: LongRunningDeclaration = { note };
  const resp = await apiClient.put<Reservation>(`/reservations/${id}/long-running`, body);
  return resp.data;
}

async function clearLongRunning(id: string): Promise<Reservation> {
  const resp = await apiClient.delete<Reservation>(`/reservations/${id}/long-running`);
  return resp.data;
}

export const LONG_RUNNING_CLEAR_ANSWER_LOST_TEXT =
  "No usable answer came back, so the long-running test may have been cleared. Check the list before trying again.";

export function useDeclareLongRunning() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: declareLongRunning,
    onSuccess: (updated) => {
      queryClient.setQueryData<Reservation>(["reservations", updated.id], updated);
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
      toast.success("Long-running test saved");
    },
    onError: (err) => {
      toastWriteFailure(
        err,
        answerLostText("the long-running test may have been saved", "the reservation"),
        "Failed to save the long-running test",
      );
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
  });
}

export function useClearLongRunning() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: clearLongRunning,
    onSuccess: (updated) => {
      queryClient.setQueryData<Reservation>(["reservations", updated.id], updated);
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
      toast.success("Long-running test cleared");
    },
    // The route answers its 401 and 422 before its one UPDATE, a 409 or 404 after
    // it only when the UPDATE changed nothing, and has no 503 of its own, so the
    // shared removal rule holds (issue #1782).
    onError: (err) => {
      toastWriteFailure(err, LONG_RUNNING_CLEAR_ANSWER_LOST_TEXT, "Failed to clear the long-running test");
      readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] });
    },
  });
}

// --- Lab purpose classification (issue #646 phase 1) -----------------------
// The taxonomy is server-configured (default list, or its PURPOSE_CATEGORIES
// env override), so it is fetched rather than hardcoded and cached with a
// long staleTime since it changes only on a backend redeploy. The PATCH is
// owner-or-admin gated server-side and allowed in any reservation status,
// including terminal ones; callers that need an optimistic update with
// revert-on-error (ReservationDetailModal) drive that from `mutateAsync`
// themselves rather than from onSuccess/onError here.

async function fetchPurposeCategories(): Promise<PurposeCategoriesResponse> {
  const resp = await apiClient.get<PurposeCategoriesResponse>(
    "/reservations/purpose-categories",
  );
  return resp.data;
}

export function usePurposeCategories() {
  return useQuery({
    queryKey: ["reservations", "purpose-categories"],
    queryFn: fetchPurposeCategories,
    staleTime: 30 * 60 * 1000,
  });
}

async function setPurposeCategory(
  id: string,
  purposeCategory: string | null,
): Promise<Reservation> {
  const resp = await apiClient.patch<Reservation>(`/reservations/${id}/purpose-category`, {
    purpose_category: purposeCategory,
  });
  return resp.data;
}

export function useSetPurposeCategory() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, purposeCategory }: { id: string; purposeCategory: string | null }) =>
      setPurposeCategory(id, purposeCategory),
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] }),
  });
}

// --- Lab purpose classification, admin review (issue #646 phase 2, ADR 0013
// point 10) ------------------------------------------------------------
// The review queue, its accept/dismiss actions, and the backfill trigger.
// Optimistic removal-with-revert on accept/dismiss is owned by the page
// component (PurposeReviewPage), not these hooks, the same split the
// reservation detail modal uses for the phase 1 category PATCH: the hook
// stays a thin mutation, the caller drives the local list state it can see.

export const purposeReviewQueryKey = ["reservations", "admin", "purpose-review"] as const;

async function fetchPurposeReview(
  skip: number,
  limit: number,
  category?: string,
): Promise<PurposeReviewResponse> {
  const resp = await apiClient.get<PurposeReviewResponse>(
    "/reservations/admin/purpose-review",
    { params: { skip, limit, ...(category ? { category } : {}) } },
  );
  return resp.data;
}

export function usePurposeReview(skip: number, limit: number, category?: string) {
  return useQuery({
    queryKey: [...purposeReviewQueryKey, skip, limit, category ?? ""],
    queryFn: () => fetchPurposeReview(skip, limit, category),
    placeholderData: keepPreviousData,
  });
}

async function acceptPurposeSuggestion(
  id: string,
  purposeCategory: string | null,
): Promise<Reservation> {
  const resp = await apiClient.post<Reservation>(
    `/reservations/admin/purpose-review/${id}/accept`,
    { purpose_category: purposeCategory },
  );
  return resp.data;
}

export function useAcceptPurposeSuggestion() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ id, purposeCategory }: { id: string; purposeCategory: string | null }) =>
      acceptPurposeSuggestion(id, purposeCategory),
    onSettled: () => {
      queryClient.invalidateQueries({ queryKey: purposeReviewQueryKey });
      queryClient.invalidateQueries({ queryKey: ["reservations"] });
    },
  });
}

async function dismissPurposeSuggestion(id: string): Promise<Reservation> {
  const resp = await apiClient.post<Reservation>(
    `/reservations/admin/purpose-review/${id}/dismiss`,
  );
  return resp.data;
}

export function useDismissPurposeSuggestion() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => dismissPurposeSuggestion(id),
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: purposeReviewQueryKey }),
  });
}

async function backfillPurposeClassification(): Promise<PurposeBackfillResponse> {
  const resp = await apiClient.post<PurposeBackfillResponse>(
    "/reservations/admin/purpose/backfill",
  );
  return resp.data;
}

export function useBackfillPurposeClassification() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: backfillPurposeClassification,
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: purposeReviewQueryKey }),
  });
}

// --- Reservation fork (ADR 0006, issue #25 P3a) ---------------------------
// The fork endpoints hang off the reservation (owner-or-admin gated) and forward
// to cabling's internal fork routes. Live-edit mode reads, draft-saves, and
// commits the fork here instead of mutating the parent topology, so the parent's
// TopologyVersion history stays byte-for-byte unchanged.

export function forkKey(reservationId: string): (string | undefined)[] {
  return ["reservations", reservationId, "fork"];
}

export async function fetchReservationFork(reservationId: string): Promise<ReservationFork> {
  const resp = await apiClient.get<ReservationFork>(`/reservations/${reservationId}/fork`);
  return resp.data;
}

// The writes of each reservation's fork this tab has sent, or is about to send, and has
// no answer to yet. They outlive the editor that made them: a draft flushed on leaving, a
// Commit or a Restore still under way.
const forkWritesOut = new Map<string, Set<ForkWrite>>();

interface ForkWrite {
  /** The access token held when the write was made, which names its account. */
  sentAs: string | null;
  ended: Promise<void>;
  end: () => void;
}

/** Counts `write` as under way for the fork until it settles; returns it as given. */
export function trackForkWrite<T>(reservationId: string, write: Promise<T>): Promise<T> {
  const out = forkWritesOut.get(reservationId) ?? new Set<ForkWrite>();
  let resolve!: () => void;
  const entry: ForkWrite = {
    sentAs: useAuthStore.getState().accessToken,
    ended: new Promise<void>((done) => (resolve = done)),
    end: () => {
      out.delete(entry);
      resolve();
    },
  };
  forkWritesOut.set(reservationId, out.add(entry));
  write.then(entry.end, entry.end);
  return write;
}

/**
 * Count every write under way for `FORK_RESTORE_TIMEOUT_MS` more at most: the tab signed
 * out or its account changed (`resetOnSignOut`), and an answer that arrives while the
 * write's account is not signed in is dropped (IAM-UI-2), so it would never settle.
 */
export function releaseForkWrites(): void {
  for (const out of forkWritesOut.values()) {
    for (const write of out) setTimeout(write.end, FORK_RESTORE_TIMEOUT_MS);
  }
}

/**
 * Settles, and never rejects, once every write under way at the call for the account
 * signed in then has settled or is no longer counted.
 */
function forkWritesSettled(reservationId: string): Promise<unknown> {
  const writes = [...(forkWritesOut.get(reservationId) ?? [])];
  return Promise.all(writes.filter((w) => isSignedInAs(w.sentAs)).map((w) => w.ended));
}

// Loose-draft store: no version, no reconcile. Used by the debounced autosave.
export async function putForkCanvas(
  reservationId: string,
  canvasData: CanvasData,
): Promise<ForkCanvasDraftResult> {
  const resp = await trackForkWrite(
    reservationId,
    apiClient.put<ForkCanvasDraftResult>(
      `/reservations/${reservationId}/fork/canvas`,
      {
        canvas_data: canvasData,
        write_order: nextForkWriteOrder(reservationId, canvasData),
        made_from: forkCanvasOrigin(reservationId),
      },
      { limitMs: null },
    ),
  );
  return resp.data;
}

// Reconcile-on-save: appends a fork version and returns the released/built delta. `over` is
// the newer version the person was shown and chose to replace (TOPO-UIFORK-20).
export async function saveReservationFork(
  reservationId: string,
  canvasData: CanvasData,
  over?: number,
): Promise<ForkSaveResult> {
  const resp = await apiClient.post<ForkSaveResult>(
    `/reservations/${reservationId}/fork/save`,
    {
      canvas_data: canvasData,
      write_order: nextForkWriteOrder(reservationId, canvasData),
      made_from: forkCanvasOrigin(reservationId, over),
    },
    { limitMs: null },
  );
  return resp.data;
}

/**
 * The reservation's fork. The read creates the fork of an ACTIVE reservation
 * that has none (RES-FORK-5), from its current devices and the topology's
 * current version. With `whileRefused` (the Wiring tab of a reservation that
 * shows a wiring refusal the server does not retry, RES-FORK-21) that create
 * is asked once per mount: no retry and no refetch on focus or reconnect, so
 * a refusal that still holds costs one request each time the tab opens. A
 * read that succeeds then means the fork now exists, so the reservation and
 * its wiring rows are read again and the refusal clears.
 */
export function useReservationFork(
  reservationId: string | null | undefined,
  options?: { whileRefused?: boolean },
) {
  const queryClient = useQueryClient();
  const whileRefused = !!options?.whileRefused;
  const query = useQuery({
    queryKey: forkKey(reservationId ?? ""),
    queryFn: () => fetchReservationFork(reservationId!),
    enabled: !!reservationId,
    ...(whileRefused ? { retry: false, refetchOnWindowFocus: false, refetchOnReconnect: false } : {}),
  });
  const { isSuccess, dataUpdatedAt } = query;
  useEffect(() => {
    if (!reservationId || !whileRefused || !isSuccess) return;
    // Exact: the fork's own key sits under the reservation's, and must not be read again.
    readAgainWithoutWaiting(queryClient, { queryKey: ["reservations", reservationId], exact: true });
    readAgainWithoutWaiting(queryClient, { queryKey: wiringStatusKey(reservationId) });
  }, [reservationId, whileRefused, isSuccess, dataUpdatedAt, queryClient]);
  return query;
}

/**
 * The fork as the live editor opens it: read by this mount of the page, and never a copy
 * from before it (TOPO-UIFORK-16). A draft PUT and a Commit do not say which stored draft
 * they were made from, so an edit of an older copy would be stored over it with no refusal.
 *
 * The query is this mount's own, so neither a cached answer nor a read that an earlier
 * visit left under way can stand in for it. The first read waits for that visit's writes,
 * for at most `FORK_RESTORE_TIMEOUT_MS`, and fails when they have not settled by then: it
 * could answer with the draft from before them. The key sits under `forkKey`, so what
 * makes the fork stale reaches it.
 */
export function useReservationForkToEdit(reservationId: string | null) {
  const [mount] = useState(genId);
  const [earlierWrites] = useState(() => forkWritesSettled(reservationId ?? ""));
  return useQuery({
    queryKey: [...forkKey(reservationId ?? ""), "editor", mount],
    queryFn: async () => {
      await forTheAccountSignedIn(() =>
        withClientTimeout(FORK_RESTORE_TIMEOUT_MS, (bound) =>
          Promise.race([earlierWrites, rejectOnAbort(bound)]),
        ),
      );
      return fetchReservationFork(reservationId!);
    },
    enabled: !!reservationId,
    gcTime: 0,
  });
}

export function useSaveReservationFork() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      reservationId,
      canvasData,
      over,
    }: {
      reservationId: string;
      canvasData: CanvasData;
      over?: number;
    }) => saveReservationFork(reservationId, canvasData, over),
    onSuccess: (_result, { reservationId }) => {
      // Refresh the fork so the History version list and status reflect the new
      // version. The canvas is NOT reloaded (the editor guards re-init), so an
      // in-progress edit is never stomped by the refetch.
      queryClient.invalidateQueries({ queryKey: forkKey(reservationId) });
    },
  });
}

// --- Fork version preview, diff, and restore (ADR 0006 addendum, issue #622) ---
// Restore is restore-TO-DRAFT, never restore-and-reconcile, and (contract
// revised 2026-08-28) never itself appends a fork_versions row: it copies a
// past version's canvas onto the fork's draft and sets
// ReservationFork.draft_restored_from_id, so the "restored" marker
// (ForkVersionSummary.restored_from_id) only shows up on the NEW version the
// user's next Save creates. Nothing is wired until that Save. Preview and
// diff are both read-only renders of already-fetched version snapshots; diff
// is computed client-side (lib/forkDiff.ts).

export function forkVersionKey(
  reservationId: string,
  versionId: string | null | undefined,
): (string | undefined)[] {
  return ["reservations", reservationId, "fork", "versions", versionId ?? undefined];
}

export async function fetchForkVersion(
  reservationId: string,
  versionId: string,
): Promise<ForkVersionDetail> {
  const resp = await apiClient.get<ForkVersionDetail>(
    `/reservations/${reservationId}/fork/versions/${versionId}`,
  );
  return resp.data;
}

/**
 * The client-side limit on each of a fork restore's two waits: what it waits for
 * before it is sent (`useForkVersionPreview`), and its own answer. The editor is
 * read-only meanwhile, so neither may go on without end (TOPO-UIFORK-6).
 */
export const FORK_RESTORE_TIMEOUT_MS = 15000;

// A restore with no answer within the bound fails as one that got no answer. The
// request is aborted then, so one still waiting on a token refresh is never sent.
export async function restoreForkVersion(
  reservationId: string,
  versionId: string,
): Promise<ForkVersionRestoreResult> {
  const resp = await withClientTimeout(FORK_RESTORE_TIMEOUT_MS, (bound) =>
    Promise.race([
      apiClient.post<ForkVersionRestoreResult>(
        `/reservations/${reservationId}/fork/versions/${versionId}/restore`,
        {
          write_order: nextForkWriteOrder(reservationId, null),
          made_from: forkCanvasOrigin(reservationId),
        },
        { signal: bound },
      ),
      rejectOnAbort(bound),
    ]),
  );
  return resp.data;
}

export function useForkVersion(
  reservationId: string | null | undefined,
  versionId: string | null | undefined,
) {
  return useQuery({
    queryKey: forkVersionKey(reservationId ?? "", versionId),
    queryFn: () => fetchForkVersion(reservationId!, versionId!),
    enabled: !!reservationId && !!versionId,
    // A saved version's canvas_data is immutable, so this response never
    // needs a background refetch.
    staleTime: Infinity,
  });
}

export const FORK_RESTORE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the draft may have been replaced with the restored version. Reload the page before editing to see the stored draft.";

export const FORK_RESTORED_TEXT =
  "Draft replaced with the restored version. Nothing is wired until you Save.";

/** Restores a version onto the draft; `doneText` is said in place of the usual words once it
 * is stored. */
export function useRestoreForkVersion(reservationId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ versionId }: { versionId: string; doneText?: string }) =>
      restoreForkVersion(reservationId, versionId),
    // Never paused for the network: a paused restore would hold the editor past the
    // bound and go out later, unasked. The caller sends none while offline.
    networkMode: "always",
    onSuccess: (_result, { doneText }) => {
      // The fork's draft canvas_data AND draft_restored_from_id changed
      // server-side (no new version yet: that lands on the next Save); refresh
      // so the panel's "Draft restored from vN (unsaved)" chip picks it up.
      // The caller is responsible for loading the restored canvas into the
      // editor (this response carries no canvas payload; see
      // ForkVersionRestoreResult).
      queryClient.invalidateQueries({ queryKey: forkKey(reservationId) });
      toast.success(doneText ?? FORK_RESTORED_TEXT);
    },
    // The route answers 503 for a cabling 5xx or a lost cabling answer, both
    // of which may follow a restore cabling made, so only a 4xx means the
    // draft is unchanged (REFUSES_WITH_4XX_ONLY, issue #1782), or a 503 that
    // says so (forkWriteMayBeStored). The fork is
    // read again whatever the failure, without making the message wait, so
    // the panel's restored-draft chip shows what is stored.
    onError: (err) => {
      toastWriteFailure(
        err,
        FORK_RESTORE_ANSWER_LOST_TEXT,
        "Failed to restore version",
        forkWriteMayBeStored,
      );
      readAgainWithoutWaiting(queryClient, { queryKey: forkKey(reservationId) });
    },
  });
}

// --- The devices an admin may add for another owner (issue #2169) ----------
// The save judges an admin's add to another user's reservation for its owner
// (RES-PATCH-7, RES-FORK-4); this read answers with the judge's own set, so the
// page can mark what the save would refuse (RES-PATCH-16).

export function ownerDeviceAccessKey(reservationId: string): string[] {
  return ["reservations", reservationId, "owner-device-access"];
}

/**
 * Whether an added device is judged, and against which ids. An answer that is
 * neither `{judged: false}` nor `{judged: true}` with a list of id strings is a
 * failed read, so nothing is ever marked from an answer the page cannot read.
 */
export async function fetchOwnerDeviceAnswer(reservationId: string): Promise<OwnerDeviceAnswer> {
  const resp = await apiClient.get<OwnerDeviceAccessResponse | null>(
    `/reservations/${reservationId}/owner-device-access`,
  );
  // Read as unknown: the answer is checked here, field by field.
  const judged: unknown = resp.data?.judged;
  const ids: unknown = resp.data?.device_ids;
  if (judged === false) return { judged: false };
  if (judged !== true || !isStringList(ids)) {
    throw new Error("owner device access answer is not readable");
  }
  return { judged: true, visible: new Set(ids as string[]) };
}

/**
 * Asks nothing while the id is null. The answer is not kept once nothing shows
 * it (`gcTime: 0`) and is read again when the window regains focus
 * (`staleTime: 0`), so a mark does not outlive a change to the owner's device
 * groups for long.
 */
export function useOwnerDeviceAnswer(reservationId: string | null) {
  return useQuery({
    queryKey: ownerDeviceAccessKey(reservationId ?? ""),
    queryFn: () => fetchOwnerDeviceAnswer(reservationId!),
    enabled: reservationId !== null,
    staleTime: 0,
    gcTime: 0,
  });
}

// --- Layered per-connection wiring status (ADR 0007 / ADR 0009) ------------
// After a fork save reconciles the intended wiring, execution applies each layer
// (L1 cross-connects, L2 VLAN memberships, L3 route pins) and records
// per-connection applied state, each row tagged with `layer`. These
// owner-or-admin gated endpoints proxy execution's internal wiring-status and
// retry surface so the reservation detail can show which rows landed, which
// FAILED, and (for ACTIVE reservations) reattempt the hardware-retryable ones.

export function wiringStatusKey(reservationId: string): (string | undefined)[] {
  return ["reservations", reservationId, "wiring-status"];
}

async function fetchReservationWiringStatus(
  reservationId: string,
): Promise<WiringStatusResponse> {
  const resp = await apiClient.get<WiringStatusResponse>(
    `/reservations/${reservationId}/wiring-status`,
  );
  return resp.data;
}

export async function retryReservationWiring(
  reservationId: string,
): Promise<WiringRetryResponse> {
  const resp = await apiClient.post<WiringRetryResponse>(
    `/reservations/${reservationId}/wiring/retry`,
    undefined,
    { limitMs: LONG_WRITE_LIMIT_MS },
  );
  return resp.data;
}

/**
 * The Wiring tab's rows. With a `poll` context it refreshes while
 * `wiringInFlightSince` says work is in flight (issue #1331): the reservation
 * itself is in flight, a row is `in_progress` or has a status outside
 * `WIRING_ROW_STATUSES_AT_REST`, or a saved fork version is newer than the one
 * execution last applied; every `STATUS_POLL_INTERVAL_MS`, and every
 * `STATUS_POLL_SLOW_INTERVAL_MS` once all of it is older than
 * `STATUS_POLL_STALE_THRESHOLD_MS`. A row carries no timestamp for its status,
 * so the hook remembers when it first saw the rows in flight; that memory
 * survives refetches, and resets when the rows come to rest or the
 * reservation id changes.
 */
export function useReservationWiringStatus(
  reservationId: string | null | undefined,
  poll?: WiringPollContext,
) {
  const [rowsSeenInFlight] = useState(() => new FirstSeenInFlight());
  const id = reservationId ?? "";
  return useQuery({
    queryKey: wiringStatusKey(id),
    queryFn: () => fetchReservationWiringStatus(reservationId!),
    enabled: !!reservationId,
    refetchInterval: poll
      ? pollWhileInFlight((wiring: WiringStatusResponse) =>
          wiringInFlightSince(wiring, poll, rowsSeenInFlight.since(id, wiringRowsInFlight(wiring))),
        )
      : false,
  });
}

// Summarize a retry response's per-connection outcomes into the counts the endpoint
// reports for the toast. Every outcome is counted so the parts always sum to
// results.length (ADR 0009 phase 3, issue #369: released and superseded were previously
// dropped, and frozen is new for ended-reservation build rows; issue #817 adds
// in_progress for a row the background retry channel was already driving).
export function summarizeWiringRetry(result: WiringRetryResponse): {
  reconnected: number;
  released: number;
  superseded: number;
  still_failed: number;
  not_retryable: number;
  frozen: number;
  in_progress: number;
} {
  const counts = {
    reconnected: 0,
    released: 0,
    superseded: 0,
    still_failed: 0,
    not_retryable: 0,
    frozen: 0,
    in_progress: 0,
  };
  for (const r of result.results) {
    if (r.outcome === "reconnected") counts.reconnected += 1;
    else if (r.outcome === "released") counts.released += 1;
    else if (r.outcome === "superseded") counts.superseded += 1;
    else if (r.outcome === "still_failed") counts.still_failed += 1;
    else if (r.outcome === "not_retryable") counts.not_retryable += 1;
    else if (r.outcome === "frozen") counts.frozen += 1;
    else if (r.outcome === "in_progress") counts.in_progress += 1;
  }
  return counts;
}

export function useRetryReservationWiring() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (reservationId: string) => retryReservationWiring(reservationId),
    onSuccess: (result, reservationId) => {
      const {
        reconnected,
        released,
        superseded,
        still_failed,
        not_retryable,
        frozen,
        in_progress,
      } = summarizeWiringRetry(result);
      const parts = [
        `${reconnected} reconnected`,
        `${released} released`,
        `${still_failed} still failed`,
        `${not_retryable} not retryable`,
      ];
      // Superseded is rare and frozen is unreachable from the ACTIVE-only button, so
      // show each only when it actually happened to keep the common toast short. The
      // same applies to in_progress (issue #817): the background channel was already
      // retrying those rows, so they are worth naming but usually absent.
      if (superseded > 0) parts.push(`${superseded} superseded`);
      if (frozen > 0) parts.push(`${frozen} frozen`);
      if (in_progress > 0) parts.push(`${in_progress} already retrying`);
      const summary = `Retry complete: ${parts.join(", ")}`;
      if (
        still_failed === 0 &&
        not_retryable === 0 &&
        frozen === 0 &&
        in_progress === 0 &&
        reconnected + released + superseded > 0
      ) {
        toast.success(summary);
      } else {
        // Some rows did not recover; surface it without a hard-error toast so the
        // panel (refreshed below) shows the per-row detail.
        toast(summary);
      }
      // Refresh the panel so the per-connection rows reflect the new state.
      queryClient.invalidateQueries({ queryKey: wiringStatusKey(reservationId) });
    },
    // Reservations answers 503 also when execution took the retry and its answer was lost.
    onError: (err, reservationId) => {
      toastWriteFailure(
        err,
        answerLostText("the retry may have been made", "the wiring rows"),
        "Failed to retry wiring",
        REFUSES_WITH_4XX_ONLY,
      );
      readAgainWithoutWaiting(queryClient, { queryKey: wiringStatusKey(reservationId) });
    },
  });
}

// Narrow an axios error's response detail to the structured port-claim conflict
// (ADR 0006 Decision 4). Returns null for any other shape (a plain-string 409
// such as a non-ACTIVE or ARCHIVED refusal, or a non-409), so the caller can
// branch the conflict dialog from the plain error toast. This body has no
// `error` discriminant key of its own (only `message` + `conflicts`), unlike
// every ADR 0014 shape below, so its `structuredDetail` match checks the
// `conflicts` array directly instead. Issue #1406: the conflict dialog renders
// `message` and each conflict's three ids, so a body passes only when
// `message` is a string or absent and every conflict is an object whose
// `reservation_id`, `device_id`, and `port` are strings, and whose holder
// fields (issue #2068) are all absent, or `owner_name` a string with
// `start_time` and `end_time` instants, and `purpose` (issue #2153) a string,
// null, or absent; any other body (an
// object or list `message`, a null or numeric id, a null entry) answers null
// and the caller shows its fixed fallback instead of throwing mid-render and
// losing the drawing. Every narrower below checks the fields it hands to a
// renderer the same way.
export function forkConflictDetail(err: unknown): ForkConflictDetail | null {
  return structuredDetail<ForkConflictDetail>(
    err,
    409,
    (d) =>
      isOptionalString(d.message) &&
      isListOf(
        d.conflicts,
        (conflict) =>
          hasFields(conflict, { reservation_id: isString, device_id: isString, port: isString }) &&
          (hasFields(conflict, {
            purpose: (v) => v === undefined,
            owner_name: (v) => v === undefined,
            start_time: (v) => v === undefined,
            end_time: (v) => v === undefined,
          }) ||
            hasFields(conflict, {
              purpose: (v) => v === undefined || v === null || isString(v),
              owner_name: isString,
              start_time: isInstantString,
              end_time: isInstantString,
            })),
      ),
  );
}

// Narrow an axios error's response detail to the structured fork
// endpoint-membership 409 (issue #701): a save whose canvas names a device
// outside the reservation's device set. Returns null for any other shape, so
// the caller can branch the device-naming toast from the plain error toast.
export function forkDeviceNotMemberDetail(err: unknown): ForkDeviceNotMemberDetail | null {
  return structuredDetail<ForkDeviceNotMemberDetail>(
    err,
    409,
    (d) => d.error === "fork_device_not_member" && isStringList(d.device_ids),
  );
}

/**
 * Narrows a failed fork save to the 409 of one made from an older version than the newest
 * (TOPO-ORDER-4). Every field the dialog reads has its type, or it is null.
 */
export function forkVersionChangedDetail(err: unknown): ForkVersionChangedDetail | null {
  const isPort = (v: unknown) => v === null || isString(v);
  return structuredDetail<ForkVersionChangedDetail>(
    err,
    409,
    (d) =>
      d.error === "fork_version_changed" &&
      Number.isInteger(d.current_version) &&
      isString(d.current_version_id) &&
      isListOf(d.released_lines, (line) =>
        hasFields(line, { device_a_id: isString, port_a: isPort, device_b_id: isString, port_b: isPort }),
      ) &&
      isListOf(d.released_routes, (route) =>
        hasFields(route, { device_id: isString, destination: isString }),
      ),
  );
}

/**
 * Whether a failed Commit or restore may be stored all the same, now or in a moment: any
 * failure but a 4xx, and but a 503 that carries an `error` of its own, which the server
 * gives only when that request stored nothing. An earlier one may be stored all the same.
 */
export function forkWriteMayBeStored(err: unknown): boolean {
  return (
    REFUSES_WITH_4XX_ONLY(err) &&
    structuredDetail(err, 503, (d) => typeof d.error === "string") === null
  );
}

// Narrow an axios error's response detail to the structured fork-save L3
// gate 409 (ADR 0014, issue #34). Returns null for any other shape, so the
// caller can branch the routing-intent toast/panel-refresh from the plain
// error toast.
export function forkL3IntentInvalidDetail(err: unknown): ForkL3IntentInvalidDetail | null {
  return structuredDetail<ForkL3IntentInvalidDetail>(
    err,
    409,
    (d) => d.error === "l3_intent_invalid" && isListOf(d.invalid_routes, isInvalidRoute),
  );
}

// Narrow an axios error's response detail to the structured fork-save
// malformed-shape 422 (ADR 0014, issue #34 addendum). This means the canvas
// carried a `data.l3` shape the server refused outright, which the Routing
// panel should make impossible to produce, so it is surfaced rather than
// swallowed.
export function forkL3IntentMalformedDetail(err: unknown): ForkL3IntentMalformedDetail | null {
  return structuredDetail<ForkL3IntentMalformedDetail>(
    err,
    422,
    (d) => d.error === "l3_intent_malformed" && isString(d.node_id) && isString(d.message),
  );
}

// Narrow an axios error's response detail to the structured reservation-create
// routing-intent 422 (ADR 0014 phase 2 addendum, issue #34). Returns null for
// any other shape, so the caller can fall back to the existing generic detail
// toast for every other 4xx the create route can return.
export function topologyRoutingIntentInvalidDetail(
  err: unknown,
): TopologyRoutingIntentInvalidDetail | null {
  return structuredDetail<TopologyRoutingIntentInvalidDetail>(
    err,
    422,
    (d) =>
      d.error === "topology_routing_intent_invalid" &&
      isString(d.message) &&
      isListOf(d.invalid_routes, isInvalidRoute),
  );
}

// Narrow an axios error's response detail to the structured 503 the L3
// validation pass fails closed with on an inventory outage (ADR 0014
// Decision 5, issue #34). Review fix F9: replaces two separately-inlined
// checks in TopologyEditorPage.tsx (the plain-save validate catch and the
// fork-save catch), which had already drifted apart in their own null
// guards before this narrower existed.
export function forkL3ConfigUnavailableDetail(err: unknown): ForkL3ConfigUnavailableDetail | null {
  return structuredDetail<ForkL3ConfigUnavailableDetail>(
    err,
    503,
    (d) => d.error === "l3_config_unavailable",
  );
}

// On-demand classify for one reservation (issue #808 endpoint, UI in issue
// #822). A 200 carries the classifier's outcome; the disabled feature (503)
// and the two 409s reject, and the caller narrows them with
// `purposeClassifyRefusal`. Settling always invalidates the reservation
// queries (the Purpose Review list shares the "reservations" key prefix) so a
// new suggestion appears and a stale button disappears without a reload.
export async function classifyPurposeNow(id: string): Promise<PurposeClassifyResponse> {
  const resp = await apiClient.post<PurposeClassifyResponse>(
    `/reservations/admin/purpose-review/${id}/classify`,
    undefined,
    { limitMs: MODEL_LIMIT_MS },
  );
  return resp.data;
}

export function useClassifyPurpose() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => classifyPurposeNow(id),
    // Whatever the outcome, the list is read again, and the read is never
    // returned, so the caller hears the outcome without waiting for it
    // (issues #1782, #1799).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["reservations"] }),
  });
}
