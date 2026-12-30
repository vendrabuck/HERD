import { useMutation, useQuery, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import toast from "react-hot-toast";
import type {
  TopologyDetail,
  TopologyListItem,
  TopologyCreate,
  TopologySave,
  TopologyVersion,
  TopologyVersionDetail,
  TopologyDiff,
  TopologyValidationResponse,
  RestoreRequest,
} from "@/types/topology.types";
import type { PaginatedResponse } from "@/types/pagination.types";
import type { TopologyOwnerFilter, TopologySortField } from "@/lib/topologyFilters";
import apiClient, { withClientTimeout } from "./client";
import { readAgainWithoutWaiting } from "./readAgain";
import { fetchAllPages, uniqueById } from "./paging";
import {
  errorDetail,
  formatRestoreBlocked,
  formatTopologyInUse,
  restoreBlockedDetail,
  topologyChangedDetail,
  topologyInUseDetail,
  type NameBlocker,
} from "@/lib/errors";
import { AxiosError, type AxiosResponse } from "axios";
import { UNREADABLE_ANSWER_CODE, UNREADABLE_ANSWER_MESSAGE } from "./answerGuard";
import { refusedByReservationLabel } from "@/lib/connectionSharing";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { answerLostText, REFUSES_WITH_4XX_ONLY, toastWriteFailure } from "@/lib/removalOutcome";
import { isStoredCanvas } from "@/lib/topologySaveConflict";

// The list controls the Topologies page sends (issue #958). Every field is
// optional and only a set field becomes a query parameter, so an unset one
// leaves the backend default in force (owner all, updated_at desc).
export interface TopologyListQuery {
  search?: string;
  owner?: TopologyOwnerFilter;
  sortBy?: TopologySortField;
  sortDir?: "asc" | "desc";
}

export function topologyListParams(
  skip: number,
  limit: number,
  query?: TopologyListQuery,
): Record<string, string | number> {
  const params: Record<string, string | number> = { skip, limit };
  if (query?.search) params.search = query.search;
  if (query?.owner) params.owner = query.owner;
  if (query?.sortBy) params.sort_by = query.sortBy;
  if (query?.sortDir) params.sort_dir = query.sortDir;
  return params;
}

async function fetchPaginatedTopologies(
  skip = 0,
  limit = 50,
  query?: TopologyListQuery,
): Promise<PaginatedResponse<TopologyListItem>> {
  const resp = await apiClient.get<PaginatedResponse<TopologyListItem>>("/cabling/topologies", {
    params: topologyListParams(skip, limit, query),
  });
  return resp.data;
}

export async function fetchTopology(id: string): Promise<TopologyDetail> {
  const resp = await apiClient.get<TopologyDetail>(`/cabling/topologies/${id}`);
  return resp.data;
}

/** The topology a write or a read answered, or the error of an unreadable answer (issue #1813). */
function usableTopology(resp: AxiosResponse<TopologyDetail>): TopologyDetail {
  if (isTopologyAnswer(resp.data)) return resp.data;
  throw new AxiosError(UNREADABLE_ANSWER_MESSAGE, UNREADABLE_ANSWER_CODE, resp.config, resp.request);
}

/** A topology the editor can hold: a revision, and a canvas or null. */
export function isTopologyAnswer(data: unknown): data is TopologyDetail {
  if (typeof data !== "object" || data === null) return false;
  const record = data as Record<string, unknown>;
  const canvas = record.canvas_data;
  return (
    typeof record.id === "string" &&
    typeof record.revision === "number" &&
    Number.isInteger(record.revision) &&
    (canvas === null || (typeof canvas === "object" && !Array.isArray(canvas)))
  );
}

/** The longest the reads after a lost answer are waited for: nothing else on the path bounds them. */
export const LOST_WRITE_READ_TIMEOUT_MS = 15000;

/** What a topology write whose answer was lost turned out to be, by reading the topology again. */
export type LostTopologyWrite = { kind: "stored" | "not stored"; topology: TopologyDetail } | { kind: "unread" };

/**
 * THE judgment of a Save or a Restore that got no usable answer: read the topology
 * again and compare its canvas with the one the write sent (`isStoredCanvas`).
 *
 * "stored" when they are equal and, for a Save, the revision moved past
 * `overRevision`, the one it named: a Save that is taken always moves it, so an equal
 * canvas at the old revision is the one from before. A Restore names none, and one that
 * changes nothing moves none (TOPO-EDIT-8). "not stored" is what this one read showed:
 * cabling may store the write after it. "unread" when a read fails, answers no topology,
 * or takes longer than LOST_WRITE_READ_TIMEOUT_MS.
 *
 * The topology is read past the query cache: a cached read already out may have been
 * answered before the write was stored. What to do with the cache is the caller's.
 */
export async function judgeLostTopologyWrite(
  id: string,
  sentCanvas: (signal: AbortSignal) => unknown,
  overRevision?: number,
): Promise<LostTopologyWrite> {
  let topology: TopologyDetail;
  let sent: unknown;
  try {
    [topology, sent] = await withClientTimeout(LOST_WRITE_READ_TIMEOUT_MS, (signal) =>
      Promise.all([
        apiClient.get<TopologyDetail>(`/cabling/topologies/${id}`, { signal }).then(usableTopology),
        sentCanvas(signal),
      ]),
    );
  } catch {
    return { kind: "unread" };
  }
  const moved = overRevision === undefined || topology.revision > overRevision;
  return { kind: moved && isStoredCanvas(topology.canvas_data, sent) ? "stored" : "not stored", topology };
}

/**
 * A Save that got no usable answer and was not found stored. The editor says which
 * (`SAVE_UNCONFIRMED_TEXT`); the hook shows no toast for it.
 */
export class TopologySaveUnconfirmed extends Error {
  constructor(readonly found: Exclude<LostTopologyWrite["kind"], "stored">) {
    super(`The topology save got no usable answer: ${found}`);
    this.name = "TopologySaveUnconfirmed";
  }
}

async function createTopology(data: TopologyCreate): Promise<TopologyDetail> {
  const resp = await apiClient.post<TopologyDetail>("/cabling/topologies", data);
  return resp.data;
}

/**
 * A Save as `useUpdateTopology` takes it: the body, the topology's id, and,
 * from the editor, `adoptsAnswer`. The hook asks it in `onSuccess`, before its
 * cache write; when it answers false (a canvas landed on screen while the Save
 * was out, TOPO-UI-37), the answer is kept out of the topology's cached entry.
 * The editor asks it again once the Save resolves, so the two answers differ
 * only when a landing falls between them; the cache entry is then repaired by
 * the topologies the Save reads again. Neither the id nor `adoptsAnswer` is
 * sent.
 */
export type TopologySaveRequest = TopologySave & { id: string; adoptsAnswer?: () => boolean };

/**
 * Answers the stored topology. A lost answer is part of the Save (TOPO-UI-42): it is
 * judged before the Save settles, so a Save found stored settles as one that was
 * answered, whoever sent it.
 */
async function updateTopology({
  id,
  adoptsAnswer: _adoptsAnswer,
  ...data
}: TopologySaveRequest): Promise<TopologyDetail> {
  try {
    return usableTopology(await apiClient.put<TopologyDetail>(`/cabling/topologies/${id}`, data));
  } catch (err) {
    if (!REFUSES_WITH_4XX_ONLY(err)) throw err;
    const judged = await judgeLostTopologyWrite(id, () => data.canvas_data, data.expected_revision);
    if (judged.kind === "stored") return judged.topology;
    throw new TopologySaveUnconfirmed(judged.kind);
  }
}

async function deleteTopology(id: string): Promise<void> {
  await apiClient.delete(`/cabling/topologies/${id}`);
}

async function cloneTopology({ id, name }: { id: string; name: string }): Promise<TopologyDetail> {
  const resp = await apiClient.post<TopologyDetail>(`/cabling/topologies/${id}/clone`, { name });
  return resp.data;
}

// ADR 0014 phase 2 (issue #34): validates the PERSISTED topology's own
// canvas_data (no request body; the backend reads `topology.canvas_data`
// itself, same as the user-facing route it wraps). Called after a plain
// topology save (never in live-edit/fork mode: a fork save's own 409/422
// already carries `invalid_routes` on refusal, so there is no separate
// proactive check to run there) so a topology with L3 intent gets its
// routing problems surfaced even though the plain PUT save itself never
// gates on them.
export async function validateTopology(id: string): Promise<TopologyValidationResponse> {
  const resp = await apiClient.post<TopologyValidationResponse>(
    `/cabling/topologies/${id}/validate`,
  );
  return resp.data;
}

/** The cache key of one view of the list: `usePaginatedTopologies` with the same arguments. */
export function topologyListKey(skip: number, limit: number, query?: TopologyListQuery) {
  return ["topologies", "paginated", skip, limit, query ?? null] as const;
}

export function usePaginatedTopologies(
  skip = 0,
  limit = 50,
  query?: TopologyListQuery,
) {
  return useQuery({
    queryKey: topologyListKey(skip, limit, query),
    queryFn: () => fetchPaginatedTopologies(skip, limit, query),
    placeholderData: keepPreviousData,
  });
}

// The most ids one list read may name (cabling's TOPOLOGY_LIST_MAX_IDS,
// TOPO-LIST-7); a longer id set is asked in chunks of this size.
export const TOPOLOGY_NAMES_CHUNK = 100;

/**
 * The names of the topologies behind `ids` (issue #2140), through the list
 * route's repeated `id` filter (TOPO-LIST-7): one read per 100 distinct ids,
 * never one per row. An id the answer leaves out has no topology (deleted),
 * so the map does not hold it. An answer whose `items` is not a list of
 * objects with a string `id` and `name`, or that holds an id that was not
 * asked for, fails the read, so a misread never reads as "deleted".
 */
export async function fetchTopologyNames(ids: readonly string[]): Promise<Map<string, string>> {
  const distinct = [...new Set(ids)];
  const chunks: string[][] = [];
  for (let i = 0; i < distinct.length; i += TOPOLOGY_NAMES_CHUNK) {
    chunks.push(distinct.slice(i, i + TOPOLOGY_NAMES_CHUNK));
  }
  const answers = await Promise.all(
    chunks.map(async (chunk) => {
      const params = new URLSearchParams({ limit: String(chunk.length) });
      for (const id of chunk) params.append("id", id);
      const resp = await apiClient.get<{ items?: unknown }>("/cabling/topologies", { params });
      const items = resp.data?.items;
      if (
        !Array.isArray(items) ||
        !items.every(
          (t) =>
            typeof t === "object" &&
            t !== null &&
            typeof (t as { id?: unknown }).id === "string" &&
            typeof (t as { name?: unknown }).name === "string",
        )
      ) {
        throw new Error("The topology names answer could not be read");
      }
      const answered = items as { id: string; name: string }[];
      // A cabling that ignores the `id` filter (one older than TOPO-LIST-7, in
      // a mixed-version deploy) answers its first page of topologies; reading
      // that as the answer would call every asked id it left out deleted.
      const asked = new Set(chunk);
      if (!answered.every((t) => asked.has(t.id))) {
        throw new Error("The topology names answer holds a topology that was not asked for");
      }
      return answered;
    }),
  );
  return new Map(answers.flat().map((t) => [t.id, t.name]));
}

/**
 * The names of the topologies behind `ids`, one read per page of ids (issue
 * #2140). Keyed under "topologies", so a rename, delete, or create anywhere in
 * the app reads them again. Asks nothing while `ids` is empty.
 */
export function useTopologyNames(ids: readonly string[]) {
  const key = [...new Set(ids)].sort();
  return useQuery({
    queryKey: ["topologies", "names", key],
    queryFn: () => fetchTopologyNames(key),
    enabled: key.length > 0,
  });
}

export function useTopology(id: string | undefined) {
  return useQuery({
    queryKey: ["topologies", id],
    queryFn: () => fetchTopology(id!),
    enabled: !!id,
  });
}

export function useCreateTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createTopology,
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["topologies"] }),
    onError: (err) => toastWriteFailure(
        err,
        answerLostText("the topology may have been created", "the Topologies page"),
        "Failed to create topology",
      ),
  });
}

const SAVE_FAILED_FALLBACK = "Failed to save topology";

export function useUpdateTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateTopology,
    // The answer is the stored topology, written into the cache before the Save
    // settles, unless the caller no longer adopts it (issue #1887): the cached
    // entry then keeps what the landing put there. The topologies are read
    // again either way, since the Save was stored.
    onSuccess: (data, { adoptsAnswer }) => {
      queryClient.invalidateQueries({ queryKey: ["topologies"] });
      if (adoptsAnswer?.() ?? true) queryClient.setQueryData(["topologies", data.id], data);
    },
    // Two failures are the editor's to show, so no toast: the precondition's 409
    // (topology_changed, TOPO-EDIT-7), which opens the dialog that offers Reload or
    // Overwrite, and a Save not found stored after its answer was lost.
    onError: (err, { id }) => {
      if (err instanceof TopologySaveUnconfirmed) {
        // The cached topology is from before the Save. An editor still open on it keeps it
        // (what its canvas is compared with); with none open it goes, so that the next
        // editor, which shows the first canvas it is given, reads the topology again.
        queryClient.removeQueries({ queryKey: ["topologies", id], exact: true, type: "inactive" });
        return;
      }
      if (topologyChangedDetail(err)) return;
      // The edit lock's 409 (TOPO-EDIT-4) names the blocking reservations the person may
      // see, as a refused restore does. It never refuses an admin, so no name takes the
      // short id an admin reads.
      const blocked = restoreBlockedDetail(err);
      if (blocked) {
        const nameOf: NameBlocker = (r) => refusedByReservationLabel(r, false);
        toast.error(formatRestoreBlocked(blocked, nameOf, SAVE_FAILED_FALLBACK), {
          className: BREAK_ANYWHERE_CLASS,
        });
      } else toast.error(errorDetail(err, SAVE_FAILED_FALLBACK));
    },
  });
}

export const TOPOLOGY_DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the topology may have been deleted. Check the list before trying again.";

/** A refused topology delete: the in-use reason for the structured 409 (#977), else the server's text. */
function topologyDeleteRefusalText(err: unknown): string {
  const inUse = topologyInUseDetail(err);
  return inUse
    ? `Topology not deleted. ${formatTopologyInUse(inUse)}`
    : errorDetail(err, "Failed to delete topology");
}

export function useDeleteTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteTopology,
    onSuccess: () => readAgainWithoutWaiting(queryClient, { queryKey: ["topologies"] }),
    // cabling refuses with its 401, 403, 404, 409 topology_in_use, 422, and
    // 503 (reservations could not answer) before it deletes, so the shared
    // rule holds (issue #1782). The list is read again whatever the failure,
    // without making the message wait for it.
    onError: (err) => {
      toastWriteFailure(err, TOPOLOGY_DELETE_ANSWER_LOST_TEXT, topologyDeleteRefusalText);
      readAgainWithoutWaiting(queryClient, { queryKey: ["topologies"] });
    },
  });
}

// Multi-select delete (issue #958). There is no bulk endpoint: one DELETE per
// id, settled independently, so one refusal never sinks the rest. No toast per
// row here; the page summarizes the settled results once.
export function useBulkDeleteTopologies() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (ids: string[]) => Promise.allSettled(ids.map((id) => deleteTopology(id))),
    // Every row's failure arrives on the success path (allSettled), so the
    // read is started and never returned: the page's summary does not wait
    // for it (issue #1782).
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["topologies"] }),
  });
}

export function useCloneTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: cloneTopology,
    onSuccess: (data) => {
      queryClient.setQueryData(["topologies", data.id], data);
    },
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["topologies"] }),
    onError: (err) => toastWriteFailure(
        err,
        answerLostText("the copy may have been created", "the Topologies page"),
        "Failed to clone topology",
      ),
  });
}

async function fetchVersions(
  topologyId: string,
  skip = 0,
  limit = 50,
): Promise<PaginatedResponse<TopologyVersion>> {
  const resp = await apiClient.get<PaginatedResponse<TopologyVersion>>(
    `/cabling/topologies/${topologyId}/versions`,
    { params: { skip, limit } },
  );
  return resp.data;
}

export async function fetchVersion(
  topologyId: string,
  versionId: string,
  signal?: AbortSignal,
): Promise<TopologyVersionDetail> {
  const resp = await apiClient.get<TopologyVersionDetail>(
    `/cabling/topologies/${topologyId}/versions/${versionId}`,
    { signal },
  );
  return resp.data;
}

async function fetchVersionDiff(
  topologyId: string,
  a: string,
  b: string,
): Promise<TopologyDiff> {
  const resp = await apiClient.get<TopologyDiff>(
    `/cabling/topologies/${topologyId}/versions/diff`,
    { params: { a, b } },
  );
  return resp.data;
}

async function restoreVersion(
  topologyId: string,
  versionId: string,
  body: RestoreRequest,
): Promise<TopologyDetail> {
  const resp = await apiClient.post<TopologyDetail>(
    `/cabling/topologies/${topologyId}/versions/${versionId}/restore`,
    body,
  );
  return usableTopology(resp);
}

// Every version of the topology, newest first, across all pages (issue
// #1591), for the History panel, which lists them all: nothing prunes
// versions, so a long-lived topology passes any one page. Under the
// ["topologies", id, "versions"] prefix that restore invalidates. The route
// orders by version_number, unique per topology, so the order is total; a save
// that lands between two page reads repeats the boundary row on the next page,
// and uniqueById drops the repeat.
export function useAllTopologyVersions(topologyId: string | undefined) {
  return useQuery({
    queryKey: ["topologies", topologyId, "versions", "all"],
    queryFn: async () =>
      uniqueById(await fetchAllPages((skip, limit) => fetchVersions(topologyId!, skip, limit))),
    enabled: !!topologyId,
  });
}

export function useVersionDiff(
  topologyId: string | undefined,
  a: string | undefined,
  b: string | undefined,
) {
  return useQuery({
    queryKey: ["topologies", topologyId, "versions", "diff", a, b],
    queryFn: () => fetchVersionDiff(topologyId!, a!, b!),
    enabled: !!topologyId && !!a && !!b && a !== b,
  });
}

export function useRestoreVersion(topologyId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ versionId, body }: { versionId: string; body: RestoreRequest }) =>
      restoreVersion(topologyId!, versionId, body),
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ["topologies", topologyId, "versions"] });
      queryClient.setQueryData(["topologies", data.id], data);
      queryClient.invalidateQueries({ queryKey: ["topologies"] });
    },
    // A failure with no usable answer may follow a stored restore (issue #1813),
    // so the version list is read again whatever the failure, without making
    // the editor wait; the editor reads the topology itself (TOPO-UI-11).
    onError: () => {
      readAgainWithoutWaiting(queryClient, { queryKey: ["topologies", topologyId, "versions"] });
    },
  });
}
