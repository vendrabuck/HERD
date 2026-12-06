import type { ReactElement } from "react";
import { fireEvent, screen, within } from "@testing-library/react";
import { http, HttpResponse, type HttpHandler } from "msw";

import { ConnectionsPage } from "@/pages/admin/ConnectionsPage";
import { DeviceGroupsPage } from "@/pages/admin/DeviceGroupsPage";
import { DeviceGroupDetailPage } from "@/pages/admin/DeviceGroupDetailPage";
import { DriversPage } from "@/pages/admin/DriversPage";
import { GrantsPage } from "@/pages/admin/GrantsPage";
import { GroupsPage } from "@/pages/admin/GroupsPage";
import { GroupDetailPage } from "@/pages/admin/GroupDetailPage";
import { HypervisorsPage } from "@/pages/admin/HypervisorsPage";
import { LdapSyncPage } from "@/pages/admin/LdapSyncPage";
import { TemplatesPage } from "@/pages/TemplatesPage";
import { DevicePage } from "@/pages/DevicePage";
import { InventoryPage } from "@/pages/InventoryPage";
import { TopologyPage } from "@/pages/TopologyPage";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { PortsSection } from "@/components/devices/PortsSection";

/**
 * How `removalPages.test.tsx` drives one row of the removal route table
 * through its real page: what the page reads, which read the removal makes it
 * read again (held in the failure cases), the removal request, and the clicks
 * that start it. Keyed `<caller>#<hook>`, as `routeKey` builds it.
 */
export interface PageDriver {
  /** The page under test, and the route it is mounted at. */
  element: () => ReactElement;
  path: string;
  entry: string;
  /** The read the removal makes the page read again; counted, and held in the failure cases. */
  read: { path: string; answer: () => unknown };
  /** Every other read the page makes. */
  others: () => HttpHandler[];
  removal: { method: "delete" | "post" | "put"; path: string; ok: () => Response };
  /** Start the removal through the page's own controls, once the page shows its rows. */
  start: () => Promise<void>;
  /** The page's texts: a refusal with no text of its own, and a failure that may have removed it. */
  fallback: string;
  lost: string;
  /** A bulk action folds its rows; these are its summaries for one selected row. */
  bulk?: { done: string; refusedWithText: (text: string) => string; refusedWithoutText: string };
}

const NOW = "2026-01-01T00:00:00Z";

function page<T>(items: T[]) {
  return { items, total: items.length, skip: 0, limit: 50 };
}

const noContent = () => new HttpResponse(null, { status: 204 });

/** Click the named control in the row that shows `cell`, then the dialog's confirm. */
async function deleteRow(cell: string, dialog: string, control = "Delete", confirm = "Delete") {
  const row = (await screen.findAllByText(cell)).map((el) => el.closest("tr")).find((tr) => tr !== null);
  fireEvent.click(within(row as HTMLElement).getByRole("button", { name: control }));
  const box = await screen.findByRole("dialog", { name: dialog });
  fireEvent.click(within(box).getByRole("button", { name: confirm }));
}

function lostText(what: string, done = "deleted") {
  return `No usable answer came back, so ${what} may have been ${done}. Check the list before trying again.`;
}

const DEVICE_GROUP = {
  id: "dg-1",
  name: "Lab Pool",
  description: null,
  created_by: null,
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
  device_count: 1,
  user_group_count: 1,
};

const DEVICE_GROUP_DETAIL = {
  ...DEVICE_GROUP,
  devices: [{ device_id: "dev-1", device_name: "Router One", added_at: NOW }],
  user_groups: [{ user_group_id: "ug-1", user_group_name: "Network Team", assigned_by: null, assigned_at: NOW }],
};

const USER_GROUP = {
  id: "ug-1",
  name: "Network Team",
  description: null,
  created_by: null,
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
};

const DEVICE = {
  id: "dev-1",
  name: "Router One",
  template_id: "tmpl-1",
  template_name: "Router",
  topology_type: "physical",
  status: "AVAILABLE",
  field_data: {},
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
};

const TEMPLATE = {
  id: "tmpl-1",
  name: "Router",
  template_type: "device",
  driver_id: null,
  driver_name: null,
  driver_sha256: null,
  driver_filename: null,
  connection_type: null,
  hypervisor_id: null,
  exclusive: true,
  icon: null,
  description: null,
  vendor: "",
  model: "",
  part_number: null,
  sections: [],
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
  poll_interval_seconds: null,
};

export const PAGE_DRIVERS: Record<string, PageDriver> = {
  "pages/admin/ConnectionsPage.tsx#useDeleteConnection": {
    element: () => <ConnectionsPage />,
    path: "/admin/connections",
    entry: "/admin/connections",
    read: {
      path: "/api/cabling/connections",
      answer: () =>
        page([
          {
            id: "conn-1",
            device_a_id: "dev-a",
            port_a: "eth-side-a",
            device_b_id: "dev-b",
            port_b: "eth-side-b",
            connection_type: "ethernet",
            notes: null,
            created_by: "admin",
            created_at: NOW,
            modified_by: null,
            updated_at: null,
          },
        ]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/connections/:id", ok: noContent },
    start: () => deleteRow("eth-side-a", "Delete Connection"),
    fallback: "Failed to delete connection",
    lost: lostText("the connection"),
  },
  "pages/admin/DeviceGroupsPage.tsx#useDeleteDeviceGroup": {
    element: () => <DeviceGroupsPage />,
    path: "/admin/device-groups",
    entry: "/admin/device-groups",
    read: { path: "/api/inventory/device-groups", answer: () => page([DEVICE_GROUP]) },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/device-groups/:id", ok: noContent },
    start: () => deleteRow("Lab Pool", "Delete Device Group"),
    fallback: "Failed to delete device group",
    lost: lostText("the device group"),
  },
  "pages/admin/DeviceGroupDetailPage.tsx#useDeleteDeviceGroup": {
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    read: { path: "/api/inventory/device-groups/dg-1", answer: () => DEVICE_GROUP_DETAIL },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/device-groups/:id", ok: noContent },
    start: async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Delete Device Group" }));
      const box = await screen.findByRole("dialog", { name: "Delete Device Group" });
      fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    },
    fallback: "Failed to delete device group",
    lost: lostText("the device group"),
  },
  "pages/admin/DeviceGroupDetailPage.tsx#useBulkRemoveDevices": {
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    read: { path: "/api/inventory/device-groups/dg-1", answer: () => DEVICE_GROUP_DETAIL },
    others: () => [
      http.get("/api/inventory/devices", () => HttpResponse.json(page([DEVICE]))),
    ],
    removal: {
      method: "post",
      path: "/api/inventory/device-groups/:id/devices/bulk-remove",
      ok: () => HttpResponse.json({ removed: 1, not_found: 0 }),
    },
    start: () => transferOut("Router One", "available devices", "Add or Remove Devices"),
    fallback: "Failed to remove devices",
    lost: lostText("the devices", "removed from the group"),
  },
  "pages/admin/DeviceGroupDetailPage.tsx#useBulkRemoveUserGroups": {
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    read: { path: "/api/inventory/device-groups/dg-1", answer: () => DEVICE_GROUP_DETAIL },
    others: () => [http.get("/api/auth/groups", () => HttpResponse.json(page([USER_GROUP])))],
    removal: {
      method: "post",
      path: "/api/inventory/device-groups/:id/permissions/bulk-remove",
      ok: () => HttpResponse.json({ removed: 1, not_found: 0 }),
    },
    start: () => transferOut("Network Team", "available user groups", "Add or Remove Permissions"),
    fallback: "Failed to remove user groups",
    lost: lostText("the user groups", "removed from the device group"),
  },
  "pages/admin/DriversPage.tsx#useDeleteDriver": {
    element: () => <DriversPage />,
    path: "/admin/drivers",
    entry: "/admin/drivers",
    read: {
      path: "/api/inventory/drivers",
      answer: () =>
        page([
          {
            id: "drv-1",
            name: "Lab Driver",
            description: null,
            connection_type: "ssh",
            filename: "lab.zip",
            size_bytes: 10,
            sha256: "abc",
            uploaded_by: "admin",
            supports_dry_run: false,
            supports_vrf: false,
            created_at: NOW,
            updated_at: NOW,
            modified_by: null,
          },
        ]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/drivers/:id", ok: noContent },
    start: () => deleteRow("Lab Driver", "Delete Driver"),
    fallback: "Failed to delete driver",
    lost: lostText("the driver"),
  },
  "pages/admin/GrantsPage.tsx#useDeleteGrant": {
    element: () => <GrantsPage />,
    path: "/admin/grants",
    entry: "/admin/grants",
    read: {
      path: "/api/acl/grants",
      answer: () =>
        page([
          {
            id: "grant-1",
            group_id: "ug-1",
            resource_type: "device",
            resource_id: "00000000-0000-0000-0000-00000000abcd",
            permission: "manage",
            granted_by: null,
            granted_at: NOW,
          },
        ]),
    },
    others: () => [http.get("/api/auth/groups", () => HttpResponse.json(page([USER_GROUP])))],
    removal: { method: "delete", path: "/api/acl/grants/:id", ok: noContent },
    start: () => deleteRow("Network Team", "Delete Grant"),
    fallback: "Failed to delete grant",
    lost: lostText("the grant"),
  },
  "pages/admin/GroupsPage.tsx#useDeleteGroup": {
    element: () => <GroupsPage />,
    path: "/admin/groups",
    entry: "/admin/groups",
    read: { path: "/api/auth/groups", answer: () => page([USER_GROUP]) },
    others: () => [],
    removal: { method: "delete", path: "/api/auth/groups/:id", ok: noContent },
    start: () => deleteRow("Network Team", "Delete Group"),
    fallback: "Failed to delete group",
    lost: lostText("the group"),
  },
  "pages/admin/GroupDetailPage.tsx#useBulkRemoveMembers": {
    element: () => <GroupDetailPage />,
    path: "/admin/groups/:id",
    entry: "/admin/groups/ug-1",
    read: {
      path: "/api/auth/groups/ug-1",
      answer: () => ({
        ...USER_GROUP,
        members: [{ user_id: "u-1", username: "alice", email: "alice@example.com", added_at: NOW }],
      }),
    },
    others: () => [
      http.get("/api/auth/users", () =>
        HttpResponse.json(page([{ id: "u-1", username: "alice", email: "alice@example.com", role: "user" }])),
      ),
    ],
    removal: {
      method: "post",
      path: "/api/auth/groups/:id/members/bulk-remove",
      ok: () => HttpResponse.json({ removed: 1, not_found: 0 }),
    },
    start: () => transferOut("alice", "available users"),
    fallback: "Failed to remove members",
    lost: lostText("the members", "removed from the group"),
  },
  "pages/admin/HypervisorsPage.tsx#useDeleteHypervisor": {
    element: () => <HypervisorsPage />,
    path: "/admin/hypervisors",
    entry: "/admin/hypervisors",
    read: {
      path: "/api/inventory/hypervisors",
      answer: () =>
        page([
          {
            id: "hv-1",
            name: "Lab Cluster",
            description: null,
            endpoint: "https://hv.example.test",
            hypervisor_type: "proxmox",
            secret_id: "sec-1",
            enabled: true,
            device_group_id: null,
            created_at: NOW,
            updated_at: NOW,
            modified_by: null,
          },
        ]),
    },
    others: () => [
      http.get("/api/secrets/secrets", () => HttpResponse.json([])),
      http.get("/api/inventory/device-groups", () => HttpResponse.json(page([]))),
    ],
    removal: { method: "delete", path: "/api/inventory/hypervisors/:id", ok: noContent },
    start: () => deleteRow("Lab Cluster", "Delete Hypervisor"),
    fallback: "Failed to delete hypervisor",
    lost: lostText("the hypervisor"),
  },
  "pages/admin/LdapSyncPage.tsx#useDeleteMapping": {
    element: () => <LdapSyncPage />,
    path: "/admin/ldap-sync",
    entry: "/admin/ldap-sync",
    read: {
      path: "/api/auth/admin/ldap-sync/mappings",
      answer: () =>
        page([
          {
            id: "map-1",
            group_dn: "cn=netops,ou=groups,dc=example,dc=test",
            directory_name: "netops",
            herd_group_id: "ug-1",
            created_by: null,
            created_at: NOW,
          },
        ]),
    },
    others: () => [
      http.get("/api/auth/groups", () => HttpResponse.json(page([USER_GROUP]))),
      http.get("/api/auth/admin/ldap-sync/runs", () => HttpResponse.json(page([]))),
    ],
    removal: { method: "delete", path: "/api/auth/admin/ldap-sync/mappings/:id", ok: noContent },
    start: () => deleteRow("cn=netops,ou=groups,dc=example,dc=test", "Delete mapping"),
    fallback: "Failed to delete mapping",
    lost: lostText("the mapping"),
  },
  "pages/TemplatesPage.tsx#useDeleteTemplate": {
    element: () => <TemplatesPage />,
    path: "/templates",
    entry: "/templates",
    read: { path: "/api/inventory/templates", answer: () => page([TEMPLATE]) },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/templates/:id", ok: noContent },
    start: () => deleteRow("Router", "Delete Template"),
    fallback: "Failed to delete template",
    lost: lostText("the template"),
  },
  "pages/DevicePage.tsx#useDeleteDevice": {
    element: () => <DevicePage />,
    path: "/inventory/:id",
    entry: "/inventory/dev-1",
    read: { path: "/api/inventory/devices/dev-1", answer: () => DEVICE },
    others: () => [http.get("/api/inventory/templates/tmpl-1", () => HttpResponse.json(TEMPLATE))],
    removal: { method: "delete", path: "/api/inventory/devices/:id", ok: noContent },
    start: async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Delete" }));
      const box = await screen.findByRole("dialog");
      fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    },
    fallback: "Failed to delete device",
    lost: lostText("the device"),
  },
  "components/devices/PortsSection.tsx#useDeletePort": {
    element: () => <PortsSection deviceId="dev-1" isAdmin />,
    path: "/inventory/:id",
    entry: "/inventory/dev-1",
    read: {
      path: "/api/inventory/devices/dev-1/ports",
      answer: () => [
          {
            id: "port-1",
            device_id: "dev-1",
            name: "port-under-test",
            template_id: "ptmpl-1",
            template_name: "Port",
            field_data: {},
            created_at: NOW,
            updated_at: NOW,
            modified_by: null,
          },
        ],
    },
    others: () => [http.get("/api/inventory/templates", () => HttpResponse.json(page([])))],
    removal: { method: "delete", path: "/api/inventory/ports/:id", ok: noContent },
    start: () => deleteRow("port-under-test", "Delete Port"),
    fallback: "Failed to delete port",
    lost: lostText("the port"),
  },
  "pages/InventoryPage.tsx#useBulkDeleteDevices": {
    element: () => <InventoryPage />,
    path: "/inventory",
    entry: "/inventory",
    read: { path: "/api/inventory/devices", answer: () => page([DEVICE]) },
    others: () => [http.get("/api/inventory/templates", () => HttpResponse.json(page([TEMPLATE])))],
    removal: { method: "delete", path: "/api/inventory/devices/:id", ok: noContent },
    start: async () => {
      const shown = await screen.findByText("Router One");
      fireEvent.click(within(shown.closest("tr") as HTMLElement).getByRole("checkbox"));
      fireEvent.click(screen.getByRole("button", { name: "Delete Selected" }));
      const box = await screen.findByRole("dialog", { name: "Delete devices" });
      fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    },
    fallback: "",
    lost: "No usable answer came back for 1 device(s), so it may have been deleted. Check the list before trying again.",
    bulk: {
      done: "Deleted 1 device(s)",
      refusedWithText: () => "Deleted 0, failed 1",
      refusedWithoutText: "Deleted 0, failed 1",
    },
  },
  "pages/TopologyPage.tsx#useDeleteTopology": {
    element: () => <TopologyPage />,
    path: "/topology",
    entry: "/topology",
    read: { path: "/api/cabling/topologies", answer: () => page([TOPOLOGY]) },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/topologies/:id", ok: noContent },
    start: () => deleteRow("Spine Leaf Lab", "Delete topology?", "Delete topology Spine Leaf Lab"),
    fallback: "Failed to delete topology",
    lost: lostText("the topology"),
  },
  "pages/TopologyPage.tsx#useBulkDeleteTopologies": {
    element: () => <TopologyPage />,
    path: "/topology",
    entry: "/topology",
    read: { path: "/api/cabling/topologies", answer: () => page([TOPOLOGY]) },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/topologies/:id", ok: noContent },
    start: async () => {
      const shown = await screen.findByText("Spine Leaf Lab");
      fireEvent.click(within(shown.closest("tr") as HTMLElement).getByRole("checkbox"));
      fireEvent.click(screen.getByRole("button", { name: "Delete selected" }));
      const box = await screen.findByRole("dialog", { name: "Delete Topologies" });
      fireEvent.click(within(box).getByRole("button", { name: "Delete 1 topology" }));
    },
    fallback: "",
    lost: "No usable answer came back for 1 topology, so it may have been deleted. Check the list before trying again.",
    bulk: {
      done: "Deleted 1 topology",
      refusedWithText: (text) => `Deleted 0, failed 1: ${text}`,
      refusedWithoutText: "Deleted 0, failed 1",
    },
  },
  "pages/ReservationsPage.tsx#useBulkReservationAction": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: { path: "/api/reservations/", answer: () => page([RESERVATION]) },
    others: () => [],
    removal: { method: "delete", path: "/api/reservations/:id", ok: noContent },
    start: async () => {
      fireEvent.click(await screen.findByRole("checkbox", { name: "Select reservation res-0001" }));
      fireEvent.click(screen.getByRole("button", { name: "Cancel selected" }));
      const box = await screen.findByRole("dialog", { name: "Cancel Reservations" });
      fireEvent.click(within(box).getByRole("button", { name: "Cancel 1 reservation" }));
    },
    fallback: "",
    lost: "No usable answer came back for 1 reservation, so it may have been cancelled. Check the list before trying again.",
    bulk: {
      done: "Cancelled 1 reservation",
      refusedWithText: (text) => `Cancelled 0, failed 1: ${text}`,
      refusedWithoutText: "Cancelled 0, failed 1",
    },
  },
  "pages/ReservationsPage.tsx#useCancelReservation": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: { path: "/api/reservations/", answer: () => page([RESERVATION]) },
    others: () => [],
    removal: { method: "delete", path: "/api/reservations/:id", ok: noContent },
    start: async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Cancel reservation res-0001" }));
      const box = await screen.findByRole("dialog", { name: "Cancel Reservation" });
      fireEvent.click(within(box).getByRole("button", { name: "Cancel reservation" }));
    },
    fallback: "Failed to cancel reservation",
    lost: lostText("the reservation", "cancelled"),
  },
  "pages/ReservationsPage.tsx#useReleaseReservation": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: { path: "/api/reservations/", answer: () => page([RESERVATION]) },
    others: () => [],
    removal: {
      method: "put",
      path: "/api/reservations/:id/release",
      ok: () => HttpResponse.json({ ...RESERVATION, status: "COMPLETED" }),
    },
    start: async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Release reservation res-0001" }));
    },
    fallback: "Failed to release reservation",
    lost: lostText("the reservation", "released"),
  },
};

const TOPOLOGY = {
  id: "topo-1",
  name: "Spine Leaf Lab",
  description: null,
  created_by: "user-1",
  owner_name: "Admin",
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
  node_count: 0,
  edge_count: 0,
};

const RESERVATION = {
  id: "res-0001-0000-0000-0000-000000000000",
  user_id: "user-1",
  device_ids: [],
  topology_id: null,
  topology_type: "physical",
  status: "ACTIVE",
  purpose: "lab work",
  purpose_category: null,
  start_time: NOW,
  end_time: "2026-01-02T00:00:00Z",
  created_at: NOW,
  updated_at: NOW,
};

/**
 * Open the transfer modal when the page has one, check the assigned item, and
 * move it out with the arrow whose title names the available list.
 */
async function transferOut(item: string, availableLabel: string, open?: string) {
  let scope = within(document.body);
  if (open) {
    fireEvent.click(await screen.findByRole("button", { name: open }));
    scope = within(await screen.findByRole("dialog", { name: open }));
  }
  fireEvent.click(await scope.findByText(item));
  fireEvent.click(scope.getByTitle(`Move 1 to ${availableLabel}`));
}
