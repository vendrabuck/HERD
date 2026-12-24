import { http, HttpResponse, type HttpHandler } from "msw";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { DeviceGroupDetailPage } from "@/pages/admin/DeviceGroupDetailPage";
import { GroupDetailPage } from "@/pages/admin/GroupDetailPage";
import { server } from "../mocks/server";

// Issue #2269: on the pages that use the transfer list, the request a move sends
// holds only ids of items that were listed and ticked when the button was
// pressed. Each use runs in both directions, against the real page and the real
// component, with the request read off the wire.

const NOW = "2026-01-01T00:00:00Z";
const HIDDEN = { id: "id-hidden", name: "alpha" };
const SHOWN = { id: "id-shown", name: "bravo" };
const BOTH = [HIDDEN, SHOWN];

type Item = typeof HIDDEN;

function page<T>(items: T[]) {
  return { items, total: items.length, skip: 0, limit: 50 };
}

const named = (item: Item) => ({
  id: item.id,
  name: item.name,
  description: null,
  created_by: null,
  created_at: NOW,
  updated_at: NOW,
  modified_by: null,
});

const device = (item: Item) => ({
  ...named(item),
  template_id: "tmpl-1",
  template_name: "Router",
  topology_type: "physical",
  status: "AVAILABLE",
  field_data: {},
});

const user = (item: Item) => ({
  id: item.id,
  username: item.name,
  email: `${item.name}@example.com`,
  role: "user",
});

function deviceGroup(devices: Item[], userGroups: Item[]) {
  return {
    ...named({ id: "g-1", name: "Lab Pool" }),
    device_count: devices.length,
    user_group_count: userGroups.length,
    devices: devices.map((d) => ({ device_id: d.id, device_name: d.name, added_at: NOW })),
    user_groups: userGroups.map((g) => ({
      user_group_id: g.id,
      user_group_name: g.name,
      assigned_by: null,
      assigned_at: NOW,
    })),
  };
}

function userGroup(members: Item[]) {
  return {
    ...named({ id: "g-1", name: "Lab Team" }),
    members: members.map((m) => ({
      user_id: m.id,
      username: m.name,
      email: `${m.name}@example.com`,
      added_at: NOW,
    })),
  };
}

interface Use {
  name: string;
  element: () => ReactElement;
  path: string;
  entry: string;
  /** The button that opens the transfer dialog, when the list is in one. */
  open?: string;
  detail: string;
  /** The group's detail, with these items already in it. */
  group: (inIt: Item[]) => unknown;
  list: HttpHandler;
  add: string;
  remove: string;
  key: string;
  panes: { out: string; in: string };
}

const USES: Use[] = [
  {
    name: "a user group's members",
    element: () => <GroupDetailPage />,
    path: "/admin/groups/:id",
    entry: "/admin/groups/g-1",
    detail: "/api/auth/groups/g-1",
    group: userGroup,
    list: http.get("/api/auth/users", () => HttpResponse.json(page(BOTH.map(user)))),
    add: "/api/auth/groups/g-1/members/bulk",
    remove: "/api/auth/groups/g-1/members/bulk-remove",
    key: "user_ids",
    panes: { out: "available users", in: "members" },
  },
  {
    name: "a device group's devices",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/g-1",
    open: "Add or Remove Devices",
    detail: "/api/inventory/device-groups/g-1",
    group: (inIt) => deviceGroup(inIt, []),
    list: http.get("/api/inventory/devices", () => HttpResponse.json(page(BOTH.map(device)))),
    add: "/api/inventory/device-groups/g-1/devices/bulk",
    remove: "/api/inventory/device-groups/g-1/devices/bulk-remove",
    key: "device_ids",
    panes: { out: "available devices", in: "group devices" },
  },
  {
    name: "a device group's user groups",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/g-1",
    open: "Add or Remove Permissions",
    detail: "/api/inventory/device-groups/g-1",
    group: (inIt) => deviceGroup([], inIt),
    list: http.get("/api/auth/groups", () => HttpResponse.json(page(BOTH.map(named)))),
    add: "/api/inventory/device-groups/g-1/permissions/bulk",
    remove: "/api/inventory/device-groups/g-1/permissions/bulk-remove",
    key: "user_group_ids",
    panes: { out: "available user groups", in: "assigned user groups" },
  },
];

const CASES = USES.flatMap((use) => [
  { title: `${use.name}, an add`, use, adding: true },
  { title: `${use.name}, a removal`, use, adding: false },
]);

let sent: { path: string; body: unknown }[] = [];

beforeEach(() => {
  sent = [];
  useAuthStore.setState({
    user: { id: "user-1", role: "admin", username: "admin", email: "admin@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

afterEach(cleanup);

async function show(use: Use, adding: boolean) {
  const record = async ({ request }: { request: Request }) => {
    sent.push({ path: new URL(request.url).pathname, body: await request.json() });
    return HttpResponse.json({ added: 1, removed: 1, skipped: 0, not_found: 0 });
  };
  server.use(
    http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })),
    http.get("/api/inventory/devices", () => HttpResponse.json(page([]))),
    http.get("/api/auth/groups", () => HttpResponse.json(page([]))),
  );
  server.use(
    use.list,
    http.get(use.detail, () => HttpResponse.json(use.group(adding ? [] : BOTH) as never)),
    http.post(use.add, record),
    http.post(use.remove, record),
  );
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[use.entry]}>
        <Routes>
          <Route path={use.path} element={use.element()} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  let scope = within(document.body);
  if (use.open) {
    fireEvent.click(await screen.findByRole("button", { name: use.open }));
    scope = within(await screen.findByRole("dialog", { name: use.open }));
  }
  const to = adding ? use.panes.in : use.panes.out;
  return {
    find: () => scope.findByRole("checkbox", { name: new RegExp(HIDDEN.name) }),
    box: (item: Item) => scope.getByRole("checkbox", { name: new RegExp(item.name) }),
    boxes: () => scope.getAllByRole("checkbox"),
    search: (text: string) =>
      fireEvent.change(scope.getAllByPlaceholderText("Search...")[adding ? 0 : 1], {
        target: { value: text },
      }),
    button: () => scope.getByTitle(new RegExp(`^Move [0-9]+ to ${to}$`)),
  };
}

describe.each(CASES)("$title (issue #2269)", ({ use, adding }) => {
  it("sends only the ticked item the search still lists", async () => {
    const list = await show(use, adding);
    fireEvent.click(await list.find());
    fireEvent.click(list.box(SHOWN));
    expect(list.button()).toHaveTextContent("Move 2");
    list.search(SHOWN.name);
    expect(list.boxes()).toHaveLength(1);
    expect(list.button()).toHaveTextContent("Move 1");
    fireEvent.click(list.button());
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent).toEqual([
      { path: adding ? use.add : use.remove, body: { [use.key]: [SHOWN.id] } },
    ]);
  });

  it("sends nothing when the search hides the only ticked item, and it is not ticked when it is back", async () => {
    const list = await show(use, adding);
    fireEvent.click(await list.find());
    list.search(SHOWN.name);
    expect(list.box(SHOWN)).not.toBeChecked();
    expect(list.button()).toBeDisabled();
    fireEvent.click(list.button());
    list.search("");
    expect(list.box(HIDDEN)).not.toBeChecked();
    // A later move is the first request: the press above sent none.
    fireEvent.click(list.box(SHOWN));
    fireEvent.click(list.button());
    await waitFor(() => expect(sent).toHaveLength(1));
    expect(sent[0].body).toEqual({ [use.key]: [SHOWN.id] });
  });
});
