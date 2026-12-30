import { http, HttpResponse } from "msw";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ReactElement } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const toastSuccess = vi.hoisted(() => vi.fn());
const toastError = vi.hoisted(() => vi.fn());
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError } }));

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { DeviceGroupDetailPage } from "@/pages/admin/DeviceGroupDetailPage";
import { GroupDetailPage } from "@/pages/admin/GroupDetailPage";
import { server } from "../mocks/server";
import { toastText } from "../toastText";

// Issue #2333: an item ticked for an add was deleted by somebody else, so the add is
// refused. On all three uses of the transfer list, against the real page, the real
// component, and the wire: the message names the item as the list did and does not wait
// for the reads after it, the group and the list are read again, the item is gone, the
// rest is still ticked, and a second press adds it.

const NOW = "2026-01-01T00:00:00Z";
const GONE = { id: "0a1b2c3d-0000-4000-8000-00000000000a", name: "alpha" };
const KEPT = { id: "0a1b2c3d-0000-4000-8000-00000000000b", name: "bravo" };
const UNTICKED = { id: "0a1b2c3d-0000-4000-8000-00000000000c", name: "charlie" };
const ALL = [GONE, KEPT, UNTICKED];

type Item = typeof GONE;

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

const deviceGroup = (devices: Item[], userGroups: Item[]) => ({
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
});

const userGroup = (members: Item[]) => ({
  ...named({ id: "g-1", name: "Lab Team" }),
  members: members.map((m) => ({
    user_id: m.id,
    username: m.name,
    email: `${m.name}@example.com`,
    added_at: NOW,
  })),
});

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
  list: string;
  row: (item: Item) => unknown;
  add: string;
  key: string;
  to: string;
  refusal: { status: number; sentence: string };
  fallback: string;
  lost: string;
  added: string;
}

const USES: Use[] = [
  {
    name: "a user group's members",
    element: () => <GroupDetailPage />,
    path: "/admin/groups/:id",
    entry: "/admin/groups/g-1",
    detail: "/api/auth/groups/g-1",
    group: userGroup,
    list: "/api/auth/users",
    row: user,
    add: "/api/auth/groups/g-1/members/bulk",
    key: "user_ids",
    to: "members",
    refusal: { status: 404, sentence: "Users not found: " },
    fallback: "Failed to add members",
    lost: "No usable answer came back, so the members may have been added. Check the list before trying again.",
    added: "1 member(s) added",
  },
  {
    name: "a device group's devices",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/g-1",
    open: "Add or Remove Devices",
    detail: "/api/inventory/device-groups/g-1",
    group: (inIt) => deviceGroup(inIt, []),
    list: "/api/inventory/devices",
    row: device,
    add: "/api/inventory/device-groups/g-1/devices/bulk",
    key: "device_ids",
    to: "group devices",
    refusal: { status: 422, sentence: "Devices not found: " },
    fallback: "Failed to add devices",
    lost: "No usable answer came back, so the devices may have been added. Check the list before trying again.",
    added: "1 device(s) added",
  },
  {
    name: "a device group's user groups",
    element: () => <DeviceGroupDetailPage />,
    path: "/admin/device-groups/:id",
    entry: "/admin/device-groups/g-1",
    open: "Add or Remove Permissions",
    detail: "/api/inventory/device-groups/g-1",
    group: (inIt) => deviceGroup([], inIt),
    list: "/api/auth/groups",
    row: named,
    add: "/api/inventory/device-groups/g-1/permissions/bulk",
    key: "user_group_ids",
    to: "assigned user groups",
    // Inventory does not check a user group's id today (INV-GRP-9), so no refusal of
    // this add names one: the sentence is made up in the wording of the other two.
    refusal: { status: 422, sentence: "User groups not found: " },
    fallback: "Failed to assign user groups",
    lost: "No usable answer came back, so the user groups may have been assigned. Check the list before trying again.",
    added: "1 user group(s) assigned",
  },
];

let deleted = false;
let stored: Item[] = [];
let sent: unknown[] = [];
let reads = { list: 0, detail: 0 };
let holding = false;
let release: () => void = () => {};
let held: Promise<void> = Promise.resolve();

beforeEach(() => {
  deleted = false;
  stored = [];
  sent = [];
  reads = { list: 0, detail: 0 };
  holding = false;
  toastSuccess.mockClear();
  toastError.mockClear();
  useAuthStore.setState({
    user: { id: "user-1", role: "admin", username: "admin", email: "admin@example.com" },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
});

afterEach(() => {
  release();
  cleanup();
});

/** Holds every read from now on open, until `release`. */
function holdReads() {
  holding = true;
  held = new Promise<void>((resolve) => {
    release = () => {
      holding = false;
      resolve();
    };
  });
}

const page = (items: unknown[]) => ({ items, total: items.length, skip: 0, limit: 500 });

async function show(use: Use, refuse: () => Response) {
  server.use(
    http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })),
    http.get("/api/inventory/devices", () => HttpResponse.json(page([]))),
    http.get("/api/auth/groups", () => HttpResponse.json(page([]))),
  );
  server.use(
    http.get(use.list, async () => {
      reads.list += 1;
      if (holding) await held;
      return HttpResponse.json(page(ALL.filter((i) => !deleted || i !== GONE).map(use.row)));
    }),
    http.get(use.detail, async () => {
      reads.detail += 1;
      if (holding) await held;
      return HttpResponse.json(use.group(stored) as never);
    }),
    http.post(use.add, async ({ request }) => {
      const body = (await request.json()) as Record<string, string[]>;
      sent.push(body);
      if (body[use.key].includes(GONE.id)) return refuse();
      stored = ALL.filter((i) => body[use.key].includes(i.id));
      return HttpResponse.json({ added: stored.length, skipped: 0 });
    }),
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
  const box = (item: Item) => scope.queryByRole("checkbox", { name: new RegExp(item.name) });
  await waitFor(() => expect(box(GONE)).toBeInTheDocument());
  return {
    box,
    tick: (item: Item) => fireEvent.click(box(item) as HTMLElement),
    button: () => scope.getByTitle(new RegExp(`^Move [0-9]+ to ${use.to}$`)),
    said: () => scope.getAllByRole("status").map((s) => s.textContent),
  };
}

describe.each(USES.map((use) => [use.name, use] as const))("%s, a refused add (issue #2333)", (_name, use) => {
  async function refusedOnce(refuse: () => Response, text: string) {
    const list = await show(use, refuse);
    list.tick(GONE);
    list.tick(KEPT);
    const before = { ...reads };
    deleted = true;
    holdReads();
    fireEvent.click(list.button());
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastError.mock.calls[0][0]).toBe(text);
    // The message came while both reads are still out, and nothing is unticked by it.
    await waitFor(() => expect(reads).toEqual({ list: before.list + 1, detail: before.detail + 1 }));
    await waitFor(() => expect(list.button()).toHaveTextContent("Move 2"));
    expect(list.said()).toEqual(["", ""]);
    release();
    await waitFor(() => expect(list.box(GONE)).not.toBeInTheDocument());
    expect(list.box(KEPT)).toBeChecked();
    expect(list.box(UNTICKED)).not.toBeChecked();
    expect(list.said()).toEqual(["1 ticked item left the list, so it was unticked.", ""]);
    return list;
  }

  it("names the refused item, drops it from the list, and keeps the rest ticked for a second press", async () => {
    const list = await refusedOnce(
      () => HttpResponse.json({ detail: use.refusal.sentence + GONE.id }, { status: use.refusal.status }),
      `${use.refusal.sentence}\u2068${GONE.name}\u2069`,
    );
    const listReads = reads.list;
    fireEvent.click(list.button());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith(use.added));
    expect(sent).toEqual([{ [use.key]: [GONE.id, KEPT.id] }, { [use.key]: [KEPT.id] }]);
    await waitFor(() => expect(list.box(KEPT)).toBeInTheDocument());
    expect(list.box(KEPT)).not.toBeChecked();
    expect(list.button()).toBeDisabled();
    expect(list.said()).toEqual(["", ""]);
    // An add that was taken reads the group again and not the whole list.
    expect(reads.list).toBe(listReads);
    expect(toastError).toHaveBeenCalledTimes(1);
  });

  it("with a failure that names nothing, shows its fallback and still reads again and keeps the rest ticked", async () => {
    await refusedOnce(() => new HttpResponse(null, { status: 403 }), use.fallback);
    expect(sent).toHaveLength(1);
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  // Issue #2489: with no usable answer the add may be stored, so it is not called failed.
  it.each([
    ["a cut connection", () => HttpResponse.error(), true],
    ["a 500", () => HttpResponse.json({ detail: "Internal Server Error" }, { status: 500 }), true],
    ["a gateway's 502", () => new HttpResponse("Bad Gateway", { status: 502 }), true],
    ["a gateway's 503", () => new HttpResponse("no available server", { status: 503 }), false],
  ])("%s says that the items may have been added, until dismissed, and shows what is stored", async (_what, reply, kept) => {
    const list = await show(use, () => {
      if (kept) stored = [GONE, KEPT];
      return reply();
    });
    list.tick(GONE);
    list.tick(KEPT);
    const before = reads.detail;
    fireEvent.click(list.button());
    await waitFor(() => expect(toastError).toHaveBeenCalledTimes(1));
    expect(toastText(toastError.mock.calls[0][0])).toBe(use.lost);
    expect(toastError.mock.calls[0][1]).toMatchObject({ duration: Infinity });
    await waitFor(() => expect(reads.detail).toBeGreaterThan(before));
    // An item the group holds now is offered for removal, not for a second add.
    if (kept) await waitFor(() => expect(list.button()).toBeDisabled());
    else expect(list.button()).toHaveTextContent("Move 2");
    expect(sent).toHaveLength(1);
  });
});
