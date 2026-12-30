import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, focusManager, notifyManager } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import type { ComponentType } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";

// Issue #2253: nothing is saved over preferences that were never read. The real
// layout, pages, store, and API client run here against a preferences service
// kept in memory that merges a PATCH as user-profile does (OPS-PREF-3 and
// OPS-PREF-14), so what a save destroys on the server is what these tests see.
// Every page that saves filters is one row of PAGES and runs every test below.
// Issue #2273: an emptied search box is such a change too. Issue #2271: nor is
// anything saved over a value another tab stored since this one read. Issues #2272
// and #2274: a change is saved, or the page says that it is not, whatever failed.

vi.mock("react-hot-toast", () => ({ default: { success: vi.fn(), error: vi.fn() } }));

import { server } from "../mocks/server";
import { AppLayout } from "@/components/layout/AppLayout";
import { InventoryPage } from "@/pages/InventoryPage";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { TopologyPage } from "@/pages/TopologyPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

const TEMPLATE = "11111111-aaaa-bbbb-cccc-000000000001";
const OTHER_TEMPLATE = "11111111-aaaa-bbbb-cccc-000000000002";
const DATES = { created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-02T00:00:00Z" };
const NOTICE = "Could not load your saved list settings.";
const NOTE =
  "Lists open with the default filters, sorting, and rows per page. " +
  "Changes you make now are kept for this visit and saved once your settings load.";
const RETRY = { name: "Retry loading your saved list settings" };
const SAVE_NOTICE = "Could not save your list settings.";
const SAVE_NOTE =
  "Your latest changes to filters, sorting, or rows per page are kept for this visit " +
  "but are not saved yet. HERD tries again when you make another change or open another page.";
const RETRY_SAVE = { name: "Retry saving your list settings" };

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
  /** Every select of the filter panel: its label, saved key, the value it is read
   * with, another value to pick, and the value that clears it. */
  selects: [label: string, field: string, read: string, picked: string, cleared: string][];
  /** A row of the page's list that a search finds by `name`. */
  row: (name: string) => object;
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
    selects: [
      ["Status", "status", "RESERVED", "OFFLINE", ""],
      ["Template", "template_id", TEMPLATE, OTHER_TEMPLATE, ""],
      ["Topology", "topology_type", "CLOUD", "PHYSICAL", ""],
    ],
    row: (name) => ({
      id: `id-${name}`,
      name,
      template_id: TEMPLATE,
      template_name: "Switch",
      topology_type: "PHYSICAL",
      status: "AVAILABLE",
      field_data: {},
      ...DATES,
    }),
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
    selects: [
      ["Status", "status", "ACTIVE", "FAILED", ""],
      ["Category", "purpose_category", "training", "qa_regression", ""],
      ["Period", "period", "past", "current", ""],
    ],
    row: (name) => ({
      id: `id-${name}`,
      user_id: "me-1",
      owner_name: "alice",
      status: "ACTIVE",
      topology_id: null,
      topology_type: "PHYSICAL",
      device_ids: ["d-1"],
      start_time: "2026-06-01T00:00:00Z",
      end_time: "2026-06-02T00:00:00Z",
      purpose: name,
    }),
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
    selects: [["Owner", "owner", "mine", "mine", "all"]],
    row: (name) => ({
      id: `id-${name}`,
      name,
      created_by: "me-1",
      owner_name: "alice",
      canvas_data: null,
      ...DATES,
    }),
  },
];

type Stored = {
  saved_filters: Record<string, unknown>;
  page_sizes: Record<string, number>;
  extras: Record<string, unknown>;
};
/** How the next preferences read ends; "held" waits for `release`. */
type ReadMode = "ok" | "failed" | "held" | "misshapen";

/** How a PATCH ends; "invalid" is refused for what it holds, "held" never answers. */
type SaveMode = "ok" | "failed" | "invalid" | "held";

/** The preferences service in memory: what is stored, every PATCH body, every read. */
function servePreferences(stored: Stored, mode: ReadMode) {
  const prefs = {
    stored,
    mode,
    saveMode: "ok" as SaveMode,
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
      const body = (await request.json()) as Partial<Stored> & {
        saved_filter_fields?: Record<string, string[]>;
      };
      prefs.patches.push(body);
      if (prefs.saveMode === "held") await new Promise(() => {});
      if (prefs.saveMode === "failed") {
        return HttpResponse.json({ detail: "saving is down" }, { status: 503 });
      }
      if (prefs.saveMode === "invalid") {
        const item = { type: "value_error", loc: ["body", "saved_filters"], msg: "too large" };
        return HttpResponse.json({ detail: [item] }, { status: 422 });
      }
      const filters = { ...body.saved_filters };
      for (const [key, names] of Object.entries(body.saved_filter_fields ?? {})) {
        const sent = filters[key] as Record<string, unknown>;
        const kept = { ...(prefs.stored.saved_filters[key] as Record<string, unknown>) };
        for (const name of names) {
          if (name in sent) kept[name] = sent[name];
          else delete kept[name];
        }
        filters[key] = kept;
      }
      prefs.stored = {
        saved_filters: { ...prefs.stored.saved_filters, ...filters },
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

/** The names of a page's two rows: only the stored search finds the first. */
const rowNames = (page: FilterPage) => [`${page.saved.search}-row`, "typed again"];

/** Serves the pages' lists (120 rows, so there is a next page) and records each list request. */
function serveLists(page: FilterPage) {
  const rows: URLSearchParams[] = [];
  const list = (served: FilterPage) =>
    http.get(served.rowsPath, ({ request }) => {
      const params = new URL(request.url).searchParams;
      // The walk of every device name asks for 500 at a time; a page asks for at most 200.
      if (params.get("limit") === "500") {
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 });
      }
      if (served === page) rows.push(params);
      const items = rowNames(served)
        .filter((name) => name.includes(params.get("search") ?? ""))
        .map(served.row);
      return HttpResponse.json({ items, total: 120, skip: 0, limit: 50 });
    });
  server.use(
    http.get("/api/auth/me", () =>
      HttpResponse.json({ id: "me-1", role: "admin", username: "alice", email: "a@b.c" }),
    ),
    http.get("/api/notifications/notifications/unread-count", () => HttpResponse.json({ count: 0 })),
    http.get("/api/notifications/notifications", () => HttpResponse.json({ items: [], total: 0 })),
    // The layout asks whether the AI feature is on; left unanswered, the read is still out
    // when a test waits for the page to settle.
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({
        items: [
          { id: TEMPLATE, name: "Switch", template_type: "device", vendor: "", model: "" },
          { id: OTHER_TEMPLATE, name: "Router", template_type: "device", vendor: "", model: "" },
        ],
        total: 2,
        skip: 0,
        limit: 500,
      }),
    ),
    http.get("/api/reservations/purpose-categories", () =>
      HttpResponse.json({ categories: ["training", "qa_regression"] }),
    ),
    ...PAGES.map(list),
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
  return client;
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
  notifyManager.setScheduler((draw) => setTimeout(draw, 0));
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
        {
          saved_filters: { [page.prefKey]: merged },
          saved_filter_fields: { [page.prefKey]: [field] },
          page_sizes: {},
          extras: {},
        },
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

/**
 * Issue #2273: a text typed and erased while the preferences are not read is
 * the choice "no search". In these tests (`openStopped`) a timer fires only when
 * the test advances the clock, so no pace of the host decides on which side of the
 * 300 ms a step falls.
 */
const TYPED = "typed";
/** When the text is erased, in ms after it was typed: it applies at 300. */
const ERASED_AT = [16, 60, 299, 301];
/** Between the typing and every erase above. */
const BEFORE_THE_ERASE = 8;

interface StoppedRun {
  page: FilterPage;
  prefs: ReturnType<typeof servePreferences>;
  rows: URLSearchParams[];
  /** Moves the clock to `ms` after the text is typed, and lets every request out by then land. */
  at: (ms: number) => Promise<void>;
  type: (text: string) => Promise<void>;
}

/** Turns the event loop, without moving the clock, until `done`. */
async function until(done: () => boolean) {
  for (let turn = 0; turn < 2_000 && !done(); turn++) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
      await new Promise((resolve) => setImmediate(resolve));
    });
  }
  expect(done()).toBe(true);
}

const preferencesLoaded = () => usePreferencesStore.getState().loaded;
const preferencesFailed = () => usePreferencesStore.getState().loadFailure !== null;
const searchOf = (params: URLSearchParams | undefined) => params?.get("search") ?? "";

/**
 * The invariant at any instant: the rows are those of the last request's
 * search, and they can be selected exactly while that is the search in the box.
 */
function expectRowsLiveOnlyWhenTheyAnswerTheBox({ page, rows }: StoppedRun) {
  const applied = searchOf(rows.at(-1));
  const table = within(screen.getByRole("table"));
  for (const name of rowNames(page)) {
    expect(table.queryAllByText(name).length > 0).toBe(name.includes(applied));
  }
  const live = control(page.searchLabel).value === applied;
  for (const box of table.getAllByRole("checkbox")) {
    if (live) {
      expect(box).not.toHaveAttribute("aria-disabled");
    } else {
      expect(box).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(box);
    }
    expect(box).not.toBeChecked();
  }
}

/** The page with its first rows, its preferences read held, and the clock `lead` ms short of the typing. */
async function openStopped(page: FilterPage, lead = 0): Promise<StoppedRun> {
  vi.useRealTimers();
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  // The query library draws an answer from a timer, which would wait for the stopped clock.
  notifyManager.setScheduler(queueMicrotask);
  const prefs = servePreferences(storedFor(page), "held");
  const rows = serveLists(page);
  const client = open(page);
  await until(() => prefs.reads === 1 && rows.length > 0 && client.isFetching() === 0);
  let now = -lead;
  /** The last text the person put in the box; null before the first. */
  let typed: string | null = null;
  const run: StoppedRun = {
    page,
    prefs,
    rows,
    at: async (ms) => {
      await act(async () => void (await vi.advanceTimersByTimeAsync(ms - now)));
      now = ms;
      await until(() => client.isFetching() === 0);
      if (typed !== null) expect(control(page.searchLabel).value).toBe(typed);
      expectRowsLiveOnlyWhenTheyAnswerTheBox(run);
      if (!preferencesLoaded()) expect(prefs.patches).toEqual([]);
    },
    type: async (text) => {
      typed = text;
      fireEvent.change(control(page.searchLabel), { target: { value: text } });
      await run.at(now);
    },
  };
  return run;
}

/** The held read answers. */
async function answer({ prefs }: StoppedRun) {
  prefs.mode = "ok";
  prefs.release();
  await until(preferencesLoaded);
}

/** Runs past every debounce: the box, the rows, and what is stored all hold `search`. */
async function expectAtRestWith(run: StoppedRun, from: number, search: string) {
  const { page, prefs, rows } = run;
  for (const ms of [0, 150, 299, 300, 499, 2_000]) await run.at(from + ms);
  expect(control(page.searchLabel).value).toBe(search);
  expect(searchOf(rows.at(-1))).toBe(search);
  expect(within(screen.getByRole("table")).getAllByRole("checkbox")[0]).not.toHaveAttribute(
    "aria-disabled",
  );
  const saved = { ...page.saved, search };
  expect(prefs.patches.at(-1)).toEqual({
    saved_filters: { [page.prefKey]: saved },
    saved_filter_fields: { [page.prefKey]: ["search"] },
    page_sizes: {},
    extras: {},
  });
  const before = storedFor(page);
  expect(prefs.stored).toEqual({
    ...before,
    saved_filters: { ...before.saved_filters, [page.prefKey]: saved },
  });
}

/** What each PATCH saved as the page's search, in order. */
const searchesSaved = ({ page, prefs }: StoppedRun) =>
  prefs.patches.map(
    (body) => (body.saved_filters as Record<string, { search: string }>)[page.prefKey].search,
  );

const ERASES = PAGES.flatMap((page) => ERASED_AT.map((erased) => ({ page, name: page.name, erased })));

describe.each(ERASES)("$name: a search erased $erased ms after it was typed (issue #2273)", ({ page, erased }) => {
  // The text was applied, and so saved, only when it was erased after 300 ms and
  // the read did not restart its wait by bringing another applied search.
  const applied = erased > 300;

  it.each([
    { when: "before the typing", readAt: -1, saves: applied ? [TYPED, ""] : [""] },
    { when: "between the typing and the erase", readAt: BEFORE_THE_ERASE, saves: [""] },
    { when: "50 ms after the erase", readAt: erased + 50, saves: applied ? [TYPED, ""] : [""] },
    { when: "long after the erase", readAt: erased + 2_000, saves: [""] },
  ])("is no search, applied and saved, when the first read answers $when", async ({ readAt, saves }) => {
    const run = await openStopped(page, 1);
    if (readAt < 0) await answer(run);
    await run.at(0);
    await run.type(TYPED);
    if (readAt >= 0 && readAt < erased) {
      await run.at(readAt);
      await answer(run);
    }
    await run.at(erased);
    await run.type("");
    if (readAt > erased) {
      await run.at(readAt);
      await answer(run);
    }
    await expectAtRestWith(run, Math.max(erased, readAt), "");
    expect(searchesSaved(run)).toEqual(saves);
  });

  it.each([
    { how: "a 503", mode: "failed", again: "Retry" },
    { how: "no answer in 15 s", mode: "held", again: "Retry" },
    { how: "an unusable body", mode: "misshapen", again: "Retry" },
    { how: "a 503", mode: "failed", again: "the hidden tab becoming visible" },
  ] as const)("is no search, applied and saved, when the first read ends in $how and $again reads again", async ({ mode, again }) => {
    // The failure lands between the typing and the erase; the read began 15 s before it.
    const run = await openStopped(page, 15_000 - BEFORE_THE_ERASE);
    await run.at(0);
    await run.type(TYPED);
    if (mode !== "held") {
      run.prefs.mode = mode;
      run.prefs.release();
    }
    await run.at(BEFORE_THE_ERASE);
    await until(preferencesFailed);
    await run.at(erased);
    await run.type("");
    await run.at(erased + 2_000);
    expect(control(page.searchLabel).value).toBe("");

    run.prefs.mode = "ok";
    if (again === "Retry") {
      fireEvent.click(screen.getByRole("button", RETRY));
    } else {
      act(() => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
    }
    await until(preferencesLoaded);
    await expectAtRestWith(run, erased + 2_000, "");
    expect(searchesSaved(run)).toEqual([""]);
  });
});

describe.each(PAGES)("$name: a search typed after the first read failed (issue #2273)", (page) => {
  it("and erased before it applied is no search, applied and saved, once Retry reads", async () => {
    const run = await openStopped(page);
    run.prefs.mode = "failed";
    run.prefs.release();
    await until(preferencesFailed);
    await run.type(TYPED);
    await run.at(60);
    await run.type("");
    await run.at(2_000);
    run.prefs.mode = "ok";
    fireEvent.click(screen.getByRole("button", RETRY));
    await until(preferencesLoaded);
    await expectAtRestWith(run, 2_000, "");
    expect(searchesSaved(run)).toEqual([""]);
  });
});

describe.each(PAGES)("$name: more than one text before the preferences are read (issue #2273)", (page) => {
  it.each([
    { what: "typed and erased twice", last: "" },
    { what: "typed, erased, and typed anew", last: "again" },
  ])("a text $what ends as the last one, applied and saved once", async ({ last }) => {
    const run = await openStopped(page);
    await run.type(TYPED);
    await run.at(60);
    await run.type("");
    await run.at(120);
    await run.type("again");
    if (last === "") {
      await run.at(180);
      await run.type("");
    }
    await run.at(2_000);
    await answer(run);
    await expectAtRestWith(run, 2_000, last);
    expect(searchesSaved(run)).toEqual([last]);
  });

  it("another filter changed meanwhile is saved by the read, and the emptied search 300 ms after it", async () => {
    const [label, value, field] = page.change;
    const run = await openStopped(page);
    await run.type(TYPED);
    await run.at(60);
    await run.type("");
    pick(label, value);
    await run.at(2_000);
    await answer(run);
    await run.at(4_000);
    expect(control(page.searchLabel).value).toBe("");
    expect(searchOf(run.rows.at(-1))).toBe("");
    expect(run.prefs.patches.map((body) => body.saved_filters)).toEqual([
      { [page.prefKey]: { ...page.saved, [field]: value } },
      { [page.prefKey]: { ...page.saved, [field]: value, search: "" } },
    ]);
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
    expect(prefs.patches).toEqual([
      { saved_filters: {}, saved_filter_fields: {}, page_sizes: { inventory: 100 }, extras: sort },
    ]);
    expect(prefs.stored).toEqual({
      ...before,
      page_sizes: { inventory: 100 },
      extras: { ...before.extras, ...sort },
    });
  });
});

describe.each(PAGES)("$name: another tab saved newer filters since this one read (issue #2271)", (page) => {
  /** What this tab reads: a value of its own in every control. */
  const read = {
    search: page.saved.search,
    ...Object.fromEntries(page.selects.map(([, field, value]) => [field, value])),
  };
  /** What the other tab has stored since: every field differs from what this tab holds. */
  const newer: Record<string, string> = Object.fromEntries(
    Object.keys(read).map((field) => [field, `newer-${field}`]),
  );

  /** Opens the page with `first` stored, lets it read that, then stores `newer` behind its back. */
  async function openThenStoreNewer(first: Record<string, string> = read) {
    const prefs = servePreferences({ ...storedFor(page), saved_filters: { [page.prefKey]: first } }, "ok");
    serveLists(page);
    open(page);
    await waitFor(() => expect(control(page.searchLabel).value).toBe(first.search));
    await settle();
    expect(prefs.patches).toEqual([]);
    prefs.stored = { ...prefs.stored, saved_filters: { [page.prefKey]: newer } };
    return prefs;
  }
  const storedNow = (prefs: ReturnType<typeof servePreferences>) =>
    prefs.stored.saved_filters[page.prefKey];
  const without = (field: string) =>
    Object.fromEntries(Object.entries(newer).filter(([key]) => key !== field));

  it.each(page.selects)("a %s picked here is saved, and nothing else", async (label, field, _read, picked) => {
    const { [field]: _own, ...rest } = read as Record<string, string>;
    const prefs = await openThenStoreNewer({ ...rest, search: page.saved.search });
    pick(label, picked);
    await settle();
    expect(prefs.patches).toHaveLength(1);
    expect(storedNow(prefs)).toEqual({ ...newer, [field]: picked });
  });

  it.each(page.selects)(
    "a %s cleared here is removed, and nothing else",
    async (label, field, _read, _picked, cleared) => {
      const prefs = await openThenStoreNewer();
      pick(label, cleared);
      await settle();
      expect(prefs.patches).toHaveLength(1);
      expect(storedNow(prefs)).toEqual(without(field));
    },
  );

  it.each(["typed", ""])("a search of %j is saved, and nothing else", async (text) => {
    const prefs = await openThenStoreNewer();
    fireEvent.change(control(page.searchLabel), { target: { value: text } });
    await settle();
    expect(prefs.patches).toHaveLength(1);
    expect(storedNow(prefs)).toEqual({ ...newer, search: text });
  });

  it("a change whose save failed replaces the newer value of its filter, and nothing else", async () => {
    const prefs = await openThenStoreNewer();
    const [label, value, field] = page.change;
    prefs.saveMode = "failed";
    pick(label, value);
    await settle();
    expect(storedNow(prefs)).toEqual(newer);
    prefs.saveMode = "ok";
    fireEvent.click(screen.getByRole("button", RETRY_SAVE));
    await waitFor(() => expect(storedNow(prefs)).toEqual({ ...newer, [field]: value }));
  });

  it("Clear filters clears the newer values too", async () => {
    const prefs = await openThenStoreNewer();
    fireEvent.click((await screen.findAllByRole("button", { name: "Clear filters" }))[0]);
    await settle();
    expect(storedNow(prefs)).toEqual({ search: "" });
  });
});

/** Hides the browser tab and shows it again, as the query library is told of it. */
const comeBackToTheTab = () =>
  act(async () => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });
/** What is said of the preferences; the account's own failure has its own strip (issue #2400). */
const alerts = () =>
  screen
    .queryAllByRole("alert")
    .map((alert) => alert.textContent)
    .filter((text) => !text?.startsWith("Could not load your account."));
const saveNotice = (reason: string) => `${SAVE_NOTICE} ${reason}${SAVE_NOTE}Retry`;

describe("a change is saved, or the page says that it is not (issues #2272 and #2274)", () => {
  const inventory = PAGES[0];
  const merged = { ...inventory.saved, status: "OFFLINE" };
  type Prefs = ReturnType<typeof servePreferences>;

  /** Where the two reads stand when the change is made. `me` is how `/auth/me` ends. */
  const READS: { reads: string; me: "ok" | "failed" | "held"; mode: ReadMode; letRead?: boolean }[] = [
    { reads: "both answered", me: "ok", mode: "ok" },
    { reads: "the preferences are out", me: "ok", mode: "held", letRead: true },
    { reads: "the preferences failed", me: "ok", mode: "failed", letRead: true },
    { reads: "/auth/me failed", me: "failed", mode: "ok" },
    { reads: "/auth/me never answers", me: "held", mode: "ok" },
    { reads: "both failed", me: "failed", mode: "failed", letRead: true },
  ];
  const SAVES = [
    { save: "is refused", saveMode: "failed", reason: "saving is down" },
    { save: "gets no answer in 15 s", saveMode: "held", reason: "The server did not answer." },
  ] as const;
  const AGAIN: Record<string, () => void | Promise<void>> = {
    Retry: () => void fireEvent.click(screen.getByRole("button", RETRY_SAVE)),
    "a page change": () => void goTo("Settings"),
    "a return to the hidden tab": comeBackToTheTab,
    "another change": () =>
      void fireEvent.change(screen.getByLabelText("Rows per page"), { target: { value: "100" } }),
  };

  const READS_AND_AGAIN = READS.flatMap((reads) =>
    Object.keys(AGAIN).map((again) => ({ ...reads, again })),
  );

  function serveMe(how: "ok" | "failed" | "held") {
    if (how === "ok") return;
    server.use(
      http.get("/api/auth/me", async () => {
        if (how === "held") await new Promise(() => {});
        return HttpResponse.json({ detail: "auth is down" }, { status: 503 });
      }),
    );
  }

  /** Opens the Inventory list, changes Status with the reads as given, and lets the read end well. */
  async function changeWith(reads: (typeof READS)[number], saveMode: SaveMode): Promise<Prefs> {
    const prefs = servePreferences(storedFor(inventory), reads.mode);
    prefs.saveMode = saveMode;
    serveLists(inventory);
    serveMe(reads.me);
    open(inventory);
    await waitFor(() => expect(prefs.reads).toBe(1));
    await settle();
    await screen.findByLabelText("Rows per page");
    pick("Status", "OFFLINE");
    await settle();
    if (reads.letRead) {
      expect(prefs.patches).toEqual([]);
      expect(alerts()).toHaveLength(reads.mode === "held" ? 0 : 1);
      await letReadSucceed(prefs);
      await settle();
    }
    return prefs;
  }

  it.each(READS)("$reads: the change is saved, and nothing is said", async (reads) => {
    const prefs = await changeWith(reads, "ok");
    expect(prefs.patches).toHaveLength(1);
    expect(prefs.stored.saved_filters.inventory).toEqual(merged);
    expect(prefs.reads).toBe(reads.mode === "failed" ? 2 : 1);
    expect(alerts()).toEqual([]);
  });

  describe.each(SAVES)("the save $save", ({ saveMode, reason }) => {
    it.each(READS_AND_AGAIN)(
      "$reads: said, kept, and saved on $again",
      async ({ again, ...reads }) => {
        const prefs = await changeWith(reads, saveMode);
        // Held for its answer, the save has failed 15 s after it was sent.
        await act(async () => void (await vi.advanceTimersByTimeAsync(15_000)));
        expect(alerts()).toEqual([saveNotice(reason)]);
        expect(prefs.patches).toHaveLength(1);
        expect(prefs.stored.saved_filters.inventory).toEqual(inventory.saved);
        expect(control("Status").value).toBe("OFFLINE");

        prefs.saveMode = "ok";
        await AGAIN[again]();
        await waitFor(() => expect(prefs.patches).toHaveLength(2));
        await waitFor(() => expect(alerts()).toEqual([]));
        await settle();
        expect(prefs.patches).toHaveLength(2);
        expect(prefs.patches[1]).toEqual({
          saved_filters: { inventory: merged },
          saved_filter_fields: { inventory: ["status"] },
          page_sizes: again === "another change" ? { inventory: 100 } : {},
          extras: {},
        });
        expect(prefs.stored.saved_filters.inventory).toEqual(merged);
      },
    );
  });

  it("the notice stays, with the focus of its Retry, until a save succeeds", async () => {
    const prefs = await changeWith(READS[0], "failed");
    const button = screen.getByRole("button", RETRY_SAVE);
    button.focus();
    prefs.saveMode = "held";
    fireEvent.click(button);
    await waitFor(() => expect(prefs.patches).toHaveLength(2));
    expect(button).toHaveTextContent("Retrying...");
    expect(button).toHaveFocus();
    // A page change while the save is out sends no second one.
    goTo("Settings");
    await settle();
    expect(prefs.patches).toHaveLength(2);
    expect(screen.getByRole("alert")).toHaveTextContent(SAVE_NOTICE);

    await act(async () => void (await vi.advanceTimersByTimeAsync(15_000)));
    expect(alerts()).toEqual([saveNotice("The server did not answer.")]);
    expect(button).toHaveFocus();
    prefs.saveMode = "ok";
    fireEvent.click(button);
    await waitFor(() => expect(alerts()).toEqual([]));
  });

  it("a change the service refuses is said, and holds back the later ones until it is corrected", async () => {
    const prefs = await changeWith(READS[0], "invalid");
    const refused = [saveNotice("saved_filters: too large")];
    expect(alerts()).toEqual(refused);
    fireEvent.change(screen.getByLabelText("Rows per page"), { target: { value: "100" } });
    await waitFor(() => expect(prefs.patches).toHaveLength(2));
    await settle();
    expect(alerts()).toEqual(refused);
    expect(prefs.stored).toEqual(storedFor(inventory));

    prefs.saveMode = "ok";
    pick("Status", "AVAILABLE");
    await waitFor(() => expect(alerts()).toEqual([]));
    expect(prefs.patches).toHaveLength(3);
    expect(prefs.stored.saved_filters.inventory).toEqual({ ...inventory.saved, status: "AVAILABLE" });
    expect(prefs.stored.page_sizes.inventory).toBe(100);
  });

  it("a save tried again on a page change says nothing new, and fails quietly", async () => {
    const prefs = await changeWith(READS[0], "failed");
    goTo("Settings");
    await waitFor(() => expect(prefs.patches).toHaveLength(2));
    expect(screen.getByRole("button", RETRY_SAVE)).toHaveTextContent(/^Retry$/);
    await settle();
    expect(alerts()).toEqual([saveNotice("saving is down")]);
  });

  it("never repeats a failed save by itself", async () => {
    const prefs = await changeWith(READS[0], "failed");
    await act(async () => void (await vi.advanceTimersByTimeAsync(10 * 60_000)));
    expect(prefs.patches).toHaveLength(1);
    expect(alerts()).toEqual([saveNotice("saving is down")]);
  });

  it("with /auth/me and the preferences failing, the page says so, and a page change asks again", async () => {
    const prefs = servePreferences(storedFor(inventory), "failed");
    serveLists(inventory);
    serveMe("failed");
    open(inventory);
    await waitFor(() => expect(alerts()).toEqual([`${NOTICE} preferences are down${NOTE}Retry`]));
    goTo("Settings");
    await waitFor(() => expect(prefs.reads).toBe(2));
    await settle();
    // Not by a timer.
    await act(async () => void (await vi.advanceTimersByTimeAsync(10 * 60_000)));
    expect(prefs.reads).toBe(2);
    expect(alerts()).toHaveLength(1);
  });

  it.each(["/auth/me failed", "both answered"])("%s: after a sign-out nothing is asked or saved", async (reads) => {
    const prefs = await changeWith(READS.find((r) => r.reads === reads)!, "failed");
    const readsBefore = prefs.reads;
    act(() => {
      useAuthStore.setState({ isAuthenticated: false } as never);
      usePreferencesStore.getState().clear();
    });
    expect(alerts()).toEqual([]);
    goTo("Settings");
    await comeBackToTheTab();
    await settle();
    expect(prefs.reads).toBe(readsBefore);
    expect(prefs.patches).toHaveLength(1);
  });
});
