import type { ReactElement } from "react";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { expect } from "vitest";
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
import { ApiTokensPage } from "@/pages/admin/ApiTokensPage";
import { SecretsPage } from "@/pages/admin/SecretsPage";
import { TopologyTemplatesPage } from "@/pages/TopologyTemplatesPage";
import { WebhooksPage } from "@/pages/admin/WebhooksPage";
import { ApplyJobsPanel } from "@/components/device-config/ApplyJobsPanel";
import { AIApplyConfirmModal } from "@/components/reservations/AIApplyConfirmModal";

/**
 * How `removalPages.test.tsx` drives one row of the removal route table
 * through its real page: what the page reads, which read the removal makes it
 * read again (held in the failure cases and the repeat case), the removal
 * request, and the clicks that start it. Keyed `<caller>#<hook>`, as
 * `routeKey` builds it.
 */
export interface PageDriver {
  /** The page under test, and the route it is mounted at. */
  element: () => ReactElement;
  path: string;
  entry: string;
  /**
   * The read the removal makes the page read again; counted, and held in the
   * failure cases. `answer` is what is stored before the removal, `after`
   * what is stored once the server took it.
   */
  read: { path: string; answer: () => unknown; after: () => unknown };
  /** Every other read the page makes. */
  others: () => HttpHandler[];
  removal: { method: "delete" | "post" | "put"; path: string; ok: () => Response };
  /**
   * Start the removal through the page's own controls, once the page shows
   * its rows. With `repeat`, try the same clicks again at once, as a user
   * would on the view the page shows: a control that is gone or disabled
   * ends the attempt, so a guarded page sends nothing.
   */
  start: (repeat?: boolean) => Promise<void>;
  /** The page has shown that the server took the removal: its success toast, or its confirmation closed. */
  done: { toast: string } | { dialogClosed: string };
  /** The page shows what is stored once the server took it (`read.after`). */
  shown: () => boolean;
  /** The page's texts: a refusal with no text of its own, and a failure that may have removed it. */
  fallback: string;
  lost: string;
  /** A bulk action folds its rows; these are its summaries for one selected row. */
  bulk?: { refusedWithText: (text: string) => string; refusedWithoutText: string };
}

const NOW = "2026-01-01T00:00:00Z";

function page<T>(items: T[]) {
  return { items, total: items.length, skip: 0, limit: 50 };
}

const noContent = () => new HttpResponse(null, { status: 204 });

/**
 * Click the named control in the row that shows `cell`, then the dialog's
 * confirm. In a repeat, a row that is gone, a control that is disabled (its
 * click opens nothing), or no dialog ends the attempt.
 */
async function deleteRow(
  repeat: boolean | undefined,
  cell: string,
  dialog: string,
  control = "Delete",
  confirm = "Delete",
) {
  const cells = repeat ? screen.queryAllByText(cell) : await screen.findAllByText(cell);
  const row = cells.map((el) => el.closest("tr")).find((tr) => tr !== null);
  if (!row) return;
  const button = within(row).queryByRole("button", { name: control });
  if (!button && repeat) return;
  fireEvent.click(button ?? within(row).getByRole("button", { name: control }));
  await confirmIn(repeat, dialog, confirm);
}

/** Click the confirm of the dialog named `dialog`; in a repeat, a dialog that did not open ends the attempt. */
async function confirmIn(repeat: boolean | undefined, dialog: string, confirm: string) {
  const box = repeat ? screen.queryByRole("dialog", { name: dialog }) : await screen.findByRole("dialog", { name: dialog });
  if (!box) return;
  fireEvent.click(within(box).getByRole("button", { name: confirm }));
}

/** Click the control named `name`; in a repeat, a control that is not shown ends the attempt (false). */
async function press(repeat: boolean | undefined, role: "button" | "checkbox", name: string): Promise<boolean> {
  const el = repeat ? screen.queryByRole(role, { name }) : await screen.findByRole(role, { name });
  if (!el) return false;
  fireEvent.click(el);
  return true;
}

/** Tick the checkbox in the row that shows `cell`; in a repeat, a row that is gone ends the attempt (false). */
async function tickRow(repeat: boolean | undefined, cell: string): Promise<boolean> {
  const shown = repeat ? screen.queryByText(cell) : await screen.findByText(cell);
  if (!shown) return false;
  fireEvent.click(within(shown.closest("tr") as HTMLElement).getByRole("checkbox"));
  return true;
}

const gone = (text: string) => () => screen.queryByText(text) === null;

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
      after: () => page([]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/connections/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "eth-side-a", "Delete Connection"),
    done: { toast: "Connection deleted" },
    shown: gone("eth-side-a"),
    fallback: "Failed to delete connection",
    lost: lostText("the connection"),
  },
  "pages/admin/DeviceGroupsPage.tsx#useDeleteDeviceGroup": {
    element: () => <DeviceGroupsPage />,
    path: "/admin/device-groups",
    entry: "/admin/device-groups",
    read: { path: "/api/inventory/device-groups", answer: () => page([DEVICE_GROUP]), after: () => page([]) },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/device-groups/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Lab Pool", "Delete Device Group"),
    done: { toast: "Device group deleted" },
    shown: gone("Lab Pool"),
    fallback: "Failed to delete device group",
    lost: lostText("the device group"),
  },
  "pages/admin/DeviceGroupDetailPage.tsx#useDeleteDeviceGroup": {
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    read: {
      path: "/api/inventory/device-groups/dg-1",
      answer: () => DEVICE_GROUP_DETAIL,
      after: () => HttpResponse.json({ detail: "Device group not found" }, { status: 404 }),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/device-groups/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "button", "Delete Device Group"))) return;
      await confirmIn(repeat, "Delete Device Group", "Delete");
    },
    done: { toast: "Device group deleted" },
    // The page leaves for the list, which this harness does not mount.
    shown: () => screen.queryByRole("button", { name: "Delete Device Group" }) === null,
    fallback: "Failed to delete device group",
    lost: lostText("the device group"),
  },
  "pages/admin/DeviceGroupDetailPage.tsx#useBulkRemoveDevices": {
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    read: {
      path: "/api/inventory/device-groups/dg-1",
      answer: () => DEVICE_GROUP_DETAIL,
      after: () => ({ ...DEVICE_GROUP_DETAIL, device_count: 0, devices: [] }),
    },
    others: () => [
      http.get("/api/inventory/devices", () => HttpResponse.json(page([DEVICE]))),
    ],
    removal: {
      method: "post",
      path: "/api/inventory/device-groups/:id/devices/bulk-remove",
      ok: () => HttpResponse.json({ removed: 1, not_found: 0 }),
    },
    start: (repeat) => transferOut(repeat, "Router One", "available devices", "Add or Remove Devices"),
    done: { toast: "1 device(s) removed" },
    shown: () => inPane("Router One", "Available Devices"),
    fallback: "Failed to remove devices",
    lost: lostText("the devices", "removed from the group"),
  },
  "pages/admin/DeviceGroupDetailPage.tsx#useBulkRemoveUserGroups": {
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    read: {
      path: "/api/inventory/device-groups/dg-1",
      answer: () => DEVICE_GROUP_DETAIL,
      after: () => ({ ...DEVICE_GROUP_DETAIL, user_group_count: 0, user_groups: [] }),
    },
    others: () => [http.get("/api/auth/groups", () => HttpResponse.json(page([USER_GROUP])))],
    removal: {
      method: "post",
      path: "/api/inventory/device-groups/:id/permissions/bulk-remove",
      ok: () => HttpResponse.json({ removed: 1, not_found: 0 }),
    },
    start: (repeat) => transferOut(repeat, "Network Team", "available user groups", "Add or Remove Permissions"),
    done: { toast: "1 user group(s) removed" },
    shown: () => inPane("Network Team", "Available User Groups"),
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
      after: () => page([]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/drivers/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Lab Driver", "Delete Driver"),
    done: { toast: "Driver deleted" },
    shown: gone("Lab Driver"),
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
      after: () => page([]),
    },
    others: () => [http.get("/api/auth/groups", () => HttpResponse.json(page([USER_GROUP])))],
    removal: { method: "delete", path: "/api/acl/grants/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Network Team", "Delete Grant"),
    done: { toast: "Grant deleted" },
    shown: () => screen.queryByRole("button", { name: "Delete" }) === null,
    fallback: "Failed to delete grant",
    lost: lostText("the grant"),
  },
  "pages/admin/GroupsPage.tsx#useDeleteGroup": {
    element: () => <GroupsPage />,
    path: "/admin/groups",
    entry: "/admin/groups",
    read: { path: "/api/auth/groups", answer: () => page([USER_GROUP]), after: () => page([]) },
    others: () => [],
    removal: { method: "delete", path: "/api/auth/groups/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Network Team", "Delete Group"),
    done: { toast: "Group deleted" },
    shown: gone("Network Team"),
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
      after: () => ({ ...USER_GROUP, members: [] }),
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
    start: (repeat) => transferOut(repeat, "alice", "available users"),
    done: { toast: "1 member(s) removed" },
    shown: () => inPane("alice", "Available Users"),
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
      after: () => page([]),
    },
    others: () => [
      http.get("/api/secrets/secrets", () => HttpResponse.json([])),
      http.get("/api/inventory/device-groups", () => HttpResponse.json(page([]))),
    ],
    removal: { method: "delete", path: "/api/inventory/hypervisors/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Lab Cluster", "Delete Hypervisor"),
    done: { toast: "Hypervisor deleted" },
    shown: gone("Lab Cluster"),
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
      after: () => page([]),
    },
    others: () => [
      http.get("/api/auth/groups", () => HttpResponse.json(page([USER_GROUP]))),
      http.get("/api/auth/admin/ldap-sync/runs", () => HttpResponse.json(page([]))),
    ],
    removal: { method: "delete", path: "/api/auth/admin/ldap-sync/mappings/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "cn=netops,ou=groups,dc=example,dc=test", "Delete mapping"),
    done: { toast: "Mapping deleted" },
    shown: gone("cn=netops,ou=groups,dc=example,dc=test"),
    fallback: "Failed to delete mapping",
    lost: lostText("the mapping"),
  },
  "pages/TemplatesPage.tsx#useDeleteTemplate": {
    element: () => <TemplatesPage />,
    path: "/templates",
    entry: "/templates",
    read: { path: "/api/inventory/templates", answer: () => page([TEMPLATE]), after: () => page([]) },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/templates/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Router", "Delete Template"),
    done: { toast: "Template deleted" },
    shown: gone("Router"),
    fallback: "Failed to delete template",
    lost: lostText("the template"),
  },
  "pages/DevicePage.tsx#useDeleteDevice": {
    element: () => <DevicePage />,
    path: "/inventory/:id",
    entry: "/inventory/dev-1",
    read: {
      path: "/api/inventory/devices/dev-1",
      answer: () => DEVICE,
      after: () => HttpResponse.json({ detail: "Device not found" }, { status: 404 }),
    },
    others: () => [http.get("/api/inventory/templates/tmpl-1", () => HttpResponse.json(TEMPLATE))],
    removal: { method: "delete", path: "/api/inventory/devices/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "button", "Delete"))) return;
      const box = repeat ? screen.queryByRole("dialog") : await screen.findByRole("dialog");
      if (box) fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    },
    done: { toast: "Device deleted" },
    // The page leaves for the inventory list, which this harness does not mount.
    shown: gone("Router One"),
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
      after: () => [],
    },
    others: () => [http.get("/api/inventory/templates", () => HttpResponse.json(page([])))],
    removal: { method: "delete", path: "/api/inventory/ports/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "port-under-test", "Delete Port"),
    done: { toast: "Port deleted" },
    shown: gone("port-under-test"),
    fallback: "Failed to delete port",
    lost: lostText("the port"),
  },
  "pages/InventoryPage.tsx#useBulkDeleteDevices": {
    element: () => <InventoryPage />,
    path: "/inventory",
    entry: "/inventory",
    read: { path: "/api/inventory/devices", answer: () => page([DEVICE]), after: () => page([]) },
    others: () => [http.get("/api/inventory/templates", () => HttpResponse.json(page([TEMPLATE])))],
    removal: { method: "delete", path: "/api/inventory/devices/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await tickRow(repeat, "Router One"))) return;
      if (!(await press(repeat, "button", "Delete Selected"))) return;
      await confirmIn(repeat, "Delete devices", "Delete");
    },
    done: { toast: "Deleted 1 device(s)" },
    shown: gone("Router One"),
    fallback: "",
    lost: "No usable answer came back for 1 device(s), so it may have been deleted. Check the list before trying again.",
    bulk: {
      refusedWithText: () => "Deleted 0, failed 1",
      refusedWithoutText: "Deleted 0, failed 1",
    },
  },
  "pages/TopologyPage.tsx#useDeleteTopology": {
    element: () => <TopologyPage />,
    path: "/topology",
    entry: "/topology",
    read: { path: "/api/cabling/topologies", answer: () => page([TOPOLOGY]), after: () => page([]) },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/topologies/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Spine Leaf Lab", "Delete topology?", "Delete topology Spine Leaf Lab"),
    done: { dialogClosed: "Delete topology?" },
    shown: gone("Spine Leaf Lab"),
    fallback: "Failed to delete topology",
    lost: lostText("the topology"),
  },
  "pages/TopologyPage.tsx#useBulkDeleteTopologies": {
    element: () => <TopologyPage />,
    path: "/topology",
    entry: "/topology",
    read: { path: "/api/cabling/topologies", answer: () => page([TOPOLOGY]), after: () => page([]) },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/topologies/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await tickRow(repeat, "Spine Leaf Lab"))) return;
      if (!(await press(repeat, "button", "Delete selected"))) return;
      await confirmIn(repeat, "Delete Topologies", "Delete 1 topology");
    },
    done: { toast: "Deleted 1 topology" },
    shown: gone("Spine Leaf Lab"),
    fallback: "",
    lost: "No usable answer came back for 1 topology, so it may have been deleted. Check the list before trying again.",
    bulk: {
      refusedWithText: (text) => `Deleted 0, failed 1: ${text}`,
      refusedWithoutText: "Deleted 0, failed 1",
    },
  },
  "pages/ReservationsPage.tsx#useBulkReservationAction": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/reservations/",
      answer: () => page([RESERVATION]),
      after: () => page([{ ...RESERVATION, status: "CANCELLED", updated_at: LATER }]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/reservations/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "checkbox", "Select reservation res-0001"))) return;
      if (!(await press(repeat, "button", "Cancel selected"))) return;
      await confirmIn(repeat, "Cancel Reservations", "Cancel 1 reservation");
    },
    done: { toast: "Cancelled 1 reservation" },
    shown: () => screen.queryByRole("button", { name: "Cancel reservation res-0001" }) === null,
    fallback: "",
    lost: "No usable answer came back for 1 reservation, so it may have been cancelled. Check the list before trying again.",
    bulk: {
      refusedWithText: (text) => `Cancelled 0, failed 1: ${text}`,
      refusedWithoutText: "Cancelled 0, failed 1",
    },
  },
  "pages/ReservationsPage.tsx#useCancelReservation": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/reservations/",
      answer: () => page([RESERVATION]),
      after: () => page([{ ...RESERVATION, status: "CANCELLED", updated_at: LATER }]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/reservations/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "button", "Cancel reservation res-0001"))) return;
      await confirmIn(repeat, "Cancel Reservation", "Cancel reservation");
    },
    done: { toast: "Reservation cancelled" },
    shown: () => screen.queryByRole("button", { name: "Cancel reservation res-0001" }) === null,
    fallback: "Failed to cancel reservation",
    lost: lostText("the reservation", "cancelled"),
  },
  "pages/ReservationsPage.tsx#useReleaseReservation": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/reservations/",
      answer: () => page([RESERVATION]),
      after: () => page([{ ...RESERVATION, status: "COMPLETED", updated_at: LATER }]),
    },
    others: () => [],
    removal: {
      method: "put",
      path: "/api/reservations/:id/release",
      ok: () => HttpResponse.json({ ...RESERVATION, status: "COMPLETED", updated_at: LATER }),
    },
    start: async (repeat) => {
      await press(repeat, "button", "Release reservation res-0001");
    },
    done: { toast: "Reservation released" },
    shown: () => screen.queryByRole("button", { name: "Release reservation res-0001" }) === null,
    fallback: "Failed to release reservation",
    lost: lostText("the reservation", "released"),
  },
  "components/reservations/ReservationDetailModal.tsx#useCancelReservation": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/reservations/",
      answer: () => page([RESERVATION]),
      after: () => page([{ ...RESERVATION, status: "CANCELLED", updated_at: LATER }]),
    },
    others: modalReads,
    removal: { method: "delete", path: "/api/reservations/:id", ok: noContent },
    start: async (repeat) => {
      const modal = await openReservationModal(repeat);
      if (!modal) return;
      fireEvent.click(modal.getByRole("button", { name: "Cancel" }));
      await confirmIn(repeat, "Cancel Reservation", "Cancel reservation");
    },
    done: { toast: "Reservation cancelled" },
    shown: () => screen.queryByRole("button", { name: "Cancel reservation res-0001" }) === null,
    fallback: "Failed to cancel reservation",
    lost: lostText("the reservation", "cancelled"),
  },
  "components/reservations/ReservationDetailModal.tsx#useReleaseReservation": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/reservations/",
      answer: () => page([RESERVATION]),
      after: () => page([{ ...RESERVATION, status: "COMPLETED", updated_at: LATER }]),
    },
    others: modalReads,
    removal: {
      method: "put",
      path: "/api/reservations/:id/release",
      ok: () => HttpResponse.json({ ...RESERVATION, status: "COMPLETED", updated_at: LATER }),
    },
    start: async (repeat) => {
      const modal = await openReservationModal(repeat);
      if (modal) fireEvent.click(modal.getByRole("button", { name: "Release" }));
    },
    done: { toast: "Reservation released" },
    shown: () => screen.queryByRole("button", { name: "Release reservation res-0001" }) === null,
    fallback: "Failed to release reservation",
    lost: lostText("the reservation", "released"),
  },
  "components/reservations/LongRunningSection.tsx#useClearLongRunning": {
    element: () => <ReservationsPage />,
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/reservations/",
      answer: () => page([DECLARED_RESERVATION]),
      after: () => page([RESERVATION]),
    },
    others: longRunningModalReads,
    removal: {
      method: "delete",
      path: "/api/reservations/:id/long-running",
      ok: () => {
        longRunningCleared = true;
        return HttpResponse.json(RESERVATION);
      },
    },
    start: async (repeat) => {
      const modal = await openReservationModal(repeat);
      if (!modal) return;
      const clear = repeat
        ? modal.queryByRole("button", { name: "Clear long-running test" })
        : await modal.findByRole("button", { name: "Clear long-running test" });
      if (clear && !(clear as HTMLButtonElement).disabled) fireEvent.click(clear);
    },
    done: { toast: "Long-running test cleared" },
    shown: () => {
      const open = screen.queryByRole("button", { name: "res-0001, open reservation: lab work" });
      const row = open?.closest("tr");
      return !!row && within(row as HTMLElement).queryByText("Long-running test") === null;
    },
    fallback: "Failed to clear the long-running test",
    lost: lostText("the long-running test", "cleared"),
  },
  "pages/admin/ApiTokensPage.tsx#useRevokeApiToken": {
    element: () => <ApiTokensPage />,
    path: "/admin/api-tokens",
    entry: "/admin/api-tokens",
    read: { path: "/api/auth/tokens", answer: () => [API_TOKEN], after: () => [{ ...API_TOKEN, is_active: false }] },
    others: () => [http.get("/api/auth/users", () => HttpResponse.json(page([])))],
    removal: { method: "delete", path: "/api/auth/tokens/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "button", "Revoke API token nightly-ci"))) return;
      await confirmIn(repeat, "Revoke API token", "Revoke");
    },
    done: { toast: "API token revoked" },
    shown: () => screen.queryByRole("button", { name: "Revoke API token nightly-ci" }) === null,
    fallback: "Failed to revoke API token",
    lost: lostText("the API token", "revoked"),
  },
  "pages/admin/SecretsPage.tsx#useDeleteSecret": {
    element: () => <SecretsPage />,
    path: "/admin/secrets",
    entry: "/admin/secrets",
    read: { path: "/api/secrets/secrets", answer: () => [SECRET], after: () => [] },
    others: () => [],
    removal: { method: "delete", path: "/api/secrets/secrets/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "button", "Delete secret pve-root"))) return;
      await confirmIn(repeat, "Delete secret", "Delete");
    },
    done: { toast: "Secret deleted" },
    shown: () => screen.queryByRole("button", { name: "Delete secret pve-root" }) === null,
    fallback: "Failed to delete secret",
    lost: lostText("the secret"),
  },
  "pages/TopologyTemplatesPage.tsx#useDeleteTopologyTemplate": {
    element: () => <TopologyTemplatesPage />,
    path: "/topology-templates",
    entry: "/topology-templates",
    read: { path: "/api/cabling/templates", answer: () => page([TOPOLOGY_TEMPLATE]), after: () => page([]) },
    others: () => [],
    removal: { method: "delete", path: "/api/cabling/templates/:id", ok: noContent },
    start: (repeat) => deleteRow(repeat, "Spine Leaf", "Delete template?"),
    done: { dialogClosed: "Delete template?" },
    shown: gone("Spine Leaf"),
    fallback: "Failed to delete template",
    lost: lostText("the template"),
  },
  "pages/admin/WebhooksPage.tsx#useDeleteWebhook": {
    element: () => <WebhooksPage />,
    path: "/admin/webhooks",
    entry: "/admin/webhooks",
    read: { path: "/api/v1/webhooks", answer: () => [WEBHOOK], after: () => [] },
    others: () => [],
    removal: { method: "delete", path: "/api/v1/webhooks/:id", ok: noContent },
    start: async (repeat) => {
      if (!(await press(repeat, "button", "Delete webhook billing-receiver"))) return;
      await confirmIn(repeat, "Delete webhook", "Delete");
    },
    done: { toast: "Webhook deleted" },
    shown: () => screen.queryByRole("button", { name: "Delete webhook billing-receiver" }) === null,
    fallback: "Failed to delete webhook",
    lost: lostText("the webhook"),
  },
  // The job cancelled is the second of two rows, so a cache write that
  // reaches only the first row fails the repeat case.
  "components/device-config/ApplyJobsPanel.tsx#useCancelApplyJob": {
    element: () => <ApplyJobsPanel deviceId="dev-1" />,
    path: "/inventory/:id",
    entry: "/inventory/dev-1",
    read: {
      path: "/api/inventory/devices/dev-1/apply-jobs",
      answer: () => page([OTHER_APPLY_JOB, APPLY_JOB]),
      after: () => page([OTHER_APPLY_JOB, { ...APPLY_JOB, status: "cancelled" }]),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/apply-jobs/:id", ok: noContent },
    start: async (repeat) => {
      const cell = repeat ? screen.queryByText("admin") : await screen.findByText("admin");
      const button = cell ? within(cell.closest("tr") as HTMLElement).queryByRole("button", { name: "Cancel" }) : null;
      if (button) fireEvent.click(button);
    },
    done: { toast: "Cancelled" },
    shown: () => {
      const row = screen.getByText("admin").closest("tr") as HTMLElement;
      return within(row).queryByText("cancelled") !== null && within(row).queryByRole("button", { name: "Cancel" }) === null;
    },
    fallback: "Cancel failed",
    lost: lostText("the scheduled apply", "cancelled"),
  },
  "components/reservations/AIApplyConfirmModal.tsx#useCancelApplyJobById": {
    element: () => (
      <AIApplyConfirmModal
        pendingApply={{
          job_id: "job-1",
          version_id: "ver-1",
          device_id: "dev-1",
          dry_run: true,
          scheduled_for: NOW,
        }}
        planText="Add a route."
        onClose={() => {}}
      />
    ),
    path: "/reservations",
    entry: "/reservations",
    read: {
      path: "/api/inventory/apply-jobs/job-1",
      answer: () => ({ ...APPLY_JOB, dry_run: true }),
      after: () => ({ ...APPLY_JOB, dry_run: true, status: "cancelled" }),
    },
    others: () => [],
    removal: { method: "delete", path: "/api/inventory/apply-jobs/:id", ok: noContent },
    start: async (repeat) => {
      // A disabled Cancel dry-run ignores the click, as a user's would be.
      const button = repeat
        ? screen.queryByRole("button", { name: "Cancel dry-run" })
        : await screen.findByRole("button", { name: "Cancel dry-run" });
      if (!button) return;
      if (!repeat) await waitFor(() => expect(button).toBeEnabled());
      fireEvent.click(button);
    },
    done: { toast: "Dry-run cancelled." },
    // The harness's onClose leaves the review open: it shows the stored status.
    shown: () => screen.queryByText("Dry-run cancelled.") !== null,
    fallback: "Failed to cancel dry-run",
    lost: "No usable answer came back, so the dry-run may have been cancelled. Check its status here before trying again.",
  },
};

const OTHER_APPLY_JOB = {
  id: "job-0",
  device_id: "dev-1",
  version_id: "ver-1",
  scheduled_for: "2030-01-02T00:00:00Z",
  reservation_id: null,
  dry_run: false,
  status: "pending",
  run_id: null,
  error: null,
  created_by: "user-1",
  author_name: "operator",
  created_at: NOW,
  fired_at: null,
};

const APPLY_JOB = {
  id: "job-1",
  device_id: "dev-1",
  version_id: "ver-1",
  scheduled_for: "2030-01-01T00:00:00Z",
  reservation_id: null,
  dry_run: false,
  status: "pending",
  run_id: null,
  error: null,
  created_by: "user-1",
  author_name: "admin",
  created_at: NOW,
  fired_at: null,
};

const LATER = "2026-01-01T00:05:00Z";

const API_TOKEN = {
  id: "t-1",
  name: "nightly-ci",
  principal_id: "user-1",
  role: "user",
  is_active: true,
  expires_at: null,
  last_used_at: null,
  created_at: NOW,
};

const SECRET = {
  id: "s-1",
  name: "pve-root",
  type: "password",
  description: null,
  managed_by: null,
  key_version: 1,
  created_by: "user-1",
  updated_by: "user-1",
  created_at: NOW,
  updated_at: NOW,
};

const TOPOLOGY_TEMPLATE = {
  id: "ttmpl-1",
  name: "Spine Leaf",
  description: "2 spine, 2 leaf",
  created_by: "user-1",
  owner_name: "Admin",
  created_at: NOW,
  updated_at: NOW,
};

const WEBHOOK = {
  id: "w-1",
  target_url: "https://receiver.example.test/hook",
  event_types: ["reservation.created"],
  is_active: true,
  description: "billing-receiver",
  created_by: "user-1",
  created_at: NOW,
  delete_pending: false,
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
 * The detail modal's own reads: the reservation by id answers the row as it
 * was before the action (the modal opened again after a success shows the old
 * row, so only the lock keeps its Cancel and Release from acting), and the
 * purpose categories.
 */
function modalReads(): HttpHandler[] {
  return [
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.get("/api/reservations/:id", () => HttpResponse.json(RESERVATION)),
  ];
}

const DECLARED_RESERVATION = {
  ...RESERVATION,
  long_running_declared_at: NOW,
  long_running_note: "week-long soak",
};

// Whether the server took the long-running clear: the reservation read by id
// answers the declared row until it did, and the cleared row after. Reset each
// time the driver's reads are set up.
let longRunningCleared = false;

/** The detail modal's reads for the long-running clear, the reservation by id as stored. */
function longRunningModalReads(): HttpHandler[] {
  longRunningCleared = false;
  return [
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.get("/api/reservations/:id", () =>
      HttpResponse.json(longRunningCleared ? RESERVATION : DECLARED_RESERVATION),
    ),
  ];
}

/** Open the detail modal from the row's ID button; in a repeat, a row that is gone ends the attempt (null). */
async function openReservationModal(repeat: boolean | undefined) {
  if (!(await press(repeat, "button", "res-0001, open reservation: lab work"))) return null;
  const dialog = repeat
    ? screen.queryByRole("dialog", { name: "Reservation" })
    : await screen.findByRole("dialog", { name: "Reservation" });
  return dialog ? within(dialog) : null;
}

/**
 * Open the transfer modal when the page has one, check the assigned item, and
 * move it out with the arrow whose title names the available list. In a
 * repeat, an open modal is used as it is, and an item or arrow that is not
 * shown (the panes show Loading while the group is read) ends the attempt.
 */
async function transferOut(repeat: boolean | undefined, item: string, availableLabel: string, open?: string) {
  let scope = within(document.body);
  if (open) {
    const shown = screen.queryByRole("dialog", { name: open });
    if (!shown && !(await press(repeat, "button", open))) return;
    const box = shown ?? (repeat ? screen.queryByRole("dialog", { name: open }) : await screen.findByRole("dialog", { name: open }));
    if (!box) return;
    scope = within(box);
  }
  const label = repeat ? scope.queryByText(item) : await scope.findByText(item);
  if (!label) return;
  fireEvent.click(label);
  const arrow = scope.queryByTitle(`Move 1 to ${availableLabel}`);
  if (arrow) fireEvent.click(arrow);
  else if (!repeat) scope.getByTitle(`Move 1 to ${availableLabel}`);
}

/** The item is listed in the transfer pane headed `paneLabel` (the panes are not Loading). */
function inPane(item: string, paneLabel: string): boolean {
  const label = screen.queryByText(item);
  const pane = label?.closest(".rounded-lg");
  return !!pane && within(pane as HTMLElement).queryByText(paneLabel) !== null;
}
