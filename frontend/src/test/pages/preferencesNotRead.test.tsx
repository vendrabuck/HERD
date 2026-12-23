import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, focusManager } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ComponentType } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";

// Issue #2253: nothing is saved over preferences that were never read. The real
// layout, pages, store, and API client run here against a preferences service
// kept in memory that merges a PATCH one level deep, as user-profile does
// (OPS-PREF-3), so what a save destroys on the server is what these tests see.
// Every page that saves filters is one row of PAGES and runs every test below.

vi.mock("react-hot-toast", () => ({ default: { success: vi.fn(), error: vi.fn() } }));

import { server } from "../mocks/server";
import { AppLayout } from "@/components/layout/AppLayout";
import { InventoryPage } from "@/pages/InventoryPage";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { TopologyPage } from "@/pages/TopologyPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

const TEMPLATE = "11111111-aaaa-bbbb-cccc-000000000001";
const TOPOLOGY = {
  id: "topo-1",
  name: "Topo 1",
  created_by: "me-1",
  owner_name: "alice",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  canvas_data: null,
};
const NOTICE = "Could not load your saved list settings.";
const NOTE =
  "Lists open with the default filters, sorting, and rows per page. " +
  "Changes you make now are kept for this visit and saved once your settings load.";
const RETRY = { name: "Retry loading your saved list settings" };

interface FilterPage {
  name: string;
  Page: ComponentType;
  path: string;
  /** The page's key in `saved_filters`. */
  prefKey: string;
  rowsPath: string;
  /** Every field the page saves, with a value none of the changes below picks. */
  saved: Record<string, string>;
  /** The request parameters those fields send; a saved period sends an instant, so it is left out. */
  savedParams: Record<string, string>;
  /** A filter to change: its label, the value picked, its saved key. */
  change: [label: string, value: string, field: string];
  searchLabel: string;
}

const PAGES: FilterPage[] = [
  {
    name: "Inventory",
    Page: InventoryPage,
    path: "/inventory",
    prefKey: "inventory",
    rowsPath: "/api/inventory/devices",
    saved: { search: "router", status: "RESERVED", template_id: TEMPLATE, topology_type: "CLOUD" },
    savedParams: { search: "router", template_id: TEMPLATE, topology_type: "CLOUD" },
    change: ["Status", "OFFLINE", "status"],
    searchLabel: "Search devices",
  },
  {
    name: "Reservations",
    Page: ReservationsPage,
    path: "/reservations",
    prefKey: "reservations",
    rowsPath: "/api/reservations/",
    saved: { search: "lab", status: "ACTIVE", purpose_category: "training", period: "past" },
    savedParams: { search: "lab", purpose_category: "training" },
    change: ["Status", "FAILED", "status"],
    searchLabel: "Search reservations",
  },
  {
    name: "Topologies",
    Page: TopologyPage,
    path: "/topology",
    prefKey: "topologies",
    rowsPath: "/api/cabling/topologies",
    saved: { search: "edge" },
    savedParams: { search: "edge" },
    change: ["Owner", "mine", "owner"],
    searchLabel: "Search topologies",
  },
];

type Stored = {
  saved_filters: Record<string, unknown>;
  page_sizes: Record<string, number>;
  extras: Record<string, unknown>;
};
/** How the next preferences read ends; "held" waits for `release`. */
type ReadMode = "ok" | "failed" | "held" | "misshapen";

/** The preferences service in memory: what is stored, every PATCH body, every read. */
function servePreferences(stored: Stored, mode: ReadMode) {
  const prefs = {
    stored,
    mode,
    reads: 0,
    patches: [] as Record<string, unknown>[],
    release: () => {},
  };
  server.use(
    http.get("/api/user-profile/preferences", async () => {
      prefs.reads += 1;
      if (prefs.mode === "held") {
        await new Promise<void>((resolve) => {
          prefs.release = resolve;
        });
      }
      if (prefs.mode === "failed") {
        return HttpResponse.json({ detail: "preferences are down" }, { status: 503 });
      }
      if (prefs.mode === "misshapen") return HttpResponse.json({ user_id: "me-1" });
      return HttpResponse.json({ user_id: "me-1", updated_at: "", ...prefs.stored });
    }),
    http.patch("/api/user-profile/preferences", async ({ request }) => {
      const body = (await request.json()) as Partial<Stored>;
      prefs.patches.push(body);
      prefs.stored = {
        saved_filters: { ...prefs.stored.saved_filters, ...body.saved_filters },
        page_sizes: { ...prefs.stored.page_sizes, ...body.page_sizes },
        extras: { ...prefs.stored.extras, ...body.extras },
      };
      return HttpResponse.json({ user_id: "me-1", updated_at: "", ...prefs.stored });
    }),
  );
  return prefs;
}

/** What the person stored earlier: this page's filters, and values of other pages. */
const storedFor = (page: FilterPage): Stored => ({
  saved_filters: { [page.prefKey]: { ...page.saved }, elsewhere: { search: "other" } },
  page_sizes: { inventory: 25 },
  extras: { notifications: { channels: ["in_app"] } },
});

/** Serves the pages' lists (120 rows, so there is a next page) and records each list request. */
function serveLists(page: FilterPage) {
  const rows: URLSearchParams[] = [];
  const list = (path: string) =>
    http.get(path, ({ request }) => {
      const params = new URL(request.url).searchParams;
      // The walk of every device name asks for 500 at a time; a page asks for at most 200.
      if (path === page.rowsPath && params.get("limit") !== "500") rows.push(params);
      // The Topologies page shows its sortable headings only over a row.
      const items = path === "/api/cabling/topologies" ? [TOPOLOGY] : [];
      return HttpResponse.json({ items, total: 120, skip: 0, limit: 50 });
    });
  server.use(
    http.get("/api/auth/me", () =>
      HttpResponse.json({ id: "me-1", role: "admin", username: "alice", email: "a@b.c" }),
    ),
    http.get("/api/notifications/notifications/unread-count", () => HttpResponse.json({ count: 0 })),
    http.get("/api/notifications/notifications", () => HttpResponse.json({ items: [], total: 0 })),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({
        items: [{ id: TEMPLATE, name: "Switch", template_type: "device", vendor: "", model: "" }],
        total: 1,
        skip: 0,
        limit: 500,
      }),
    ),
    http.get("/api/reservations/purpose-categories", () =>
      HttpResponse.json({ categories: ["training"] }),
    ),
    ...PAGES.map((p) => list(p.rowsPath)),
  );
  return rows;
}

function open(page: FilterPage) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[page.path]}>
        <Routes>
          <Route element={<AppLayout />}>
            {PAGES.map((p) => (
              <Route key={p.path} path={p.path} element={<p.Page />} />
            ))}
            <Route path="*" element={<div>another page</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const panel = () => within(screen.getByRole("region", { name: "Filters" }));
const control = (label: string) => panel().getByLabelText(label) as HTMLInputElement;
const pick = (label: string, value: string) =>
  fireEvent.change(control(label), { target: { value } });
const goTo = (name: string) => fireEvent.click(screen.getByRole("link", { name }));

/** Runs every timer a page or the store could still save from, and lets its request land. */
async function settle() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5_000);
  });
}

/** Opens the page and waits until the preferences read has ended in `mode`, or is held. */
async function openUnread(page: FilterPage, mode: Exclude<ReadMode, "ok">) {
  const prefs = servePreferences(storedFor(page), mode);
  const rows = serveLists(page);
  open(page);
  await waitFor(() => expect(prefs.reads).toBe(1));
  await settle();
  return { prefs, rows };
}

/** Lets a read succeed: the held one, or a new one through the notice's Retry. */
async function letReadSucceed(prefs: ReturnType<typeof servePreferences>) {
  const held = prefs.mode === "held";
  prefs.mode = "ok";
  if (held) await act(async () => prefs.release());
  else fireEvent.click(screen.getByRole("button", RETRY));
}

beforeEach(() => {
  // Every timer is fake but still runs with the clock, so waitFor and MSW work
  // and `settle` can jump past every debounce.
  vi.useFakeTimers({ shouldAdvanceTime: true });
  useAuthStore.setState({ isAuthenticated: true, user: null } as never);
  usePreferencesStore.getState().clear();
});

afterEach(() => {
  vi.useRealTimers();
  focusManager.setFocused(undefined);
});

const UNREAD = ["failed", "held", "misshapen"] as const;

describe.each(PAGES)("$name: a change made while the preferences are not read (issue #2253)", (page) => {
  const [label, value, field] = page.change;

  it.each(UNREAD)(
    "is not sent while the read is %s, then saved once over what was stored",
    async (mode) => {
      const { prefs, rows } = await openUnread(page, mode);
      const before = structuredClone(prefs.stored);
      pick(label, value);
      // The page works meanwhile: the change is on screen and in the request.
      await waitFor(() => expect(rows.at(-1)?.get(field)).toBe(value));
      await settle();
      expect(prefs.patches).toEqual([]);
      expect(prefs.stored).toEqual(before);

      await letReadSucceed(prefs);
      const merged = { ...page.saved, [field]: value };
      await waitFor(() => expect(prefs.patches).toHaveLength(1));
      await settle();
      expect(prefs.patches).toEqual([
        { saved_filters: { [page.prefKey]: merged }, page_sizes: {}, extras: {} },
      ]);
      expect(prefs.stored).toEqual({
        ...before,
        saved_filters: { ...before.saved_filters, [page.prefKey]: merged },
      });
      // The stored values reach the page; the person's change stands.
      expect(control(label).value).toBe(value);
      expect(control(page.searchLabel).value).toBe(page.saved.search);
      expect(Object.fromEntries(rows.at(-1)!)).toMatchObject({ ...page.savedParams, [field]: value });
    },
  );

  it("is not sent when the read it was made during then fails, nor by a later change", async () => {
    const { prefs } = await openUnread(page, "held");
    const before = structuredClone(prefs.stored);
    pick(label, value);
    prefs.mode = "failed";
    await act(async () => prefs.release());
    await settle();
    fireEvent.change(control(page.searchLabel), { target: { value: "typed" } });
    await settle();
    expect(prefs.patches).toEqual([]);
    expect(prefs.stored).toEqual(before);

    await letReadSucceed(prefs);
    await waitFor(() => expect(prefs.patches).toHaveLength(1));
    expect(prefs.stored.saved_filters[page.prefKey]).toEqual({
      ...page.saved,
      search: "typed",
      [field]: value,
    });
  });

  it("is kept across a visit to another page", async () => {
    const { prefs } = await openUnread(page, "failed");
    pick(label, value);
    goTo("Settings");
    await settle();
    goTo(page.name === "Topologies" ? "Topology" : page.name);
    await settle();
    expect(control(label).value).toBe(value);
    expect(prefs.patches).toEqual([]);

    await letReadSucceed(prefs);
    await waitFor(() => expect(prefs.patches).toHaveLength(1));
    expect(prefs.stored.saved_filters[page.prefKey]).toEqual({ ...page.saved, [field]: value });
  });

  it("Clear filters is a choice of every filter: no stored one comes back", async () => {
    const { prefs, rows } = await openUnread(page, "failed");
    pick(label, value);
    // An empty list offers it a second time.
    fireEvent.click((await screen.findAllByRole("button", { name: "Clear filters" }))[0]);
    await settle();
    expect(prefs.patches).toEqual([]);

    await letReadSucceed(prefs);
    await waitFor(() => expect(prefs.patches).toHaveLength(1));
    await settle();
    expect(prefs.stored.saved_filters[page.prefKey]).toEqual({ search: "" });
    expect(control(page.searchLabel).value).toBe("");
    expect(rows.at(-1)!.has(field)).toBe(false);
    expect(rows.at(-1)!.has("search")).toBe(false);
  });

  it("stored filters that arrive late apply from the first page", async () => {
    const { prefs, rows } = await openUnread(page, "failed");
    fireEvent.click(await screen.findByRole("button", { name: "Next" }));
    await waitFor(() => expect(rows.at(-1)?.get("skip")).toBe("50"));

    await letReadSucceed(prefs);
    await waitFor(() => expect(rows.at(-1)?.get("search")).toBe(page.saved.search));
    await settle();
    expect(rows.at(-1)?.get("skip")).toBe("0");
    expect(rows.filter((p) => p.get("search") && p.get("skip") !== "0")).toEqual([]);
    expect(prefs.patches).toEqual([]);
  });

  it("a late read with nothing stored for the page leaves the person on their page", async () => {
    const prefs = servePreferences({ saved_filters: {}, page_sizes: {}, extras: {} }, "failed");
    const rows = serveLists(page);
    open(page);
    await screen.findByText(new RegExp(NOTICE));
    fireEvent.click(await screen.findByRole("button", { name: "Next" }));
    await waitFor(() => expect(rows.at(-1)?.get("skip")).toBe("50"));

    await letReadSucceed(prefs);
    await waitFor(() => expect(usePreferencesStore.getState().loaded).toBe(true));
    await settle();
    expect(rows.at(-1)?.get("skip")).toBe("50");
    expect(prefs.patches).toEqual([]);
  });
});

describe("Reservations: a saved period that arrives late (issue #2253)", () => {
  it("a late read takes a fresh period anchor for a saved period", async () => {
    vi.setSystemTime(new Date("2030-01-01T00:00:00Z"));
    const { prefs, rows } = await openUnread(PAGES[1], "failed");
    vi.setSystemTime(new Date("2030-01-01T09:00:00Z"));
    await letReadSucceed(prefs);
    await waitFor(() => expect(rows.at(-1)?.has("ends_before")).toBe(true));
    // Not the instant the page opened at, nine hours before.
    expect(rows.at(-1)?.get("ends_before")).toMatch(/^2030-01-01T09:00:/);
  });
});

describe("the notice that the preferences could not be read, and the read tried again (issue #2253)", () => {
  const inventory = PAGES[0];
  const alert = () => screen.getByRole("alert");

  it.each([
    ["failed", "preferences are down"],
    ["misshapen", "The server's answer could not be read."],
  ] as const)("a %s read is said once, with its reason and what happens to changes", async (mode, reason) => {
    await openUnread(inventory, mode);
    expect(screen.getAllByRole("alert")).toHaveLength(1);
    expect(alert()).toHaveTextContent(`${NOTICE} ${reason}${NOTE}Retry`);
    // The page under it works with its defaults.
    expect(control("Status").value).toBe("");
  });

  it("says nothing while the first read is out, or once a read succeeded with nothing stored", async () => {
    const { prefs } = await openUnread(inventory, "held");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    prefs.stored = { saved_filters: {}, page_sizes: {}, extras: {} };
    await letReadSucceed(prefs);
    await waitFor(() => expect(usePreferencesStore.getState().loaded).toBe(true));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("Retry stays with its focus while it runs, comes back on another failure, and goes on success", async () => {
    const { prefs } = await openUnread(inventory, "failed");
    const button = screen.getByRole("button", RETRY);
    button.focus();
    prefs.mode = "held";
    fireEvent.click(button);
    await waitFor(() => expect(prefs.reads).toBe(2));
    expect(button).toHaveTextContent("Retrying...");
    expect(button).toHaveFocus();
    expect(alert()).toHaveTextContent(NOTICE);

    prefs.mode = "failed";
    await act(async () => prefs.release());
    await waitFor(() => expect(button).toHaveTextContent(/^Retry$/));
    prefs.mode = "ok";
    fireEvent.click(button);
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
  });

  it("a page change reads again, without a word of it, until a read succeeds", async () => {
    const { prefs } = await openUnread(inventory, "failed");
    prefs.mode = "held";
    goTo("Settings");
    await waitFor(() => expect(prefs.reads).toBe(2));
    expect(screen.getByRole("button", RETRY)).toHaveTextContent(/^Retry$/);
    // A read is out: another page change does not start a second one.
    goTo("Templates");
    await settle();
    expect(prefs.reads).toBe(2);

    prefs.mode = "ok";
    await act(async () => prefs.release());
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    goTo("Inventory");
    await settle();
    expect(prefs.reads).toBe(2);
    expect(control("Status").value).toBe(inventory.saved.status);
  });

  it("a read with no answer within 15 seconds is a failed read, said so, and Retry works", async () => {
    const { prefs } = await openUnread(inventory, "held");
    const wait = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
    pick("Status", "OFFLINE");
    await wait(8_000);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    await wait(3_000);
    expect(alert()).toHaveTextContent(`${NOTICE} The server did not answer.`);
    expect(prefs.reads).toBe(1);
    expect(prefs.patches).toEqual([]);

    prefs.mode = "ok";
    fireEvent.click(screen.getByRole("button", RETRY));
    await waitFor(() => expect(prefs.patches).toHaveLength(1));
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(prefs.stored.saved_filters.inventory).toEqual({ ...inventory.saved, status: "OFFLINE" });
  });

  it("a hidden tab that becomes visible again reads again, until a read succeeds", async () => {
    const { prefs } = await openUnread(inventory, "failed");
    const comeBack = () =>
      act(async () => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
    await comeBack();
    await waitFor(() => expect(prefs.reads).toBe(2));
    await settle();
    prefs.mode = "ok";
    await comeBack();
    await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    await comeBack();
    await settle();
    expect(prefs.reads).toBe(3);
    expect(control("Status").value).toBe(inventory.saved.status);
  });

  it("is not read again for a person who has signed out", async () => {
    const { prefs } = await openUnread(inventory, "failed");
    // The layout is still mounted with its cached user, as before a redirect.
    act(() => useAuthStore.setState({ isAuthenticated: false } as never));
    await act(async () => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    goTo("Settings");
    await settle();
    expect(prefs.reads).toBe(1);
  });

  it("never repeats a failed read by itself", async () => {
    const { prefs } = await openUnread(inventory, "failed");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(10 * 60_000);
    });
    expect(prefs.reads).toBe(1);
  });

  it("rows per page and a sort chosen meanwhile are saved over the stored ones, and nothing else", async () => {
    const { prefs, rows } = await openUnread(inventory, "failed");
    const before = structuredClone(prefs.stored);
    fireEvent.change(await screen.findByLabelText("Rows per page"), { target: { value: "100" } });
    await waitFor(() => expect(rows.at(-1)?.get("limit")).toBe("100"));
    goTo("Topology");
    fireEvent.click(await screen.findByRole("button", { name: "Name" }));
    await settle();
    expect(prefs.patches).toEqual([]);

    await letReadSucceed(prefs);
    await waitFor(() => expect(prefs.patches).toHaveLength(1));
    const sort = { "sort:topologies": { sortBy: "name", sortDir: "asc" } };
    expect(prefs.patches).toEqual([{ saved_filters: {}, page_sizes: { inventory: 100 }, extras: sort }]);
    expect(prefs.stored).toEqual({
      ...before,
      page_sizes: { inventory: 100 },
      extras: { ...before.extras, ...sort },
    });
  });
});
