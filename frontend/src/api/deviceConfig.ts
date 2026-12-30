import { useMutation, useQuery, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import type { PaginatedResponse } from "@/types/pagination.types";
import { LONG_WRITE_LIMIT_MS } from "./boundWrites";
import apiClient from "./client";
import { fetchAllPages, uniqueById } from "./paging";
import { readAgainWithoutWaiting } from "./readAgain";

export interface DeviceConfigVersion {
  id: string;
  device_id: string;
  version_number: number;
  connection_type: string;
  description: string | null;
  created_by: string;
  author_name: string;
  created_at: string;
  restored_from_id: string | null;
  last_apply_run_id: string | null;
}

/** One page of a device's config versions. `current_config_version_id` is the
 * version the device runs, the one the last successful real apply pushed, or null
 * when none was ever applied (issue #2070, CFG-VER-17); inventory sends it on every
 * page. */
export interface DeviceConfigVersionPage extends PaginatedResponse<DeviceConfigVersion> {
  current_config_version_id?: string | null;
}

/** Every config version of a device and the id of the one it runs, or null. */
export interface DeviceConfigHistory {
  versions: DeviceConfigVersion[];
  currentVersionId: string | null;
}

export interface DeviceConfigVersionDetail extends DeviceConfigVersion {
  config: Record<string, unknown>;
}

export interface DeviceConfigDiff {
  version_a: string;
  version_b: string;
  diff: string;
}

export interface DeviceConfigApplyResponse {
  version_id: string;
  run_id: string | null;
  status: string;
  error: string | null;
}

async function fetchVersions(
  deviceId: string,
  skip = 0,
  limit = 50,
): Promise<DeviceConfigVersionPage> {
  const resp = await apiClient.get<DeviceConfigVersionPage>(
    `/inventory/devices/${deviceId}/config-versions`,
    { params: { skip, limit } },
  );
  return resp.data;
}

async function fetchVersion(
  deviceId: string,
  versionId: string,
): Promise<DeviceConfigVersionDetail> {
  const resp = await apiClient.get<DeviceConfigVersionDetail>(
    `/inventory/devices/${deviceId}/config-versions/${versionId}`,
  );
  return resp.data;
}

async function createVersion(
  deviceId: string,
  body: { config: Record<string, unknown>; description?: string },
): Promise<DeviceConfigVersionDetail> {
  const resp = await apiClient.post<DeviceConfigVersionDetail>(
    `/inventory/devices/${deviceId}/config-versions`,
    body,
  );
  return resp.data;
}

async function fetchDiff(
  deviceId: string,
  from: string,
  to: string,
): Promise<DeviceConfigDiff> {
  const resp = await apiClient.get<DeviceConfigDiff>(
    `/inventory/devices/${deviceId}/config-versions/diff`,
    { params: { from, to } },
  );
  return resp.data;
}

async function restoreVersion(
  deviceId: string,
  versionId: string,
  body: { description?: string },
): Promise<DeviceConfigVersionDetail> {
  const resp = await apiClient.post<DeviceConfigVersionDetail>(
    `/inventory/devices/${deviceId}/config-versions/${versionId}/restore`,
    body,
  );
  return resp.data;
}

async function applyVersion(
  deviceId: string,
  versionId: string,
): Promise<DeviceConfigApplyResponse> {
  const resp = await apiClient.post<DeviceConfigApplyResponse>(
    `/inventory/devices/${deviceId}/config-versions/${versionId}/apply`,
    undefined,
    { limitMs: LONG_WRITE_LIMIT_MS },
  );
  return resp.data;
}

export function useDeviceConfigVersions(
  deviceId: string | undefined,
  skip = 0,
  limit = 50,
) {
  return useQuery({
    queryKey: ["devices", deviceId, "config-versions", "list", skip, limit],
    queryFn: () => fetchVersions(deviceId!, skip, limit),
    enabled: !!deviceId,
    placeholderData: keepPreviousData,
  });
}

// Every config version of the device, newest first, across all pages (issue
// #1590), for the configuration history, which lists them all, and the id of the
// version the device runs (issue #2070). The key sits under the "list" prefix
// that create, restore, and apply invalidate. The route orders by
// version_number, unique per device (migration 0023), so the order is total; a
// version saved between two page reads repeats the boundary row on the next
// page, and uniqueById drops the repeat. The current id is the first page's, read
// with the newest rows; a value that is not text (an inventory that does not send
// it) is null, so no row is marked.
export function useAllDeviceConfigVersions(deviceId: string | undefined) {
  return useQuery({
    queryKey: ["devices", deviceId, "config-versions", "list", "all"],
    queryFn: async (): Promise<DeviceConfigHistory> => {
      let currentVersionId: string | null | undefined;
      const versions = uniqueById(
        await fetchAllPages(async (skip, limit) => {
          const page = await fetchVersions(deviceId!, skip, limit);
          if (currentVersionId === undefined) {
            const current = page?.current_config_version_id;
            currentVersionId = typeof current === "string" ? current : null;
          }
          return page;
        }),
      );
      return { versions, currentVersionId: currentVersionId ?? null };
    },
    enabled: !!deviceId,
  });
}

export function useDeviceConfigVersion(
  deviceId: string | undefined,
  versionId: string | undefined,
  // ADR 0014 phase 2 (issue #34) review fix F10: `enabled: false` lets a
  // caller (the Routing panel's Import action) hold this query off until an
  // explicit `refetch()`, so selecting an L3 switch never fetches the full
  // config version body just to learn whether one exists (the cheap
  // versions-list query already answers that). Every other caller is
  // unaffected: omitting `options` keeps the previous always-on behavior.
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: ["devices", deviceId, "config-versions", "detail", versionId],
    queryFn: () => fetchVersion(deviceId!, versionId!),
    enabled: !!deviceId && !!versionId && (options?.enabled ?? true),
  });
}

export function useDeviceConfigDiff(
  deviceId: string | undefined,
  from: string | undefined,
  to: string | undefined,
) {
  return useQuery({
    queryKey: ["devices", deviceId, "config-versions", "diff", from, to],
    queryFn: () => fetchDiff(deviceId!, from!, to!),
    enabled: !!deviceId && !!from && !!to,
  });
}

export function useCreateDeviceConfigVersion(deviceId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (body: { config: Record<string, unknown>; description?: string }) =>
      createVersion(deviceId!, body),
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: ["devices", deviceId, "config-versions", "list"] }),
  });
}

export function useRestoreDeviceConfigVersion(deviceId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ versionId, body }: { versionId: string; body: { description?: string } }) =>
      restoreVersion(deviceId!, versionId, body),
    onSuccess: () => {
      queryClient.invalidateQueries({
        queryKey: ["devices", deviceId, "config-versions", "list"],
      });
    },
    // A failure with no usable answer may follow a stored restore (issue
    // #1813, CFG-UI-4), so the list is read again whatever the failure,
    // without making the outcome wait for it.
    onError: () => {
      readAgainWithoutWaiting(queryClient, {
        queryKey: ["devices", deviceId, "config-versions", "list"],
      });
    },
  });
}

export function useApplyDeviceConfigVersion(deviceId: string | undefined) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (versionId: string) => applyVersion(deviceId!, versionId),
    // A real apply that succeeded moves the device's current version (issue
    // #2070), and a failure with no usable answer may follow one that did, so
    // the list is read again whatever the outcome, without making it wait.
    onSettled: () => {
      readAgainWithoutWaiting(queryClient, {
        queryKey: ["devices", deviceId, "config-versions", "list"],
      });
    },
  });
}
