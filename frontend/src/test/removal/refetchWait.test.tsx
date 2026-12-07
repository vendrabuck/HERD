import { http, HttpResponse } from "msw";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider, type UseMutationResult, type UseQueryResult } from "@tanstack/react-query";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), { success: vi.fn(), error: vi.fn(), dismiss: vi.fn() }),
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { server } from "../mocks/server";
import { useApiTokens, useRevokeApiToken } from "@/api/apiTokens";
import { useDeleteSecret, useRotateSecretKeys, useSecrets } from "@/api/secrets";
import { useDeleteTopologyTemplate, useTopologyTemplates } from "@/api/topologyTemplates";
import {
  useBulkReservationAction,
  useCancelReservation,
  useClassifyPurpose,
  usePaginatedReservations,
  useReleaseReservation,
} from "@/api/reservations";
import { useBulkDeleteTopologies, useCreateTopology, useDeleteTopology, usePaginatedTopologies } from "@/api/topologies";
import { useBulkDeleteDevices, useDeleteDevice, usePaginatedDevices } from "@/api/inventory";
import { useCreateGrant, useDeleteGrant, useGrants } from "@/api/acl";
import { usePaginatedUsers, useSetUserRole } from "@/api/admin";
import { useDeleteWebhook, useWebhooks } from "@/api/webhooks";

// Issue #1799: no mutation hook makes its caller wait for the list read it
// starts. For each hook class, with the list query active and every read
// after the action held open: the action's failure reaches the caller while
// the read is still out, and a success leaves `isPending` (and resolves
// `mutateAsync`) while the read is still out. The classes: the single
// removals that read again whatever the outcome (the seven hooks the issue
// named, by their single and bulk shapes, the webhook delete, and the four
// whose onError shows the failure itself: the device page's delete, the
// Topologies page's single delete, and the Reservations cancel and release);
// the bulk removals, whose per-row failures arrive on their success path; and
// the creates and updates that read again on success.

type Row = {
  name: string;
  useList: () => UseQueryResult<unknown>;
  useAction: () => UseMutationResult<unknown, unknown, never, unknown>;
  listPath: string;
  listAnswer: unknown;
  request: { method: "get" | "post" | "put" | "patch" | "delete"; path: string };
  ok: () => Response;
  variables: unknown;
  /** A bulk fan-out never rejects: its failures are rows of its answer. */
  bulk?: boolean;
  /** A create or update reads again on success only. */
  successOnly?: boolean;
};

const NOW = "2026-01-01T00:00:00Z";
const empty = { items: [], total: 0, skip: 0, limit: 50 };
const noContent = () => new HttpResponse(null, { status: 204 });

const ROWS: Row[] = [
  {
    name: "useRevokeApiToken",
    useList: useApiTokens,
    useAction: useRevokeApiToken as Row["useAction"],
    listPath: "/api/auth/tokens",
    listAnswer: [],
    request: { method: "delete", path: "/api/auth/tokens/:id" },
    ok: noContent,
    variables: "tok-1",
  },
  {
    name: "useDeleteSecret",
    useList: useSecrets,
    useAction: useDeleteSecret as Row["useAction"],
    listPath: "/api/secrets/secrets",
    listAnswer: [],
    request: { method: "delete", path: "/api/secrets/secrets/:id" },
    ok: noContent,
    variables: "sec-1",
  },
  {
    name: "useRotateSecretKeys",
    useList: useSecrets,
    useAction: useRotateSecretKeys as Row["useAction"],
    listPath: "/api/secrets/secrets",
    listAnswer: [],
    request: { method: "post", path: "/api/secrets/keys/rotate" },
    ok: () => HttpResponse.json({ rotated: 0, version: 2 }),
    variables: undefined,
  },
  {
    name: "useDeleteTopologyTemplate",
    useList: () => useTopologyTemplates(),
    useAction: useDeleteTopologyTemplate as Row["useAction"],
    listPath: "/api/cabling/templates",
    listAnswer: empty,
    request: { method: "delete", path: "/api/cabling/templates/:id" },
    ok: noContent,
    variables: "tmpl-1",
  },
  {
    name: "useClassifyPurpose",
    useList: () => usePaginatedReservations(),
    useAction: useClassifyPurpose as Row["useAction"],
    listPath: "/api/reservations/",
    listAnswer: empty,
    request: { method: "post", path: "/api/reservations/admin/purpose-review/:id/classify" },
    ok: () => HttpResponse.json({ outcome: "suggested" }),
    variables: "res-1",
  },
  {
    name: "useDeleteGrant",
    useList: () => useGrants(),
    useAction: useDeleteGrant as Row["useAction"],
    listPath: "/api/acl/grants",
    listAnswer: empty,
    request: { method: "delete", path: "/api/acl/grants/:id" },
    ok: noContent,
    variables: "grant-1",
  },
  {
    name: "useDeleteWebhook",
    useList: useWebhooks,
    useAction: useDeleteWebhook as Row["useAction"],
    listPath: "/api/v1/webhooks",
    listAnswer: [],
    request: { method: "delete", path: "/api/v1/webhooks/:id" },
    ok: noContent,
    variables: "hook-1",
  },
  {
    // INV-DEL-10: a failed delete reads the device lists again.
    name: "useDeleteDevice",
    useList: () => usePaginatedDevices(),
    useAction: useDeleteDevice as Row["useAction"],
    listPath: "/api/inventory/devices",
    listAnswer: empty,
    request: { method: "delete", path: "/api/inventory/devices/:id" },
    ok: noContent,
    variables: "dev-1",
  },
  {
    name: "useDeleteTopology",
    useList: () => usePaginatedTopologies(),
    useAction: useDeleteTopology as Row["useAction"],
    listPath: "/api/cabling/topologies",
    listAnswer: empty,
    request: { method: "delete", path: "/api/cabling/topologies/:id" },
    ok: noContent,
    variables: "topo-1",
  },
  {
    name: "useCancelReservation",
    useList: () => usePaginatedReservations(),
    useAction: useCancelReservation as Row["useAction"],
    listPath: "/api/reservations/",
    listAnswer: empty,
    request: { method: "delete", path: "/api/reservations/:id" },
    ok: noContent,
    variables: "res-1",
  },
  {
    name: "useReleaseReservation",
    useList: () => usePaginatedReservations(),
    useAction: useReleaseReservation as Row["useAction"],
    listPath: "/api/reservations/",
    listAnswer: empty,
    request: { method: "put", path: "/api/reservations/:id/release" },
    ok: () =>
      HttpResponse.json({
        id: "res-1",
        user_id: "user-1",
        device_ids: [],
        topology_id: null,
        topology_type: "physical",
        status: "COMPLETED",
        purpose: null,
        start_time: NOW,
        end_time: NOW,
        created_at: NOW,
        updated_at: NOW,
      }),
    variables: "res-1",
  },
  {
    name: "useBulkReservationAction",
    useList: () => usePaginatedReservations(),
    useAction: useBulkReservationAction as Row["useAction"],
    listPath: "/api/reservations/",
    listAnswer: empty,
    request: { method: "delete", path: "/api/reservations/:id" },
    ok: noContent,
    variables: { action: "cancel", ids: ["res-1"] },
    bulk: true,
  },
  {
    name: "useBulkDeleteTopologies",
    useList: () => usePaginatedTopologies(),
    useAction: useBulkDeleteTopologies as Row["useAction"],
    listPath: "/api/cabling/topologies",
    listAnswer: empty,
    request: { method: "delete", path: "/api/cabling/topologies/:id" },
    ok: noContent,
    variables: ["topo-1"],
    bulk: true,
  },
  {
    name: "useBulkDeleteDevices",
    useList: () => usePaginatedDevices(),
    useAction: useBulkDeleteDevices as Row["useAction"],
    listPath: "/api/inventory/devices",
    listAnswer: empty,
    request: { method: "delete", path: "/api/inventory/devices/:id" },
    ok: noContent,
    variables: ["dev-1"],
    bulk: true,
  },
  {
    name: "useCreateGrant",
    useList: () => useGrants(),
    useAction: useCreateGrant as Row["useAction"],
    listPath: "/api/acl/grants",
    listAnswer: empty,
    request: { method: "post", path: "/api/acl/grants" },
    ok: () =>
      HttpResponse.json({
        id: "grant-2",
        group_id: "ug-1",
        resource_type: "device",
        resource_id: "dev-1",
        permission: "view",
        granted_by: null,
        granted_at: NOW,
      }),
    variables: { group_id: "ug-1", resource_type: "device", resource_id: "dev-1", permission: "view" },
    successOnly: true,
  },
  {
    name: "useSetUserRole",
    useList: () => usePaginatedUsers(),
    useAction: useSetUserRole as Row["useAction"],
    listPath: "/api/auth/users",
    listAnswer: empty,
    request: { method: "put", path: "/api/auth/users/:id/role" },
    ok: () => HttpResponse.json({ id: "u-1", username: "alice", email: "a@example.com", role: "admin" }),
    variables: { userId: "u-1", role: "admin" },
    successOnly: true,
  },
  {
    name: "useCreateTopology",
    useList: () => usePaginatedTopologies(),
    useAction: useCreateTopology as Row["useAction"],
    listPath: "/api/cabling/topologies",
    listAnswer: empty,
    request: { method: "post", path: "/api/cabling/topologies" },
    ok: () => HttpResponse.json({ id: "topo-2", name: "New", canvas_data: null }),
    variables: { name: "New" },
    successOnly: true,
  },
];

let reads = 0;
let holding = false;
let release: () => void = () => {};
let held: Promise<void> = Promise.resolve();

function setUp(row: Row, answer: () => Response) {
  server.use(
    http.get(row.listPath, async () => {
      reads += 1;
      if (holding) await held;
      return HttpResponse.json(row.listAnswer as never);
    }),
    http[row.request.method](row.request.path, () => answer()),
  );
  const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => ({ list: row.useList(), mutation: row.useAction() }), { wrapper });
}

function holdReads() {
  holding = true;
  held = new Promise<void>((resolve) => {
    release = resolve;
  });
}

beforeEach(() => {
  reads = 0;
  holding = false;
  useAuthStore.setState({
    user: { id: "user-1", role: "admin", username: "admin", email: "admin@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

afterEach(() => release());

describe.each(ROWS.map((row) => [row.name, row] as const))("%s (issue #1799)", (_name, row) => {
  it("a success settles, and leaves isPending, while the read it starts is still held", async () => {
    const { result } = setUp(row, row.ok);
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    const firstReads = reads;
    holdReads();
    await act(async () => {
      await result.current.mutation.mutateAsync(row.variables as never);
    });
    await waitFor(() => expect(result.current.mutation.isPending).toBe(false));
    expect(result.current.mutation.isSuccess).toBe(true);
    await waitFor(() => expect(reads).toBe(firstReads + 1));
    expect(result.current.list.isFetching).toBe(true);
  });

  if (row.successOnly) return;

  it("a failure reaches the caller while the read it starts is still held", async () => {
    const { result } = setUp(row, () => new HttpResponse("Internal Server Error", { status: 500 }));
    await waitFor(() => expect(result.current.list.isSuccess).toBe(true));
    const firstReads = reads;
    holdReads();
    if (row.bulk) {
      let settled: PromiseSettledResult<unknown>[] = [];
      await act(async () => {
        settled = (await result.current.mutation.mutateAsync(row.variables as never)) as PromiseSettledResult<unknown>[];
      });
      expect(settled.map((r) => r.status)).toEqual(["rejected"]);
    } else {
      await act(async () => {
        await expect(result.current.mutation.mutateAsync(row.variables as never)).rejects.toBeTruthy();
      });
    }
    await waitFor(() => expect(reads).toBe(firstReads + 1));
    expect(result.current.list.isFetching).toBe(true);
  });
});
