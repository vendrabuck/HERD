import { useQuery, useMutation, useQueryClient, keepPreviousData } from "@tanstack/react-query";
import type { Node } from "@xyflow/react";
import type {
  Device,
  DeviceBatchResponse,
  DeviceCreate,
  DeviceUpdate,
  DeviceFilters,
} from "@/types/device.types";
import type { PaginatedResponse } from "@/types/pagination.types";
import type { CanvasData, DeviceNodeData } from "@/types/topology.types";
import apiClient, { withClientTimeout } from "./client";
import { fetchAllPages } from "./paging";
import { readAgainWithoutWaiting } from "./readAgain";
import { reservationLabel, sentReservationName } from "@/lib/connectionSharing";
import { detailText, hasFields, responseDetail, RESTORE_BLOCKED_LIST_LIMIT } from "@/lib/errors";
import { isNetworkElement } from "@/lib/canvasNodes";
import { forTheAccountSignedIn } from "@/lib/signedInAccount";

// Query-key factory. Splits the "devices" namespace into list queries (paginated,
// all-names, all filtered, by ids) and detail queries (per-id). Mutations invalidate
// lists as a group while patching the detail cache surgically.
export const deviceKeys = {
  all: ["devices"] as const,
  lists: () => [...deviceKeys.all, "list"] as const,
  paginated: (filters: DeviceFilters | undefined, skip: number, limit: number) =>
    [...deviceKeys.lists(), "paginated", filters, skip, limit] as const,
  allList: (filters: DeviceFilters | undefined) =>
    [...deviceKeys.lists(), "all", filters] as const,
  allNames: () => [...deviceKeys.lists(), "all-names"] as const,
  // Sorted so the key is order-independent: the same id set from two callers
  // shares one cache entry.
  byIds: (ids: string[]) => [...deviceKeys.lists(), "by-ids", [...ids].sort()] as const,
  details: () => [...deviceKeys.all, "detail"] as const,
  detail: (id: string) => [...deviceKeys.details(), id] as const,
};

/** The key every device list is kept under: what a device action reads again (`useReadAfterAction`). */
export const DEVICE_LISTS_KEY = deviceKeys.lists();

async function fetchPaginatedDevices(
  filters?: DeviceFilters,
  skip = 0,
  limit = 50,
): Promise<PaginatedResponse<Device>> {
  const params: Record<string, string | number> = { skip, limit };
  if (filters?.template_id) params.template_id = filters.template_id;
  if (filters?.topology_type) params.topology_type = filters.topology_type;
  if (filters?.status) params.status = filters.status;
  if (filters?.dut_only) params.dut_only = "true";
  if (filters?.search) params.search = filters.search;
  const resp = await apiClient.get<PaginatedResponse<Device>>("/inventory/devices", { params });
  return resp.data;
}

export async function fetchDevice(id: string): Promise<Device> {
  const resp = await apiClient.get<Device>(`/inventory/devices/${id}`);
  return resp.data;
}

// The server caps a batch-fetch request at 500 ids (422 beyond); chunk larger
// canvases into multiple requests rather than tripping the cap.
const DEVICE_BATCH_LIMIT = 500;

// Fetch many devices in one round-trip. Ids the caller cannot see, or that no
// longer exist, are omitted from the response (the server never fails the
// whole batch over one id), matching how the old per-id GET's 404 was treated.
// `signal` aborts the request (hydrateCanvasNodes passes its time bound).
async function fetchDevicesBatch(ids: string[], signal?: AbortSignal): Promise<Device[]> {
  const resp = await apiClient.post<DeviceBatchResponse>(
    "/inventory/devices/batch",
    { device_ids: ids },
    signal ? { signal } : undefined,
  );
  const items: unknown = resp.data?.items;
  // An answer with no list says nothing of the ids; read as "none", it would take their names away.
  if (!Array.isArray(items)) throw new Error("The device batch answer could not be read");
  return items as Device[];
}

// Fetch an arbitrary id set through the batch endpoint, chunked past the
// server cap so the caller never trips it. Ids are deduplicated first; an id
// the server omits (deleted, or not visible to this user) is simply absent
// from the result. Rejects if ANY chunk fails: a partial index is exactly the
// silent-truncation defect this helper exists to prevent (issue #703), so a
// consumer sees an error state rather than a quietly incomplete map. An
// optional `signal` is passed to every chunk's request, so aborting it aborts
// them all.
export async function fetchDevicesByIds(ids: string[], signal?: AbortSignal): Promise<Device[]> {
  const unique = Array.from(new Set(ids));
  if (unique.length === 0) return [];
  const chunks: string[][] = [];
  for (let i = 0; i < unique.length; i += DEVICE_BATCH_LIMIT) {
    chunks.push(unique.slice(i, i + DEVICE_BATCH_LIMIT));
  }
  const results = await Promise.all(chunks.map((chunk) => fetchDevicesBatch(chunk, signal)));
  return results.flat();
}

/**
 * The client-side limit on the inventory batch behind every canvas the editor
 * loads (issue #1659): the same bound as the refresh and login calls. Nothing
 * else on the path sets a timeout (the API client is created without one, and
 * neither the gateway nor the service sets one), and every canvas load waits
 * on this call.
 */
export const HYDRATION_TIMEOUT_MS = 15000;

// Re-fetch each referenced device and rebuild the canvas nodes' device payload
// from inventory, so a topology loaded from persisted data is resilient to thin
// seeded nodes ({ device: { id } } with no name/topology_type) and to devices
// that were renamed/retyped after the canvas was saved. Defense in depth: the
// seed now writes full payloads, but persisted/stale canvases predate that.
//
// A node whose device was deleted or is not visible (omitted from the batch
// response) is kept as-is rather than dropped, so the editor still shows it
// and validation can flag it as missing. A node with no device id (an
// intentional empty/missing-device slot) and a network element node are left
// untouched. All unique ids
// travel in a single POST /inventory/devices/batch (chunked past the server
// cap) instead of one GET per device, and a failed fetch never throws: every
// node just keeps its existing data. The batch is bounded by
// HYDRATION_TIMEOUT_MS: past it the request is aborted, the wait ends (also
// one on a token refresh after a 401), and the batch counts as failed.
export async function hydrateCanvasNodes(data: CanvasData): Promise<CanvasData> {
  const nodes = data.nodes ?? [];

  const ids = Array.from(
    new Set(
      nodes
        .filter((n) => !isNetworkElement(n))
        .map((n) => (n.data as DeviceNodeData | undefined)?.device?.id)
        .filter((id): id is string => typeof id === "string" && id.length > 0),
    ),
  );
  if (ids.length === 0) return data;

  // A failed batch request (outage, 5xx) hydrates nothing but never throws,
  // so every node just keeps its existing data, same as the old per-device
  // catch behavior. The chunking itself lives in fetchDevicesByIds. A batch
  // that has not answered within HYDRATION_TIMEOUT_MS is aborted (issue
  // #1659) and counts as failed, so the canvas load waiting on it goes on
  // with the stored data. The wait is raced with the abort as well: a batch
  // that got a 401 waits on the token refresh in the API client, which the
  // signal does not reach, so aborting the request alone would not end that
  // wait. When that refresh answers after the bound, the batch's retry is
  // never sent, as its signal has fired. The race subscribes to both promises, so the one that loses never
  // rejects unhandled; once the batch settles, the timer is cleared and the
  // abort listener is dropped with its signal.
  // The bound also ends the wait for a dropped answer, so the outcome is passed
  // on only for the account that asked (IAM-UI-19).
  const fetched = await forTheAccountSignedIn(() =>
    withClientTimeout(HYDRATION_TIMEOUT_MS, (signal) =>
      Promise.race([
        fetchDevicesByIds(ids, signal),
        new Promise<never>((_, reject) => {
          signal.addEventListener("abort", () => reject(signal.reason), { once: true });
        }),
      ]),
    ).catch((): Device[] => []),
  );
  const fresh = new Map<string, Device>();
  for (const device of fetched) fresh.set(device.id, device);

  const hydratedNodes = nodes.map((node) => {
    const nodeData = node.data as DeviceNodeData | undefined;
    const id = nodeData?.device?.id;
    // A network element is never a device node, also when it carries a stray
    // `data.device` (older template saves wrote one, issue #1005; cabling's
    // `is_device_node` excludes it the same way). Typing it `deviceNode` would
    // render it as a device and make the loaded canvas read a different node
    // kind from the stored one (issue #1653).
    if (!id || isNetworkElement(node)) return node;
    // Any node backed by a device must render through the custom DeviceNode, so
    // it needs type "deviceNode". Topologies persisted before the seed fix (or
    // any thin save) carry type null, which makes React Flow fall back to its
    // blank default node. Set the discriminator here even when the live device
    // fetch fails, so the node still renders as a DeviceNode with its existing
    // data rather than a blank box.
    const device = fresh.get(id);
    if (!device) return { ...node, type: "deviceNode" } as Node<DeviceNodeData>;
    return {
      ...node,
      type: "deviceNode",
      data: {
        ...nodeData,
        device,
        label: device.name,
        topologyType: device.topology_type,
      },
    } as Node<DeviceNodeData>;
  });

  return { ...data, nodes: hydratedNodes };
}

async function updateDevice({ id, data }: { id: string; data: DeviceUpdate }): Promise<Device> {
  const resp = await apiClient.put<Device>(`/inventory/devices/${id}`, data);
  return resp.data;
}

async function createDevice(data: DeviceCreate): Promise<Device> {
  const resp = await apiClient.post<Device>("/inventory/devices", data);
  return resp.data;
}

// Every device matching `filters`, across all pages, through the shared
// page walker (issue #703, generalized by #1336), so a consumer that must see
// the whole collection is never silently cut at the 500-row page cap.
export async function fetchAllDevices(filters?: DeviceFilters): Promise<Device[]> {
  return fetchAllPages((skip, limit) => fetchPaginatedDevices(filters, skip, limit));
}

// Id to name map over the whole (unfiltered) collection.
async function fetchAllDeviceNames(): Promise<Map<string, string>> {
  const map = new Map<string, string>();
  for (const d of await fetchAllDevices()) map.set(d.id, d.name);
  return map;
}

// `enabled: false` asks nothing (a dialog that is mounted but closed).
export function useAllDeviceNames(options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: deviceKeys.allNames(),
    queryFn: fetchAllDeviceNames,
    staleTime: 5 * 60 * 1000,
    enabled: options?.enabled ?? true,
  });
}

// Every device matching `filters`, across all pages. Use this wherever the
// list feeds a picker or an index that must be complete; usePaginatedDevices
// is for a page the user steps through.
export function useAllDevices(filters?: DeviceFilters) {
  return useQuery({
    queryKey: deviceKeys.allList(filters),
    queryFn: () => fetchAllDevices(filters),
  });
}

// The devices behind a known id set, via the batch endpoint. Disabled (no
// request, `data` undefined) while `ids` is empty.
export function useDevicesByIds(ids: string[]) {
  return useQuery({
    queryKey: deviceKeys.byIds(ids),
    queryFn: () => fetchDevicesByIds(ids),
    enabled: ids.length > 0,
  });
}

export function useDevice(id: string | undefined) {
  return useQuery({
    queryKey: id ? deviceKeys.detail(id) : deviceKeys.details(),
    queryFn: () => fetchDevice(id!),
    enabled: !!id,
  });
}

export function useUpdateDevice() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateDevice,
    onSuccess: (updated) => {
      // Patch the detail cache with the server's response rather than invalidating
      // it, so open detail views update instantly and skip a network round-trip.
      queryClient.setQueryData(deviceKeys.detail(updated.id), updated);
      // Lists (paginated, simple, all-names) may reflect name/status changes.
      queryClient.invalidateQueries({ queryKey: deviceKeys.lists() });
      // The cables carry the names of the devices at their ends (TOPO-CONN-15).
      queryClient.invalidateQueries({ queryKey: ["connections"] });
    },
    onError: (_err, { id }) => {
      readAgainWithoutWaiting(queryClient, { queryKey: deviceKeys.detail(id) });
      readAgainWithoutWaiting(queryClient, { queryKey: deviceKeys.lists() });
    },
  });
}

export function usePaginatedDevices(
  filters?: DeviceFilters,
  skip = 0,
  limit = 50,
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: deviceKeys.paginated(filters, skip, limit),
    queryFn: () => fetchPaginatedDevices(filters, skip, limit),
    placeholderData: keepPreviousData,
    enabled: options?.enabled ?? true,
  });
}

/** Rows one device typeahead asks for; more matches show `MoreMatchesNotice`. */
export const DEVICE_SEARCH_LIMIT = 20;

/**
 * The query behind a device typeahead (issue #1590), rendered by
 * `DeviceSearchResults`: the first DEVICE_SEARCH_LIMIT devices whose name
 * contains the trimmed `term`, fetched only once the term has at least
 * `minLength` characters (and at least one). `active` says whether the
 * typeahead shows its results; an inactive search sends no request.
 */
export function useDeviceSearch(term: string, minLength = 2) {
  const trimmed = term.trim();
  const active = trimmed.length >= Math.max(minLength, 1);
  const query = usePaginatedDevices(
    active ? { search: trimmed } : undefined,
    0,
    DEVICE_SEARCH_LIMIT,
    { enabled: active },
  );
  return { active, query };
}

// Issue #391: inventory's DELETE /devices/{id} 409s with a structured
// {error: "device_in_use", reservation_ids: [...]} detail (no `message` key,
// unlike the fork-save conflict shape), so the generic `detail` string
// extraction elsewhere would toast an unreadable object. Issue #900 adds the
// always-present `transit_reservation_ids`: the subset of reservation_ids that
// hold the device only as a transit hop on live wiring, not as a booked member.
// Issue #940 adds `device_cabled` ({connection_count, connection_ids}): a
// cabling Connection still names the device, checked after device_in_use. The
// admin has to remove the cables first, so the message says so with the count.
// Callers pass the caught error's response detail through this to get a plain
// string instead.

/** The connection count of a `device_cabled` delete refusal, or null for any other error. */
export function deviceCabledCount(err: unknown): number | null {
  const detail = responseDetail(err);
  if (!detail || typeof detail !== "object") return null;
  const { error, connection_count } = detail as { error?: unknown; connection_count?: unknown };
  if (error !== "device_cabled") return null;
  return typeof connection_count === "number" && connection_count >= 0 ? connection_count : 0;
}

/**
 * A reservation whose wiring runs through the device (issue #2153), by the
 * purpose and owner in `transit_reservations`. The delete is an admin's, so a
 * holder with neither, or an older answer without the list, is its short id.
 */
function transitHolderLabel(id: string, named: unknown): string {
  const entry = Array.isArray(named)
    ? (named as unknown[]).find((r) => hasFields(r, { id: (v) => v === id }))
    : undefined;
  return reservationLabel(sentReservationName(entry ?? {}), id);
}

/** The transit holders in one phrase: the first three by name, then how many more. */
function transitHoldersText(ids: unknown[], named: unknown): string {
  const parts = ids
    .slice(0, RESTORE_BLOCKED_LIST_LIMIT)
    .map((id) => transitHolderLabel(String(id), named));
  if (ids.length > parts.length) parts.push(ids.length - parts.length + " more");
  if (parts.length < 3) return parts.join(" and ");
  return parts.slice(0, -1).join(", ") + ", and " + parts[parts.length - 1];
}

export function deleteDeviceErrorMessage(err: unknown): string {
  const detail = responseDetail(err);
  if (typeof detail === "string") return detailText(detail, "Failed to delete device");
  if (detail && typeof detail === "object" && (detail as { error?: string }).error === "device_in_use") {
    const { reservation_ids, transit_reservation_ids, transit_reservations } = detail as {
      reservation_ids?: unknown;
      transit_reservation_ids?: unknown;
      transit_reservations?: unknown;
    };
    const transit = Array.isArray(transit_reservation_ids) ? transit_reservation_ids : [];
    if (transit.length === 0) {
      return "Device is held by an active reservation and cannot be deleted";
    }
    const total = Array.isArray(reservation_ids) ? reservation_ids.length : transit.length;
    const transitText =
      "live wiring for " + transitHoldersText(transit, transit_reservations) + " as a transit hop";
    if (total > transit.length) {
      return "Device is held by an active reservation and carries " + transitText + ", so it cannot be deleted";
    }
    return "Device carries " + transitText + " and cannot be deleted";
  }
  const cabled = deviceCabledCount(err);
  if (cabled !== null) {
    if (cabled === 0) return "Device is still cabled and cannot be deleted. Remove its cables first.";
    const noun = cabled === 1 ? "1 connection" : cabled + " connections";
    return "Device is still cabled (" + noun + ") and cannot be deleted. Remove its cables first.";
  }
  // A 422 list reads as its text; any other shape is the generic sentence.
  return detailText(detail, "Failed to delete device");
}

async function deleteDevice(id: string): Promise<string> {
  await apiClient.delete(`/inventory/devices/${id}`);
  return id;
}

export function useDeleteDevice() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteDevice,
    onSuccess: (deletedId) => {
      queryClient.removeQueries({ queryKey: deviceKeys.detail(deletedId) });
      queryClient.invalidateQueries({ queryKey: deviceKeys.lists() });
      // Only an uncabled device is deleted, so a cable still kept here with its
      // name was removed elsewhere.
      queryClient.invalidateQueries({ queryKey: ["connections"] });
    },
    // Whatever the failure, the lists, the cables, and the device are read
    // again, without making the caller's message wait for them (issue #1782): a
    // device deleted behind a lost answer then reads as not found on its own page.
    onError: (_err, id) => {
      readAgainWithoutWaiting(queryClient, { queryKey: deviceKeys.lists() });
      readAgainWithoutWaiting(queryClient, { queryKey: ["connections"] });
      readAgainWithoutWaiting(queryClient, { queryKey: deviceKeys.detail(id) });
    },
  });
}

/**
 * The Inventory page's Delete Selected (issue #1782): one DELETE per id,
 * settled independently, so one refusal never sinks the rest; no toast per
 * row, the page summarizes the settled results once. A deleted device's
 * detail query is dropped; the lists and the cables are read again whatever
 * the outcome and no read is returned, so the summary does not wait for one.
 */
export function useBulkDeleteDevices() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (ids: string[]) => Promise.allSettled(ids.map((id) => deleteDevice(id))),
    onSuccess: (results, ids) => {
      results.forEach((result, i) => {
        if (result.status === "fulfilled") queryClient.removeQueries({ queryKey: deviceKeys.detail(ids[i]) });
      });
    },
    onSettled: () => {
      readAgainWithoutWaiting(queryClient, { queryKey: deviceKeys.lists() });
      readAgainWithoutWaiting(queryClient, { queryKey: ["connections"] });
    },
  });
}

export function useCreateDevice() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: createDevice,
    onSuccess: (created) => {
      // Seed the detail cache so an immediate navigate-to-detail is instant.
      queryClient.setQueryData(deviceKeys.detail(created.id), created);
    },
    onSettled: () => readAgainWithoutWaiting(queryClient, { queryKey: deviceKeys.lists() }),
  });
}
