import { http, HttpResponse, type HttpHandler } from "msw";
import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { createQueryClient } from "@/lib/createQueryClient";
import { useAuthStore } from "@/stores/authStore";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import type { Reservation, ReservationStatus } from "@/types/reservation.types";
import { server } from "../mocks/server";
import { tabTo } from "../rowNavigationHarness";

// Issue #2582 (RES-VIEW-12): which devices of a reservation the dialog links to
// their page, on its Details tab and its Inventory tab, driven through the real
// dialog, its real hooks, and the real API client; only the network is scripted.

const HOLDER = "holder-1";
const KINDS = ["granted device", "ungranted device", "granted instance", "ungranted instance"] as const;
type Kind = (typeof KINDS)[number];
const VIEWERS = ["holder", "another user", "admin", "superadmin"] as const;
type Viewer = (typeof VIEWERS)[number];
const LIVE: ReservationStatus[] = ["PENDING_PROVISION", "ACTIVE"];
const ENDED: ReservationStatus[] = ["COMPLETED", "CANCELLED", "FAILED"];
const STATUSES: ReservationStatus[] = ["PENDING", ...LIVE, ...ENDED];

const ID: Record<Kind, string> = {
  "granted device": "aaaaaaaa-0000-4000-8000-000000000001",
  "ungranted device": "bbbbbbbb-0000-4000-8000-000000000002",
  "granted instance": "cccccccc-0000-4000-8000-000000000003",
  "ungranted instance": "dddddddd-0000-4000-8000-000000000004",
};
const NAME: Record<Kind, string> = {
  "granted device": "fw-edge-1",
  "ungranted device": "fw-core-9",
  "granted instance": "vm-shared-1",
  "ungranted instance": "vm-mine-1",
};
const KIND_OF = Object.fromEntries(KINDS.map((k) => [ID[k], k])) as Record<string, Kind>;

const device = (kind: Kind, name = NAME[kind]) => ({
  id: ID[kind],
  name,
  template_name: "T",
  status: "RESERVED",
  connection_type: kind.endsWith("instance") ? "Hypervisor" : "Management",
  request_id: kind.endsWith("instance") ? `req-${kind}` : null,
});

/** What inventory answers, pinned on its real routes by
 * test_who_may_read_the_page_of_each_device_of_a_reservation. */
function readable(viewer: Viewer, status: ReservationStatus): Kind[] {
  if (viewer === "admin" || viewer === "superadmin") return [...KINDS];
  const kinds: Kind[] = ["granted device", "granted instance"];
  if (viewer === "holder" && LIVE.includes(status)) kinds.push("ungranted instance");
  return kinds;
}

const BASE: Reservation = {
  id: "11111111-2222-3333-4444-555555555555",
  user_id: HOLDER,
  owner_name: "alice",
  device_ids: KINDS.map((k) => ID[k]),
  topology_id: null,
  topology_type: "PHYSICAL",
  purpose: "lab",
  start_time: "2026-06-01T10:00:00Z",
  end_time: "2099-06-01T13:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-30T12:00:00Z",
};

const notFound = () => HttpResponse.json({ detail: "Device not found" }, { status: 404 });
const down = () => HttpResponse.json({ detail: "down" }, { status: 503 });

const byId = (answer: (kind: Kind) => Response | Promise<Response>) =>
  http.get("/api/inventory/devices/:id", ({ params }) => answer(KIND_OF[params.id as string]));
const batch = (answer: (ids: string[]) => Response | Promise<Response>) =>
  http.post("/api/inventory/devices/batch", async ({ request }) =>
    answer(((await request.json()) as { device_ids: string[] }).device_ids),
  );

/** Inventory with these devices readable, on both of the dialog's reads. */
function inventory(kinds: readonly Kind[]): HttpHandler[] {
  return [
    batch((ids) =>
      HttpResponse.json({ items: kinds.filter((k) => ids.includes(ID[k])).map((k) => device(k)) }),
    ),
    byId((kind) => (kinds.includes(kind) ? HttpResponse.json(device(kind)) : notFound())),
  ];
}

function signIn(viewer: Viewer) {
  useAuthStore.setState({
    user: {
      id: viewer === "holder" ? HOLDER : "someone-else",
      role: viewer === "holder" || viewer === "another user" ? "user" : viewer,
      username: "u",
      email: "u@example.com",
    },
    accessToken: "t",
    isAuthenticated: true,
  } as never);
}

function Where() {
  return <div data-testid="where">{useLocation().pathname}</div>;
}

let stored: Reservation;

function open(reservation: Partial<Reservation>, handlers: HttpHandler[], listing = new Map<string, string>()) {
  stored = { ...BASE, ...reservation };
  server.use(
    http.all("/api/*", () => HttpResponse.json({ detail: "Not scripted" }, { status: 404 })),
  );
  server.use(
    ...handlers,
    http.get("/api/reservations/", () =>
      HttpResponse.json({ items: [stored], total: 1, skip: 0, limit: 1 }),
    ),
    http.get("/api/reservations/:id", () => HttpResponse.json(stored)),
    http.get("/api/inventory/devices/:id/ports", () => HttpResponse.json([])),
  );
  const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
  const dialog = (snapshot: Reservation) => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/reservations"]}>
        <Where />
        <Routes>
          <Route
            path="/reservations"
            element={
              <ReservationDetailModal reservation={snapshot} deviceNames={listing} onClose={vi.fn()} />
            }
          />
          <Route path="*" element={<p>another page</p>} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  );
  const utils = render(dialog(stored));
  return { client, show: (snapshot: Reservation) => utils.rerender(dialog(snapshot)) };
}

const devicesSection = () =>
  within(screen.getByText(/^Devices \(\d+\)$/).parentElement as HTMLElement);
const linkedKinds = () =>
  devicesSection()
    .queryAllByRole("link")
    .map((a) => KIND_OF[a.getAttribute("href")!.replace("/inventory/", "")])
    .sort();

const TABS = {
  Details: async () => {},
  Inventory: async () => {
    await userEvent.click(screen.getByRole("button", { name: "Inventory" }));
  },
};
type Tab = keyof typeof TABS;
const EACH_TAB = Object.keys(TABS) as Tab[];

/** Every read this tab makes of the devices is answered and drawn. */
const settled = () =>
  waitFor(() => expect(devicesSection().queryByText("Loading name")).not.toBeInTheDocument());

beforeEach(() => signIn("holder"));

describe.each(EACH_TAB)("a device's page from the dialog's %s tab", (tab) => {
  describe.each(VIEWERS)("for the %s", (viewer) => {
    it.each(STATUSES)("links exactly the devices whose page opens, while %s", async (status) => {
      signIn(viewer);
      const opens = readable(viewer, status);
      open({ status }, inventory(opens));
      await TABS[tab]();
      await settled();
      // An instance is drawn with a link only while the reservation holds it.
      const expected = opens.filter((k) => !k.endsWith("instance") || LIVE.includes(status)).sort();
      await waitFor(() => expect(linkedKinds()).toEqual(expected));
      for (const kind of expected) {
        expect(devicesSection().getByRole("link", { name: NAME[kind] })).toHaveAttribute(
          "href",
          `/inventory/${ID[kind]}`,
        );
      }
      for (const kind of KINDS) expect(document.body.textContent).not.toContain(ID[kind].slice(0, 8));
    });
  });

  it.each(ENDED)(
    "offers an admin no page of a destroyed instance that an older device list still names, after %s",
    async (status) => {
      signIn("admin");
      const kept = { [ID["ungranted instance"]]: NAME["ungranted instance"] };
      const gone = ID["ungranted instance"];
      open(
        { status, device_ids: [ID["granted device"], gone], device_names: kept },
        inventory(["granted device"]),
        new Map([[ID["granted device"], NAME["granted device"]], [gone, NAME["ungranted instance"]]]),
      );
      await TABS[tab]();
      await waitFor(() => expect(linkedKinds()).toEqual(["granted device"]));
      expect(devicesSection().getByText(NAME["ungranted instance"])).toBeInTheDocument();
    },
  );

  it.each([
    ["a click", async (link: HTMLElement) => userEvent.click(link)],
    [
      "the keyboard alone",
      async (link: HTMLElement) => {
        const user = userEvent.setup();
        await tabTo(user, link);
        await user.keyboard("{Enter}");
      },
    ],
  ])("opens the instance's page for its holder by %s", async (_how, press) => {
    open({ device_ids: [ID["ungranted instance"]] }, inventory(["ungranted instance"]));
    await TABS[tab]();
    await press(await screen.findByRole("link", { name: NAME["ungranted instance"] }));
    expect(screen.getByTestId("where")).toHaveTextContent(`/inventory/${ID["ungranted instance"]}`);
  });

  it("links a readable device that has no name by the words that stand for it", async () => {
    const unnamed = device("ungranted instance", " ");
    open({ device_ids: [unnamed.id] }, [
      batch(() => HttpResponse.json({ items: [unnamed] })),
      byId(() => HttpResponse.json(unnamed)),
    ]);
    await TABS[tab]();
    expect(await screen.findByRole("link", { name: "Unnamed device" })).toHaveAttribute(
      "href",
      `/inventory/${unnamed.id}`,
    );
  });

  it("offers no page while the read is out, and the page once it answers", async () => {
    let release = () => {};
    const held = new Promise<void>((r) => (release = r));
    const asked = vi.fn();
    const late = async (body: object) => {
      asked();
      await held;
      return HttpResponse.json(body);
    };
    const vm = device("ungranted instance");
    open(
      { device_ids: [vm.id] },
      [batch(() => late({ items: [vm] })), byId(() => late(vm))],
      new Map([[vm.id, vm.name]]),
    );
    await TABS[tab]();
    await waitFor(() => expect(asked).toHaveBeenCalled());
    expect(linkedKinds()).toEqual([]);
    release();
    expect(await devicesSection().findByRole("link", { name: vm.name })).toBeInTheDocument();
  });

  it.each([
    ["a 503", down],
    ["no answer", () => HttpResponse.error()],
    ["a 404", notFound],
  ])("offers no page when the first read gets %s", async (_what, answer) => {
    const asked = vi.fn();
    const failing = () => {
      asked();
      return answer();
    };
    open({ device_ids: [ID["granted device"]] }, [batch(failing), byId(failing)]);
    await TABS[tab]();
    await waitFor(() => expect(asked).toHaveBeenCalled());
    await settled();
    expect(linkedKinds()).toEqual([]);
  });

  it("keeps the page through a failed refresh, and drops it once a refresh answers without the device", async () => {
    const vm = "ungranted instance";
    const { client } = open({ device_ids: [ID[vm]] }, inventory([vm]));
    await TABS[tab]();
    await waitFor(() => expect(linkedKinds()).toEqual([vm]));

    const failed = vi.fn();
    const failing = () => {
      failed();
      return down();
    };
    server.use(batch(failing), byId(failing));
    await act(() => client.invalidateQueries({ queryKey: ["devices"] }));
    expect(failed).toHaveBeenCalled();
    // The failure is drawn in a later task than the one the read ends in.
    await act(() => new Promise((r) => setTimeout(r, 20)));
    const refused = client.getQueryCache().findAll({
      queryKey: ["devices"],
      predicate: (q) => q.state.status === "error",
    });
    expect(refused.length).toBeGreaterThan(0);
    expect(linkedKinds()).toEqual([vm]);
    expect(devicesSection().getByRole("link", { name: NAME[vm] })).toBeInTheDocument();

    server.use(...inventory([]));
    await act(() => client.invalidateQueries({ queryKey: ["devices"] }));
    await waitFor(() => expect(linkedKinds()).toEqual([]));
  });

  it("drops the instance's page when the reservation ends with the dialog open, whatever the last device read said", async () => {
    signIn("admin");
    const ids = [ID["granted device"], ID["ungranted instance"]];
    const { client } = open({ device_ids: ids }, inventory(KINDS));
    await TABS[tab]();
    await waitFor(() => expect(linkedKinds()).toEqual(["granted device", "ungranted instance"]));
    stored = { ...stored, status: "COMPLETED" };
    await act(() => client.invalidateQueries({ queryKey: ["reservations"] }));
    await waitFor(() => expect(linkedKinds()).toEqual(["granted device"]));
  });

  it("offers the instance's page when provisioning ends with the dialog open", async () => {
    const { client } = open(
      { status: "PENDING_PROVISION", device_ids: [ID["granted device"]] },
      inventory(["granted device", "ungranted instance"]),
    );
    await TABS[tab]();
    await waitFor(() => expect(linkedKinds()).toEqual(["granted device"]));
    stored = { ...stored, status: "ACTIVE", device_ids: [ID["granted device"], ID["ungranted instance"]] };
    await act(() => client.invalidateQueries({ queryKey: ["reservations"] }));
    await waitFor(() => expect(linkedKinds()).toEqual(["granted device", "ungranted instance"]));
  });
});

describe("the Details tab's one read", () => {
  it.each([
    ["an empty body", () => new HttpResponse(null, { status: 200 })],
    ["a body with no list", () => HttpResponse.json({ items: null })],
  ])("offers no page on %s, and keeps the names the listing holds", async (_what, answer) => {
    const asked = vi.fn();
    open(
      { device_ids: [ID["granted device"]] },
      [
        batch(() => {
          asked();
          return answer();
        }),
      ],
      new Map([[ID["granted device"], NAME["granted device"]]]),
    );
    await waitFor(() => expect(asked).toHaveBeenCalled());
    await act(() => new Promise((r) => setTimeout(r, 20)));
    expect(linkedKinds()).toEqual([]);
    expect(devicesSection().getByText(NAME["granted device"])).toBeInTheDocument();
  });

  it("an answer that comes after another reservation was opened gives that one no page", async () => {
    let release = () => {};
    const held = new Promise<void>((r) => (release = r));
    const asked = vi.fn();
    const answered = vi.fn();
    const first = ID["ungranted instance"];
    const { show } = open({ device_ids: [first] }, [
      batch(async (ids) => {
        if (!ids.includes(first)) return HttpResponse.json({ items: [] });
        asked();
        await held;
        answered();
        return HttpResponse.json({ items: [device("ungranted instance")] });
      }),
    ]);
    await waitFor(() => expect(asked).toHaveBeenCalled());
    const other = { ...BASE, id: "99999999-0000-4000-8000-000000000009", user_id: "x", device_ids: [ID["ungranted device"]] };
    stored = other;
    show(other);
    expect(await devicesSection().findByText("Hidden device")).toBeInTheDocument();
    release();
    await waitFor(() => expect(answered).toHaveBeenCalled());
    await act(() => new Promise((r) => setTimeout(r, 20)));
    expect(linkedKinds()).toEqual([]);
  });
});

describe("the Inventory tab's row beside the link", () => {
  it("a click on the name opens the page and not the ports, and a click on the rest of the row toggles them once", async () => {
    open({ device_ids: [ID["granted device"]] }, inventory(["granted device"]));
    await TABS.Inventory();
    const ports = await screen.findByRole("button", { name: `${NAME["granted device"]}, ports` });
    await userEvent.click(screen.getByText("RESERVED"));
    expect(ports).toHaveAttribute("aria-expanded", "true");
    await userEvent.click(ports);
    expect(ports).toHaveAttribute("aria-expanded", "false");
    await userEvent.click(screen.getByRole("link", { name: NAME["granted device"] }));
    expect(ports).toHaveAttribute("aria-expanded", "false");
    expect(screen.getByTestId("where")).toHaveTextContent(`/inventory/${ID["granted device"]}`);
  });

  it("a name that is no link toggles the ports, as the rest of the row does", async () => {
    open({ device_ids: [ID["ungranted device"]] }, inventory([]));
    await TABS.Inventory();
    await userEvent.click(await screen.findByText("Hidden device"));
    expect(screen.getByRole("button", { name: "Hidden device, ports" })).toHaveAttribute(
      "aria-expanded",
      "true",
    );
  });
});
