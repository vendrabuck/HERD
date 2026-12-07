import { http, HttpResponse, type HttpHandler } from "msw";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, focusManager } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: Object.assign((...args: unknown[]) => toastSuccess(...args), {
    success: (...args: unknown[]) => toastSuccess(...args),
    error: (...args: unknown[]) => toastError(...args),
    dismiss: vi.fn(),
  }),
}));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { DeviceGroupDetailPage } from "@/pages/admin/DeviceGroupDetailPage";
import { GroupDetailPage } from "@/pages/admin/GroupDetailPage";
import { server } from "../mocks/server";

// The three transfer lists (issue #1799): a move, in either direction, reads
// the group again without waiting for that read, so the panes show Loading
// until it lands. With that read held after a move the server took: Loading
// is shown in place of the panes and their arrows, the moved item cannot be
// moved again (no second request goes out), and once the read lands the
// item is in the pane it was moved to.

const NOW = "2026-01-01T00:00:00Z";

function page<T>(items: T[]) {
  return { items, total: items.length, skip: 0, limit: 50 };
}

const DEVICE_GROUP = {
  id: "dg-1",
  name: "Lab Pool",
  description: null,
  created_by: null,
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
};

const ROUTER = { device_id: "dev-1", device_name: "Router One", added_at: NOW };
const NETWORK_TEAM = { user_group_id: "ug-1", user_group_name: "Network Team", assigned_by: null, assigned_at: NOW };

function deviceGroup(devices: (typeof ROUTER)[], userGroups: (typeof NETWORK_TEAM)[]) {
  return {
    ...DEVICE_GROUP,
    device_count: devices.length,
    user_group_count: userGroups.length,
    devices,
    user_groups: userGroups,
  };
}

function device(id: string, name: string) {
  return {
    id,
    name,
    template_id: "tmpl-1",
    template_name: "Router",
    topology_type: "physical",
    status: "AVAILABLE",
    field_data: {},
    created_at: NOW,
    updated_at: NOW,
    modified_by: null,
  };
}

function userGroup(id: string, name: string) {
  return { id, name, description: null, created_by: null, created_at: NOW, updated_at: NOW, modified_by: null };
}

const USER_GROUP = userGroup("ug-team", "Lab Admins");
const ALICE = { user_id: "u-1", username: "alice", email: "alice@example.com", added_at: NOW };

function members(list: (typeof ALICE)[]) {
  return { ...USER_GROUP, members: list };
}

const USERS = page([
  { id: "u-1", username: "alice", email: "alice@example.com", role: "user" },
  { id: "u-2", username: "bob", email: "bob@example.com", role: "user" },
]);

interface Case {
  name: string;
  element: () => ReactElement;
  path: string;
  entry: string;
  /** The button that opens the transfer modal, when the list is in one. */
  open?: string;
  read: { path: string; before: unknown; after: unknown };
  others: () => HttpHandler[];
  move: { path: string; answer: unknown; item: string; to: string; done: string };
  /** The pane the item is in once the read lands. */
  pane: string;
}

const CASES: Case[] = [
  {
    name: "a device group's devices, a removal",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    open: "Add or Remove Devices",
    read: { path: "/api/inventory/device-groups/dg-1", before: deviceGroup([ROUTER], []), after: deviceGroup([], []) },
    others: () => [http.get("/api/inventory/devices", () => HttpResponse.json(page([device("dev-1", "Router One")])))],
    move: {
      path: "/api/inventory/device-groups/:id/devices/bulk-remove",
      answer: { removed: 1, not_found: 0 },
      item: "Router One",
      to: "Move 1 to available devices",
      done: "1 device(s) removed",
    },
    pane: "Available Devices",
  },
  {
    name: "a device group's devices, an add",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    open: "Add or Remove Devices",
    read: { path: "/api/inventory/device-groups/dg-1", before: deviceGroup([], []), after: deviceGroup([ROUTER], []) },
    others: () => [http.get("/api/inventory/devices", () => HttpResponse.json(page([device("dev-1", "Router One")])))],
    move: {
      path: "/api/inventory/device-groups/:id/devices/bulk",
      answer: { added: 1, skipped: 0 },
      item: "Router One",
      to: "Move 1 to group devices",
      done: "1 device(s) added",
    },
    pane: "Group Devices",
  },
  {
    name: "a device group's permissions, a removal",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    open: "Add or Remove Permissions",
    read: { path: "/api/inventory/device-groups/dg-1", before: deviceGroup([], [NETWORK_TEAM]), after: deviceGroup([], []) },
    others: () => [http.get("/api/auth/groups", () => HttpResponse.json(page([userGroup("ug-1", "Network Team")])))],
    move: {
      path: "/api/inventory/device-groups/:id/permissions/bulk-remove",
      answer: { removed: 1, not_found: 0 },
      item: "Network Team",
      to: "Move 1 to available user groups",
      done: "1 user group(s) removed",
    },
    pane: "Available User Groups",
  },
  {
    name: "a device group's permissions, an add",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/dg-1",
    open: "Add or Remove Permissions",
    read: { path: "/api/inventory/device-groups/dg-1", before: deviceGroup([], []), after: deviceGroup([], [NETWORK_TEAM]) },
    others: () => [http.get("/api/auth/groups", () => HttpResponse.json(page([userGroup("ug-1", "Network Team")])))],
    move: {
      path: "/api/inventory/device-groups/:id/permissions/bulk",
      answer: { added: 1, skipped: 0 },
      item: "Network Team",
      to: "Move 1 to assigned user groups",
      done: "1 user group(s) assigned",
    },
    pane: "Assigned User Groups",
  },
  {
    name: "a user group's members, a removal",
    element: () => <GroupDetailPage />,
    path: "/admin/groups/:id",
    entry: "/admin/groups/ug-team",
    read: { path: "/api/auth/groups/ug-team", before: members([ALICE]), after: members([]) },
    others: () => [http.get("/api/auth/users", () => HttpResponse.json(USERS))],
    move: {
      path: "/api/auth/groups/:id/members/bulk-remove",
      answer: { removed: 1, not_found: 0 },
      item: "alice",
      to: "Move 1 to available users",
      done: "1 member(s) removed",
    },
    pane: "Available Users",
  },
  {
    name: "a user group's members, an add",
    element: () => <GroupDetailPage />,
    path: "/admin/groups/:id",
    entry: "/admin/groups/ug-team",
    read: { path: "/api/auth/groups/ug-team", before: members([]), after: members([ALICE]) },
    others: () => [http.get("/api/auth/users", () => HttpResponse.json(USERS))],
    move: {
      path: "/api/auth/groups/:id/members/bulk",
      answer: { added: 1, skipped: 0 },
      item: "alice",
      to: "Move 1 to members",
      done: "1 member(s) added",
    },
    pane: "Members",
  },
];

let reads = 0;
let moves = 0;
let holding = false;
let releaseHeld: () => void = () => {};
let held: Promise<void> = Promise.resolve();

function hold() {
  holding = true;
  held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
}

function setUp(c: Case) {
  server.use(http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })));
  server.use(
    ...c.others(),
    http.get(c.read.path, async () => {
      reads += 1;
      if (holding) await held;
      return HttpResponse.json((moves > 0 ? c.read.after : c.read.before) as never);
    }),
    http.post(c.move.path, () => {
      moves += 1;
      return HttpResponse.json(c.move.answer as never);
    }),
  );
  const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[c.entry]}>
        <Routes>
          <Route path={c.path} element={c.element()} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** The transfer list's own scope: its modal, or the page. */
async function scopeOf(c: Case) {
  if (!c.open) return within(document.body);
  const shown = screen.queryByRole("dialog", { name: c.open });
  if (shown) return within(shown);
  fireEvent.click(await screen.findByRole("button", { name: c.open }));
  return within(await screen.findByRole("dialog", { name: c.open }));
}

/** The item is listed in the pane headed `pane`. */
function inPane(scope: ReturnType<typeof within>, item: string, pane: string): boolean {
  const label = scope.queryByText(item);
  const box = label?.closest(".rounded-lg");
  return !!box && within(box as HTMLElement).queryByText(pane) !== null;
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  reads = 0;
  moves = 0;
  holding = false;
  useAuthStore.setState({
    user: { id: "user-1", role: "admin", username: "admin", email: "admin@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

afterEach(() => {
  releaseHeld();
  focusManager.setFocused(undefined);
  cleanup();
});

describe.each(CASES.map((c) => [c.name, c] as const))("%s (issue #1799)", (_name, c) => {
  it("shows Loading while the group is read again, sends the moved item nowhere, then shows it moved", async () => {
    setUp(c);
    await waitFor(() => expect(reads).toBeGreaterThan(0));
    const firstReads = reads;
    hold();
    let scope = await scopeOf(c);
    fireEvent.click(await scope.findByText(c.move.item));
    fireEvent.click(scope.getByTitle(c.move.to));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith(c.move.done));
    // The success is shown while the read it started is still held.
    await waitFor(() => expect(reads).toBeGreaterThan(firstReads));
    scope = await scopeOf(c);
    expect(scope.getByText("Loading...")).toBeInTheDocument();
    // Neither the moved item nor an arrow is there to send it again.
    expect(scope.queryByText(c.move.item)).not.toBeInTheDocument();
    expect(scope.queryByTitle(c.move.to)).not.toBeInTheDocument();
    releaseHeld();
    await waitFor(() => expect(inPane(scope, c.move.item, c.pane)).toBe(true));
    expect(scope.queryByText("Loading...")).not.toBeInTheDocument();
    expect(moves).toBe(1);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("a window-focus refetch of the group leaves the panes as they are: the typed search and the checked item survive", async () => {
    setUp(c);
    await waitFor(() => expect(reads).toBeGreaterThan(0));
    const scope = await scopeOf(c);
    const label = await scope.findByText(c.move.item);
    fireEvent.click(label);
    const pane = label.closest(".rounded-lg") as HTMLElement;
    const search = within(pane).getByPlaceholderText("Search...");
    search.focus();
    fireEvent.change(search, { target: { value: c.move.item.slice(0, 3) } });
    const firstReads = reads;
    hold();
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(reads).toBeGreaterThan(firstReads));
    expect(scope.queryByText("Loading...")).not.toBeInTheDocument();
    expect(search).toBeInTheDocument();
    expect(search).toHaveValue(c.move.item.slice(0, 3));
    expect(document.activeElement).toBe(search);
    expect(within(pane).getByRole("checkbox")).toBeChecked();
    releaseHeld();
    await waitFor(() => expect(within(pane).getByRole("checkbox")).toBeChecked());
    expect(search).toHaveValue(c.move.item.slice(0, 3));
    expect(moves).toBe(0);
  });
});
