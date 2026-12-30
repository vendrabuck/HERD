import { useCallback } from "react";
import {
  useQuery,
  useQueries,
  useMutation,
  useQueryClient,
  keepPreviousData,
} from "@tanstack/react-query";
import type {
  PathfindResponse,
  PathfindBatchResponse,
  BulkConnectionResult,
  Connection,
  ListedConnection,
  ConnectionCreate,
  ConnectionUpdate,
  SharingChain,
} from "@/types/connection.types";
import type { PaginatedResponse } from "@/types/pagination.types";
import { readAgainWithoutWaiting } from "./readAgain";
import { hasFields, isListOf, isString } from "@/lib/errors";
import { usableAnswer } from "@/lib/removalOutcome";
import { forTheAccountSignedIn } from "@/lib/signedInAccount";
import apiClient, { withClientTimeout } from "./client";
import { fetchAllPages } from "./paging";

async function fetchPaginatedConnections(
  skip = 0,
  limit = 50,
  deviceId?: string,
): Promise<PaginatedResponse<ListedConnection>> {
  const params: Record<string, string | number> = { skip, limit };
  if (deviceId) params.device_id = deviceId;
  const resp = await apiClient.get<PaginatedResponse<ListedConnection>>("/cabling/connections", { params });
  return resp.data;
}

async function createConnection(data: ConnectionCreate): Promise<Connection> {
  const resp = await apiClient.post<Connection>("/cabling/connections", data);
  return usableAnswer(resp.data, (answer) => hasFields(answer, { id: isString }));
}

// Server-side cap on items per bulk request; the UI refuses to submit past it
// rather than letting the whole batch 422 on the boundary.
export const BULK_CONNECTION_LIMIT = 200;

/** One row per item sent, each created or rejected: with a row missing, what was stored is not known. */
function answersEachItem(answer: unknown, count: number): boolean {
  const rows = (answer as Partial<BulkConnectionResult> | null | undefined)?.rows;
  const isRow = (row: unknown) =>
    hasFields(row, {
      index: (value) => Number.isInteger(value),
      status: (value) => value === "created" || value === "rejected",
    });
  if (!isListOf(rows, isRow) || rows.length !== count) return false;
  const answered = new Set((rows as { index: number }[]).map((row) => row.index));
  return Array.from({ length: count }, (_, index) => index).every((index) => answered.has(index));
}

async function createConnectionsBulk(items: ConnectionCreate[]): Promise<BulkConnectionResult> {
  const resp = await apiClient.post<BulkConnectionResult>("/cabling/connections/bulk", { items });
  return usableAnswer(resp.data, (answer) => answersEachItem(answer, items.length));
}

async function deleteConnection(id: string): Promise<void> {
  await apiClient.delete(`/cabling/connections/${id}`);
}

async function fetchConnection(id: string, signal?: AbortSignal): Promise<Connection> {
  const resp = await apiClient.get<Connection>(`/cabling/connections/${id}`, { signal });
  return resp.data;
}

async function fetchSharingChain(id: string, signal?: AbortSignal): Promise<SharingChain> {
  const resp = await apiClient.get<SharingChain>(`/cabling/connections/${id}/sharing-chain`, {
    signal,
  });
  return resp.data;
}

async function updateConnectionSharing({
  id,
  body,
}: {
  id: string;
  body: ConnectionUpdate;
}): Promise<Connection> {
  const resp = await apiClient.patch<Connection>(`/cabling/connections/${id}`, body);
  return resp.data;
}

export function usePaginatedConnections(skip = 0, limit = 50, deviceId?: string) {
  return useQuery({
    queryKey: ["connections", "paginated", skip, limit, deviceId],
    queryFn: () => fetchPaginatedConnections(skip, limit, deviceId),
    placeholderData: keepPreviousData,
  });
}

// Every connection with this device on either side, across all pages (issue
// #1336): port availability and the cabled-to column must see every cable.
export function useDeviceConnections(deviceId: string | undefined) {
  return useQuery({ ...deviceConnections(deviceId ?? ""), enabled: !!deviceId });
}

function deviceConnections(deviceId: string) {
  return {
    queryKey: ["connections", "device", deviceId],
    queryFn: () => fetchAllPages((skip, limit) => fetchPaginatedConnections(skip, limit, deviceId)),
  };
}

/** The limit on the read that shows what a create with no usable answer stored. */
export const CABLES_READ_AGAIN_LIMIT_MS = 15_000;

const isCable = (cable: unknown) =>
  hasFields(cable, { id: isString, device_a_id: isString, port_a: isString, device_b_id: isString, port_b: isString });

/**
 * Reads a device's connections now, for the form that sent a create with no usable
 * answer (issue #2574). Neither an answer in the cache nor a read already under way stands
 * in for this one, so it always asks after the create ended, and Retry asks again also
 * after an answer of another shape or none at all. Fails past its limit, and on an answer
 * that holds anything but connections.
 */
export function useReadDeviceConnections() {
  const queryClient = useQueryClient();
  return useCallback(
    (deviceId: string): Promise<Connection[]> =>
      withClientTimeout(CABLES_READ_AGAIN_LIMIT_MS, async () => {
        const query = deviceConnections(deviceId);
        await queryClient.cancelQueries({ queryKey: query.queryKey, exact: true });
        const cables = await forTheAccountSignedIn(() =>
          queryClient.fetchQuery({ ...query, staleTime: 0 }),
        );
        return usableAnswer(cables, (answer) => isListOf(answer, isCable));
      }),
    [queryClient],
  );
}

export function useCreateConnection() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createConnection,
    networkMode: "always",
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["connections"] }),
  });
}

/**
 * Bulk create. The connections are read again however it ends, as for
 * useCreateConnection: a partly rejected batch created its accepted rows, and one with
 * no usable answer may have created them all (issue #2574).
 */
export function useCreateConnectionsBulk() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createConnectionsBulk,
    networkMode: "always",
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["connections"] }),
  });
}

export function useDeleteConnection() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteConnection,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["connections"] });
    },
    // Whatever the failure, the list is read again, without making the
    // caller's message wait for it (issue #1782).
    onError: () => readAgainWithoutWaiting(queryClient, { queryKey: ["connections"] }),
  });
}

/**
 * The chain a change to this connection's sharing acts on (TOPO-SHARE-9, admin
 * only). Read fresh each time a dialog opens it: the admin confirms what the
 * server answers now, not a copy from minutes ago.
 */
export function useSharingChain(id: string | null) {
  return useQuery({
    queryKey: ["connections", "sharing-chain", id ?? ""],
    queryFn: () => fetchSharingChain(id!),
    enabled: !!id,
    staleTime: 0,
  });
}

/**
 * Every cable of a chain by id, so a confirmation names each one by its
 * devices and ports. One read per cable; a chain holds at most 100.
 */
export function useConnectionsByIds(ids: string[]) {
  return useQueries({
    queries: ids.map((id) => ({
      queryKey: ["connections", "one", id],
      queryFn: () => fetchConnection(id),
    })),
  });
}

/** One chain the page's scan found, with every one of its cables. */
export interface ScannedChain {
  chain: SharingChain;
  cables: Connection[];
}

export interface SharingScan {
  /** Chains that may be shared (or already are), in the order the page lists them. */
  chains: ScannedChain[];
  /** Connections of the page whose chain, or a cable of it, could not be read. */
  failed: number;
}

/** Ends a scan whose page changed: the reason React Query gave the abort. */
function stopIfAborted(signal: AbortSignal | undefined) {
  if (signal?.aborted) throw signal.reason ?? new Error("aborted");
}

/**
 * Which connections of one page lie on a chain that may be shared: the chain
 * of each row is read in turn, skipping a row an earlier chain already holds,
 * so a page asks at most once per chain. A shareable chain's cables that are
 * not on the page are read by id, so the chain can be named in full. A chain
 * that cannot be read counts its row as not checked; a shareable chain with a
 * cable that cannot be read counts every row of the page on that chain. The
 * scan stops at the next read once `signal` is aborted (the page changed or
 * the list was closed), and the abort cancels the read in flight.
 */
export async function scanSharingChains(
  connections: Connection[],
  signal?: AbortSignal,
): Promise<SharingScan> {
  const known = new Map(connections.map((c) => [c.id, c]));
  const covered = new Set<string>();
  const chains: ScannedChain[] = [];
  let failed = 0;
  for (const row of connections) {
    stopIfAborted(signal);
    if (covered.has(row.id)) continue;
    let chain: SharingChain;
    try {
      chain = await fetchSharingChain(row.id, signal);
    } catch {
      stopIfAborted(signal);
      failed += 1;
      continue;
    }
    const onPage = new Set([row.id, ...chain.connection_ids.filter((id) => known.has(id))]);
    covered.add(row.id);
    chain.connection_ids.forEach((id) => covered.add(id));
    if (!chain.shareable) continue;
    try {
      const cables: Connection[] = [];
      for (const id of chain.connection_ids) {
        cables.push(known.get(id) ?? (await fetchConnection(id, signal)));
      }
      chains.push({ chain, cables });
    } catch {
      stopIfAborted(signal);
      failed += onPage.size;
    }
  }
  return { chains, failed };
}

/**
 * The scan of one page's connections; runs only while `enabled`. The key
 * holds each row's sharing and change time as well as its id, so a page
 * list read again after a change starts a new scan from the new rows
 * rather than keeping one made from the rows before it.
 */
export function useSharingScan(connections: Connection[], enabled: boolean) {
  return useQuery({
    queryKey: [
      "connections",
      "sharing-scan",
      connections.map((c) => `${c.id}:${c.sharing}:${c.updated_at ?? ""}`),
    ],
    queryFn: ({ signal }) => scanSharingChains(connections, signal),
    enabled: enabled && connections.length > 0,
  });
}

/**
 * Change the sharing of a connection's whole chain (TOPO-SHARE-7). Whatever
 * the outcome the connections are read again, a failure included, since a
 * refusal can mean the chain changed under the admin.
 */
export function useUpdateConnectionSharing() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateConnectionSharing,
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["connections"] });
    },
    onError: () => readAgainWithoutWaiting(queryClient, { queryKey: ["connections"] }),
  });
}

export interface DevicePair {
  sourceDeviceId: string;
  targetDeviceId: string;
}

// Server-side cap on pairs per batch request (MAX_BATCH_PAIRS in the cabling
// service); pair lists beyond it are split into sequential chunks.
const PATHFIND_BATCH_LIMIT = 2000;

// One POST /cabling/pathfind/batch resolves every pair against a single
// server-side adjacency-graph build (issue #249). Results preserve request
// order, so each chunk's results zip back onto the chunk by index.
async function findPathsBatch(pairs: DevicePair[]): Promise<Map<string, PathfindResponse>> {
  const map = new Map<string, PathfindResponse>();
  for (let i = 0; i < pairs.length; i += PATHFIND_BATCH_LIMIT) {
    const chunk = pairs.slice(i, i + PATHFIND_BATCH_LIMIT);
    const resp = await apiClient.post<PathfindBatchResponse>("/cabling/pathfind/batch", {
      pairs: chunk.map((p) => ({
        source_device_id: p.sourceDeviceId,
        target_device_id: p.targetDeviceId,
      })),
    });
    chunk.forEach((pair, idx) => {
      const result = resp.data.results[idx];
      if (!result) return;
      map.set(`${pair.sourceDeviceId}::${pair.targetDeviceId}`, {
        reachable: result.reachable,
        hop_count: result.hop_count,
        paths: result.paths,
      });
    });
  }
  return map;
}

export function usePathfindPairs(pairs: DevicePair[]) {
  const key = pairs
    .map((p) => `${p.sourceDeviceId}:${p.targetDeviceId}`)
    .sort()
    .join(",");

  return useQuery({
    queryKey: ["pathfind", "pairs", key],
    queryFn: () => findPathsBatch(pairs),
    enabled: pairs.length > 0,
    staleTime: 2 * 60 * 1000,
  });
}
