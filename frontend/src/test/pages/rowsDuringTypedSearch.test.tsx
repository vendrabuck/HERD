import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ComponentType } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Issue #2252: from the first keystroke that makes the search box's text
 * differ from the search applied, until the rows that answer the text are on
 * screen, no selection, bulk action, or destructive row action is taken. The
 * text applies 300 ms after the last keystroke. Every list page with a
 * multi-select is one row of PAGES and runs every test below, on the real
 * page, hooks, and API client.
 */

vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn(() => Promise.resolve({})),
  resetPreferences: vi.fn(),
}));
vi.mock("@/components/reservations/ReservationDetailModal", () => ({
  ReservationDetailModal: ({ reservation }: { reservation: object | null }) =>
    reservation ? <p>details open</p> : null,
}));
vi.mock("react-hot-toast", () => ({ default: { success: vi.fn(), error: vi.fn() } }));

import { server } from "../mocks/server";
import { createQueryClient } from "@/lib/createQueryClient";
import { InventoryPage } from "@/pages/InventoryPage";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { TopologyPage } from "@/pages/TopologyPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

const NAMES = ["alpha", "bravo", "target"] as const;
const DATES = { created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-02T00:00:00Z" };

interface ListPage {
  name: string;
  Page: ComponentType;
  /** The page's key in `saved_filters`. */
  prefKey: string;
  rowsPath: string;
  row: (name: string) => { id: string };
  loadingText: string;
  searchLabel: string;
  selectAllLabel: string;
  bulkAction: string;
  dialogTitle: string;
  /** Confirm's label for `count` rows. */
  confirmLabel: (count: number) => string;
  /** The request the bulk action sends for one row. */
  write: (id: string) => string;
  /** The row's own destructive controls, and the title of the dialog each opens (null: none). */
  rowActions: { label: (name: string) => string; dialogTitle: string | null }[];
  /** A row control that destroys nothing and so stays live, and what shows that it acted. */
  liveControl: (name: string) => string;
  liveEffect: () => HTMLElement;
}

const PAGES: ListPage[] = [
  {
    name: "Topologies",
    Page: TopologyPage,
    prefKey: "topologies",
    rowsPath: "/api/cabling/topologies",
    row: (name) => ({ id: `id-${name}`, name, created_by: "me-1", owner_name: "me", canvas_data: null, ...DATES }),
    loadingText: "Loading topologies...",
    searchLabel: "Search topologies",
    selectAllLabel: "Select all topologies on this page",
    bulkAction: "Delete selected",
    dialogTitle: "Delete Topologies",
    confirmLabel: (n) => `Delete ${n} topolog${n === 1 ? "y" : "ies"}`,
    write: (id) => `DELETE /api/cabling/topologies/${id}`,
    rowActions: [{ label: (name) => `Delete topology ${name}`, dialogTitle: "Delete topology?" }],
    liveControl: () => "Clone",
    liveEffect: () => screen.getByLabelText("Name for the clone"),
  },
  {
    name: "Inventory",
    Page: InventoryPage,
    prefKey: "inventory",
    rowsPath: "/api/inventory/devices",
    row: (name) => ({
      id: `id-${name}`,
      name,
      template_id: "t-1",
      template_name: "Switch",
      topology_type: "PHYSICAL",
      status: "AVAILABLE",
      field_data: {},
      ...DATES,
    }),
    loadingText: "Loading devices...",
    searchLabel: "Search devices",
    selectAllLabel: "Select all devices on this page",
    bulkAction: "Delete Selected",
    dialogTitle: "Delete devices",
    confirmLabel: () => "Delete",
    write: (id) => `DELETE /api/inventory/devices/${id}`,
    // A device's row holds Expand and Duplicate only.
    rowActions: [],
    liveControl: () => "Expand ports",
    liveEffect: () => screen.getByRole("button", { name: "Collapse ports" }),
  },
  {
    name: "Reservations",
    Page: ReservationsPage,
    prefKey: "reservations",
    rowsPath: "/api/reservations/",
    // The row's controls name a reservation by the first eight characters of its id.
    row: (name) => ({
      id: `${name.padEnd(8, "0")}-2222`,
      user_id: "me-1",
      owner_name: "me",
      status: "ACTIVE",
      topology_id: null,
      topology_type: "PHYSICAL",
      device_ids: ["d-1"],
      start_time: "2026-06-01T00:00:00Z",
      end_time: "2026-06-02T00:00:00Z",
      purpose: name,
    }),
    loadingText: "Loading reservations...",
    searchLabel: "Search reservations",
    selectAllLabel: "Select all reservations on this page",
    bulkAction: "Cancel selected",
    dialogTitle: "Cancel Reservations",
    confirmLabel: (n) => `Cancel ${n} reservation${n === 1 ? "" : "s"}`,
    write: (id) => `DELETE /api/reservations/${id}`,
    rowActions: [
      { label: (name) => `Cancel reservation ${name.padEnd(8, "0")}`, dialogTitle: "Cancel Reservation" },
      { label: (name) => `Release reservation ${name.padEnd(8, "0")}`, dialogTitle: null },
    ],
    liveControl: (name) => `Details of reservation ${name.padEnd(8, "0")}`,
    liveEffect: () => screen.getByText("details open"),
  },
];

/** The list route, whose answers `hold` keeps back, and every request that would change something. */
function serve(page: ListPage) {
  const reads: (string | null)[] = [];
  const writes: string[] = [];
  let gate: Promise<void> | null = null;
  let open = () => {};
  const recordWrite = ({ request }: { request: Request }) => {
    writes.push(`${request.method} ${new URL(request.url).pathname}`);
    return HttpResponse.json({});
  };
  server.use(
    http.get(page.rowsPath, async ({ request }) => {
      const params = new URL(request.url).searchParams;
      // The walk of every device name asks for 500 at a time; the page asks for 50.
      if (params.get("limit") !== "50") {
        return HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 });
      }
      const search = params.get("search") ?? "";
      reads.push(search);
      if (gate) await gate;
      const items = NAMES.filter((name) => name.includes(search)).map(page.row);
      return HttpResponse.json({ items, total: items.length, skip: 0, limit: 50 });
    }),
    http.get("/api/inventory/devices", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get("/api/inventory/templates", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get("/api/reservations/purpose-categories", () => HttpResponse.json({ categories: [] })),
    http.delete("*", recordWrite),
    http.post("*", recordWrite),
    http.put("*", recordWrite),
  );
  return {
    reads,
    writes,
    hold: () => void (gate = new Promise((resolve) => (open = resolve))),
    release: () => {
      gate = null;
      open();
    },
  };
}

const table = () => within(screen.getByRole("table"));
const selectAll = (page: ListPage) => table().getByRole("checkbox", { name: page.selectAllLabel });
const boxes = () => table().getAllByRole("checkbox");
const rowsBox = () => screen.getByRole("table").parentElement!;
const bulk = (page: ListPage) => screen.queryByRole("button", { name: page.bulkAction });
const shows = (name: string) => table().queryAllByText(name).length > 0;
const type = (page: ListPage, text: string) =>
  fireEvent.change(screen.getByLabelText(page.searchLabel), { target: { value: text } });
const dialog = (title: string) => screen.queryByRole("dialog", { name: title });

/** The page with its three rows on screen. */
async function openPage(page: ListPage) {
  const served = serve(page);
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <page.Page />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(boxes()).toHaveLength(NAMES.length + 1));
  /** How many actions the page has started, counted before any request is out. */
  const actions = () => client.getMutationCache().getAll().length;
  return { ...served, actions };
}

/** From here a timer fires only when a test advances the clock, so no pace of the host decides. */
const stopTheClock = () => vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
const advance = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));

function expectNoneSelectable() {
  for (const box of boxes()) {
    expect(box).toHaveAttribute("aria-disabled", "true");
    // Never `disabled`, which takes the focus from a box that has it.
    expect(box).toBeEnabled();
    fireEvent.click(box);
    expect(box).not.toBeChecked();
  }
}

/** Tries every way to act on the rows, and finds none that does anything. */
function expectNothingActs(page: ListPage) {
  expectNoneSelectable();
  expect(bulk(page)).not.toBeInTheDocument();
  for (const action of page.rowActions) {
    for (const name of NAMES) {
      const control = table().getByRole("button", { name: action.label(name) });
      expect(control).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(control);
      if (action.dialogTitle) expect(dialog(action.dialogTitle)).not.toBeInTheDocument();
    }
  }
}

/** Selects all, runs the bulk action, and confirms it for `count` rows. */
function runBulk(page: ListPage, count: number) {
  fireEvent.click(selectAll(page));
  fireEvent.click(bulk(page)!);
  fireEvent.click(
    within(dialog(page.dialogTitle)!).getByRole("button", { name: page.confirmLabel(count) }),
  );
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

beforeEach(() => {
  useAuthStore.setState({
    user: { id: "me-1", role: "admin", username: "admin", email: "a@b.c" },
  } as never);
  usePreferencesStore.getState().clear();
  usePreferencesStore.setState({ loaded: true });
});

afterEach(() => vi.useRealTimers());

describe.each(PAGES)("$name: a typed search that has no rows yet (issue #2252)", (page) => {
  it.each([0, 16, 80, 299])(
    "%i ms after a keystroke nothing is selected or sent, and the rows that answer it act",
    async (ms) => {
      const { reads, writes, hold, release } = await openPage(page);
      const readsBefore = reads.length;
      hold();
      stopTheClock();
      type(page, "target");
      await advance(ms);
      expectNothingActs(page);
      // Nothing is loading yet: the rows look as before and no status says so.
      expect(shows("alpha")).toBe(true);
      expect(rowsBox()).toHaveAttribute("aria-busy", "false");
      expect(rowsBox()).not.toHaveClass("opacity-50");
      expect(screen.queryByText(page.loadingText)).not.toBeInTheDocument();
      expect(reads).toHaveLength(readsBefore);

      // Applied, and its answer is out.
      await advance(300 - ms);
      vi.useRealTimers();
      await waitFor(() => expect(reads.at(-1)).toBe("target"));
      expect(rowsBox()).toHaveAttribute("aria-busy", "true");
      expectNothingActs(page);
      expect(writes).toEqual([]);

      release();
      await waitFor(() => expect(boxes()).toHaveLength(2));
      expect(shows("alpha")).toBe(false);
      for (const box of boxes()) {
        expect(box).not.toHaveAttribute("aria-disabled");
        expect(box).not.toBeChecked();
      }
      for (const action of page.rowActions) {
        expect(
          table().getByRole("button", { name: action.label("target") }),
        ).not.toHaveAttribute("aria-disabled");
      }
      runBulk(page, 1);
      await waitFor(() => expect(writes).toEqual([page.write(page.row("target").id)]));
    },
  );

  it.each([0, 16, 80, 299])(
    "a confirmation opened before the keystroke sends nothing %i ms after it",
    async (ms) => {
      const { writes } = await openPage(page);
      fireEvent.click(selectAll(page));
      fireEvent.click(bulk(page)!);
      const confirm = within(dialog(page.dialogTitle)!).getByRole("button", {
        name: page.confirmLabel(NAMES.length),
      });
      stopTheClock();
      type(page, "target");
      await advance(ms);
      fireEvent.click(confirm);
      vi.useRealTimers();
      await act(() => new Promise((resolve) => setTimeout(resolve, 0)));
      expect(writes).toEqual([]);
    },
  );

  it("Confirm of the closed bulk confirmation sends nothing, and of the open one acts", async () => {
    const { writes, actions } = await openPage(page);
    fireEvent.click(selectAll(page));
    fireEvent.click(bulk(page)!);
    const [keep, confirm] = within(dialog(page.dialogTitle)!).getAllByRole("button");
    fireEvent.click(keep);
    expect(dialog(page.dialogTitle)).not.toBeInTheDocument();
    // The selection stands, so only the closed dialog keeps Confirm from acting.
    expect(selectAll(page)).toBeChecked();
    // The dialog waits for what its Confirm returned, so let that settle.
    await act(async () => void fireEvent.click(confirm));
    expect(actions()).toBe(0);
    expect(writes).toEqual([]);

    fireEvent.click(bulk(page)!);
    fireEvent.click(confirm);
    expect(actions()).toBe(1);
    const all = NAMES.map((name) => page.write(page.row(name).id));
    await waitFor(() => expect([...writes].sort()).toEqual(all));
  });

  it("a text erased before it applies makes the same rows live again, with nothing selected", async () => {
    const { reads, writes } = await openPage(page);
    const readsBefore = reads.length;
    fireEvent.click(selectAll(page));
    expect(bulk(page)).toBeInTheDocument();
    stopTheClock();
    type(page, "t");
    expectNothingActs(page);
    type(page, "");
    for (const box of boxes()) {
      expect(box).not.toHaveAttribute("aria-disabled");
      expect(box).not.toBeChecked();
    }
    expect(bulk(page)).not.toBeInTheDocument();
    await advance(1_000);
    expect(reads).toHaveLength(readsBefore);
    fireEvent.click(selectAll(page));
    expect(bulk(page)).toBeInTheDocument();
    expect(writes).toEqual([]);
  });

  it("a saved search that arrives after a text was typed and erased does not leave the rows inert", async () => {
    await openPage(page);
    stopTheClock();
    type(page, "t");
    type(page, "");
    act(() => usePreferencesStore.setState({ savedFilters: { [page.prefKey]: { search: "target" } } }));
    // The box shows the person's empty text, and the saved search is applied.
    expect(screen.getByLabelText(page.searchLabel)).toHaveValue("");
    expectNoneSelectable();
    await advance(300);
    vi.useRealTimers();
    // The empty text applies in its turn, and its rows are live.
    await waitFor(() => expect(selectAll(page)).not.toHaveAttribute("aria-disabled"));
    expect(boxes()).toHaveLength(NAMES.length + 1);
    // It is saved over the saved search too.
    expect(usePreferencesStore.getState().savedFilters[page.prefKey]).toMatchObject({ search: "" });
    fireEvent.click(selectAll(page));
    expect(bulk(page)).toBeInTheDocument();
  });

  it("a row control that destroys nothing stays live", async () => {
    await openPage(page);
    stopTheClock();
    type(page, "target");
    fireEvent.click(table().getAllByRole("button", { name: page.liveControl("alpha") })[0]);
    expect(page.liveEffect()).toBeInTheDocument();
  });
});

/** Each destructive control a row holds, on each page that has one. */
const ROW_ACTIONS = PAGES.flatMap((page) =>
  page.rowActions.map((action) => ({ ...action, page, name: page.name, control: action.label("<row>") })),
);

describe.each(ROW_ACTIONS)("$name: a row's own '$control' (issue #2252)", ({ page, label, dialogTitle }) => {
  it("acts on its own row while the rows answer the filters shown", async () => {
    const { writes } = await openPage(page);
    fireEvent.click(table().getByRole("button", { name: label("bravo") }));
    if (dialogTitle) {
      fireEvent.click(within(dialog(dialogTitle)!).getAllByRole("button").at(-1)!);
    }
    await waitFor(() => expect(writes).toHaveLength(1));
    expect(writes[0]).toContain(page.row("bravo").id);
  });
});

describe.each(ROW_ACTIONS.filter((action) => action.dialogTitle !== null))(
  "$name: the confirmation of a row's own '$control' (issue #2252)",
  ({ page, label, dialogTitle }) => {
    it("closes at a keystroke, and an erased one does not open it again", async () => {
      const { writes } = await openPage(page);
      fireEvent.click(table().getByRole("button", { name: label("alpha") }));
      expect(dialog(dialogTitle!)).toBeInTheDocument();
      type(page, "target");
      expect(dialog(dialogTitle!)).not.toBeInTheDocument();
      type(page, "");
      expect(dialog(dialogTitle!)).not.toBeInTheDocument();
      expect(writes).toEqual([]);
    });

    it.each(["Keep", "a keystroke"])("its Confirm sends nothing once %s closed it", async (how) => {
      const { writes, actions } = await openPage(page);
      fireEvent.click(table().getByRole("button", { name: label("alpha") }));
      const [keep, confirm] = within(dialog(dialogTitle!)!).getAllByRole("button");
      if (how === "Keep") fireEvent.click(keep);
      else type(page, "target");
      expect(dialog(dialogTitle!)).not.toBeInTheDocument();
      fireEvent.click(confirm);
      expect(actions()).toBe(0);
      expect(writes).toEqual([]);
    });
  },
);
