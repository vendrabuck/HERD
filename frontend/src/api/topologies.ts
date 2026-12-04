import { useMutation, useQuery, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import toast from "react-hot-toast";
import type {
  TopologyDetail,
  TopologyListItem,
  TopologyCreate,
  TopologyUpdate,
  TopologyVersion,
  TopologyVersionDetail,
  TopologyDiff,
  TopologyValidationResponse,
  RestoreRequest,
} from "@/types/topology.types";
import type { PaginatedResponse } from "@/types/pagination.types";
import type { TopologyOwnerFilter, TopologySortField } from "@/lib/topologyFilters";
import apiClient from "./client";
import { fetchAllPages, uniqueById } from "./paging";
import { errorDetail, formatTopologyInUse, topologyInUseDetail } from "@/lib/errors";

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

async function fetchTopology(id: string): Promise<TopologyDetail> {
  const resp = await apiClient.get<TopologyDetail>(`/cabling/topologies/${id}`);
  return resp.data;
}

async function createTopology(data: TopologyCreate): Promise<TopologyDetail> {
  const resp = await apiClient.post<TopologyDetail>("/cabling/topologies", data);
  return resp.data;
}

async function updateTopology({ id, ...data }: TopologyUpdate & { id: string }): Promise<TopologyDetail> {
  const resp = await apiClient.put<TopologyDetail>(`/cabling/topologies/${id}`, data);
  return resp.data;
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

export function usePaginatedTopologies(
  skip = 0,
  limit = 50,
  query?: TopologyListQuery,
) {
  return useQuery({
    queryKey: ["topologies", "paginated", skip, limit, query ?? null],
    queryFn: () => fetchPaginatedTopologies(skip, limit, query),
    placeholderData: keepPreviousData,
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
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["topologies"] }),
    onError: (err) => toast.error(errorDetail(err, "Failed to create topology")),
  });
}

export function useUpdateTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateTopology,
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ["topologies"] });
      queryClient.setQueryData(["topologies", data.id], data);
    },
    onError: (err) => toast.error(errorDetail(err, "Failed to save topology")),
  });
}

export function useDeleteTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteTopology,
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["topologies"] }),
    onError: (err) => {
      const inUse = topologyInUseDetail(err);
      toast.error(
        inUse
          ? `Topology not deleted. ${formatTopologyInUse(inUse)}`
          : errorDetail(err, "Failed to delete topology"),
      );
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
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["topologies"] }),
  });
}

export function useCloneTopology() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: cloneTopology,
    onSuccess: (data) => {
      queryClient.invalidateQueries({ queryKey: ["topologies"] });
      queryClient.setQueryData(["topologies", data.id], data);
    },
    onError: (err) => toast.error(errorDetail(err, "Failed to clone topology")),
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

async function fetchVersion(
  topologyId: string,
  versionId: string,
): Promise<TopologyVersionDetail> {
  const resp = await apiClient.get<TopologyVersionDetail>(
    `/cabling/topologies/${topologyId}/versions/${versionId}`,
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
  return resp.data;
}

export function useTopologyVersions(topologyId: string | undefined, skip = 0, limit = 50) {
  return useQuery({
    queryKey: ["topologies", topologyId, "versions", skip, limit],
    queryFn: () => fetchVersions(topologyId!, skip, limit),
    enabled: !!topologyId,
    placeholderData: keepPreviousData,
  });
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

export function useTopologyVersion(
  topologyId: string | undefined,
  versionId: string | undefined,
) {
  return useQuery({
    queryKey: ["topologies", topologyId, "versions", "detail", versionId],
    queryFn: () => fetchVersion(topologyId!, versionId!),
    enabled: !!topologyId && !!versionId,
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
  });
}
