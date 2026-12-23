import { http, HttpResponse } from "msw";
import { render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import type { ComponentType } from "react";
import { beforeEach, describe, expect, it } from "vitest";
import { MemoryDataRouter } from "../dataRouter";
import { server } from "../mocks/server";
import { createQueryClient } from "@/lib/createQueryClient";
import { ApiTokensPage } from "@/pages/admin/ApiTokensPage";
import { ConnectionsPage } from "@/pages/admin/ConnectionsPage";
import { DeviceGroupDetailPage } from "@/pages/admin/DeviceGroupDetailPage";
import { GrantsPage } from "@/pages/admin/GrantsPage";
import { LdapSyncPage } from "@/pages/admin/LdapSyncPage";
import { PurposeReviewPage } from "@/pages/admin/PurposeReviewPage";
import { useAuthStore } from "@/stores/authStore";

// Issue #2152: an admin page that names a thing from a list shows its name, or
// words while the list is out, after it failed, and when it no longer holds the
// thing. No part of the id is ever the text; it is in the words' tooltip.

const ID = "5c1fa0de-1111-4222-8333-444455556666";
const OTHER = "77777777-1111-4222-8333-444455556666";
const T = "2026-06-01T00:00:00Z";

function page(items: unknown[]) {
  return { items, total: items.length, skip: 0, limit: 50 };
}

interface Place {
  what: string;
  Page: ComponentType;
  /** The answers that put one row naming `ID` on the page. */
  row: Record<string, unknown>;
  /** The list the row's name comes from, and its entry for `ID`. */
  list: string;
  entry: Record<string, unknown>;
  missing: string;
  failed: string;
  kind: string;
}

const GROUP_ENTRY = { id: ID, name: "the-name", description: null, created_by: null, created_at: T };
const USER_ENTRY = {
  id: ID,
  username: "the-name",
  email: "a@example.com",
  is_active: true,
  role: "user",
  created_at: T,
};

const PLACES: Place[] = [
  {
    what: "a mapping's group on LDAP sync",
    Page: LdapSyncPage,
    row: {
      "/api/auth/admin/ldap-sync/status": { auth_method: "ldap" },
      "/api/auth/admin/ldap-sync/mappings": page([
        { id: "m1", group_dn: "cn=x", directory_name: "x", herd_group_id: ID, created_by: null, created_at: T },
      ]),
      "/api/auth/admin/ldap-sync/runs": page([]),
    },
    list: "/api/auth/groups",
    entry: GROUP_ENTRY,
    missing: "Deleted group",
    failed: "Unknown group",
    kind: "Group",
  },
  {
    what: "a grant's group on Grants",
    Page: GrantsPage,
    row: {
      "/api/acl/grants": page([
        { id: "gr1", group_id: ID, resource_type: "secret", resource_id: OTHER, permission: "view", granted_by: null, granted_at: T },
      ]),
      "/api/secrets/secrets": [{ id: OTHER, name: "a-secret" }],
    },
    list: "/api/auth/groups",
    entry: GROUP_ENTRY,
    missing: "Deleted group",
    failed: "Unknown group",
    kind: "Group",
  },
  {
    what: "a permission's user group on a device group",
    Page: DeviceGroupDetailPage,
    row: {
      "/api/inventory/device-groups/:id": {
        id: OTHER,
        name: "Bench",
        description: null,
        created_by: null,
        created_at: T,
        updated_at: T,
        devices: [],
        user_groups: [{ user_group_id: ID, user_group_name: null, assigned_by: null, assigned_at: T }],
      },
      "/api/inventory/devices": page([]),
    },
    list: "/api/auth/groups",
    entry: GROUP_ENTRY,
    missing: "Deleted group",
    failed: "Unknown group",
    kind: "Group",
  },
  {
    what: "a reservation's owner on Purpose review",
    Page: PurposeReviewPage,
    row: {
      "/api/reservations/admin/purpose-review": page([
        {
          reservation_id: "r-1",
          user_id: ID,
          purpose: "soak",
          start_time: T,
          end_time: T,
          status: "COMPLETED",
          purpose_category: null,
          purpose_suggestion: null,
          purpose_suggested_at: T,
          device_count: 1,
        },
      ]),
      "/api/reservations/purpose-categories": { categories: [] },
    },
    list: "/api/auth/users",
    entry: USER_ENTRY,
    missing: "Unknown user",
    failed: "Unknown user",
    kind: "User",
  },
  {
    what: "a token's principal on API tokens",
    Page: ApiTokensPage,
    row: {
      "/api/auth/tokens": [
        {
          id: "t-1",
          name: "ci",
          principal_id: ID,
          role: "user",
          created_by: null,
          expires_at: null,
          last_used_at: null,
          is_active: true,
          created_at: T,
        },
      ],
    },
    list: "/api/auth/users",
    entry: USER_ENTRY,
    missing: "Unknown account",
    failed: "Unknown account",
    kind: "Account",
  },
  {
    what: "a cable's end on Connections",
    Page: ConnectionsPage,
    row: {
      "/api/cabling/connections": page([
        {
          id: "c-1",
          device_a_id: ID,
          port_a: "eth1",
          device_b_id: OTHER,
          port_b: "eth2",
          connection_type: "ethernet",
          sharing: "exclusive",
          notes: null,
          created_by: "admin",
          created_at: T,
          modified_by: null,
          updated_at: null,
        },
      ]),
    },
    list: "/api/inventory/devices",
    entry: { id: ID, name: "the-name" },
    missing: "Unknown device",
    failed: "Unknown device",
    kind: "Device",
  },
];

function show(place: Place, listAnswer: () => Response | Promise<Response>) {
  server.use(
    ...Object.entries(place.row).map(([path, body]) =>
      http.get(path, () => HttpResponse.json(body as Record<string, unknown>)),
    ),
    http.get(place.list, listAnswer),
  );
  const { Page } = place;
  return render(
    <QueryClientProvider client={createQueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryDataRouter initialEntries={[`/x/${OTHER}`]}>
        <Routes>
          <Route path="/x/:id" element={<Page />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  useAuthStore.setState({
    user: { id: "viewer", role: "admin", username: "viewer", email: "v@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

describe.each(PLACES)("$what (issue #2152)", (place) => {
  const states: Array<[string, () => Response | Promise<Response>, string]> = [
    ["while the list is out", () => new Promise<Response>(() => {}), "Loading name"],
    ["after the list failed", () => HttpResponse.json({ detail: "down" }, { status: 503 }), place.failed],
    ["when the list no longer holds it", () => HttpResponse.json(page([])), place.missing],
  ];

  it.each(states)("shows words %s, the id only in their tooltip", async (_state, answer, words) => {
    const { container } = show(place, answer);
    await waitFor(() =>
      expect(
        screen.getAllByText(words).map((el) => el.getAttribute("title")),
      ).toContain(`${place.kind} id ${ID}`),
    );
    expect(container.textContent).not.toContain(ID.slice(0, 4));
  });

  it("shows the name the list holds", async () => {
    const { container } = show(place, () => HttpResponse.json(page([place.entry])));
    await waitFor(() =>
      expect(screen.getAllByText("the-name").some((el) => el.tagName === "SPAN")).toBe(true),
    );
    expect(container.textContent).not.toContain(ID.slice(0, 4));
  });
});

describe("a device group's member the server could not name (issue #2152)", () => {
  it("reads Unknown device in the table and in the transfer list", async () => {
    const place = PLACES[2];
    const { container } = show(
      {
        ...place,
        row: {
          ...place.row,
          "/api/inventory/device-groups/:id": {
            ...(place.row["/api/inventory/device-groups/:id"] as object),
            user_groups: [],
            devices: [{ device_id: ID, device_name: null, template_name: null, added_by: null, added_at: T }],
          },
        },
      },
      () => HttpResponse.json(page([])),
    );
    await waitFor(() =>
      expect(screen.getAllByText("Unknown device")[0]).toHaveAttribute("title", `Device id ${ID}`),
    );
    expect(container.textContent).not.toContain(ID.slice(0, 4));
  });
});
