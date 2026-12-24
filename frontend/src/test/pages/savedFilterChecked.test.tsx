import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, focusManager } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ComponentType } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";

// Issue #2226: a saved filter value that is checked against a list the page
// loads (a template, a purpose category) is dropped, from the request and from
// what is saved, only once that list was read and does not have it. Every page
// with such a filter is one row of PAGES and runs every test below.

const { patchPreferencesMock } = vi.hoisted(() => ({ patchPreferencesMock: vi.fn() }));
vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: patchPreferencesMock,
  resetPreferences: vi.fn(),
}));
vi.mock("@/components/reservations/ReservationDetailModal", () => ({
  ReservationDetailModal: () => null,
}));
vi.mock("react-hot-toast", () => ({ default: { success: vi.fn(), error: vi.fn() } }));

import { server } from "../mocks/server";
import { InventoryPage } from "@/pages/InventoryPage";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore, _flushPendingPatchForTest } from "@/stores/preferencesStore";

const TEMPLATE = "11111111-aaaa-bbbb-cccc-000000000001";
const OTHER_TEMPLATE = "11111111-aaaa-bbbb-cccc-000000000002";

interface CheckedPage {
  name: string;
  Page: ComponentType;
  /** The page's key in `saved_filters`. */
  prefKey: string;
  /** The checked filter: its label, saved key, and request parameter (the last two agree). */
  label: string;
  field: string;
  value: string;
  otherValue: string;
  /** What the select reads while the saved value cannot be checked. */
  uncheckedText: string;
  loadingText: string;
  /** The list the value is checked against, and its answer holding exactly `values`. */
  listPath: string;
  listAnswer: (values: string[]) => object;
  /** The list's name in the error, and the page's sentence about the saved filter. */
  what: string;
  notApplied: string;
  rowsPath: string;
  row: object;
  rowText: string;
  /** What the page says while rows are on their way. */
  rowsLoadingText: string;
  /** Where the row's text stands; a closed confirm dialog may hold it too. */
  rowSelector: string;
  searchLabel: string;
  selectAllLabel: string;
  /** What the page offers once a row is selected. */
  bulkAction: string;
  /** Every other filter of the page: label, value, saved key. */
  others: [string, string, string][];
}

const PAGES: CheckedPage[] = [
  {
    name: "Inventory",
    Page: InventoryPage,
    prefKey: "inventory",
    label: "Template",
    field: "template_id",
    value: TEMPLATE,
    otherValue: OTHER_TEMPLATE,
    uncheckedText: "Unknown template",
    loadingText: "Loading name",
    listPath: "/api/inventory/templates",
    listAnswer: (values) => ({
      items: values.map((id) => ({
        id,
        name: `name-${id.slice(-1)}`,
        template_type: "device",
        vendor: "",
        model: "",
      })),
      total: values.length,
      skip: 0,
      limit: 500,
    }),
    what: "templates",
    notApplied: "Your saved Template filter is not applied until the templates load.",
    rowsPath: "/api/inventory/devices",
    row: {
      id: "aaaaaaaa-1111-2222-3333-444444444444",
      name: "dev-a",
      template_id: TEMPLATE,
      template_name: "Switch",
      topology_type: "PHYSICAL",
      status: "AVAILABLE",
      field_data: {},
      created_at: "2026-01-01T00:00:00Z",
      updated_at: "2026-01-01T00:00:00Z",
    },
    rowText: "dev-a",
    rowsLoadingText: "Loading devices...",
    rowSelector: "td *",
    searchLabel: "Search devices",
    selectAllLabel: "Select all devices on this page",
    bulkAction: "Delete Selected",
    others: [
      ["Status", "OFFLINE", "status"],
      ["Topology", "CLOUD", "topology_type"],
    ],
  },
  {
    name: "Reservations",
    Page: ReservationsPage,
    prefKey: "reservations",
    label: "Category",
    field: "purpose_category",
    value: "training",
    otherValue: "qa_regression",
    uncheckedText: "Training",
    loadingText: "Training",
    listPath: "/api/reservations/purpose-categories",
    listAnswer: (values) => ({ categories: values }),
    what: "categories",
    notApplied: "Your saved Category filter is not applied until the categories load.",
    rowsPath: "/api/reservations/",
    row: {
      id: "00000001-2222-3333-4444-555555555555",
      user_id: "me-1",
      owner_name: "me",
      status: "ACTIVE",
      topology_id: null,
      topology_type: "PHYSICAL",
      device_ids: ["d-1"],
      start_time: "2026-06-01T00:00:00Z",
      end_time: "2026-06-02T00:00:00Z",
      purpose: "purpose one",
    },
    rowText: "purpose one",
    rowsLoadingText: "Loading reservations...",
    rowSelector: "td span",
    searchLabel: "Search reservations",
    selectAllLabel: "Select all reservations on this page",
    bulkAction: "Cancel selected",
    others: [
      ["Status", "FAILED", "status"],
      ["Period", "past", "period"],
    ],
  },
];

type ListState = "failed" | "loading" | "loaded";

/**
 * Serves the page. `list.state` decides how the checked list's next read ends.
 * The row answers every request but one that names `others[0]`, which matches
 * nothing; `rowsHeld` holds each request for rows until `releaseRows`.
 */
function serve(page: CheckedPage, state: ListState, values = [page.value, page.otherValue]) {
  const list = {
    state,
    values,
    held: false,
    release: () => {},
    rowsHeld: false,
    releaseRows: () => {},
  };
  const rows: URLSearchParams[] = [];
  server.use(
    http.get(page.rowsPath, async ({ request }) => {
      const params = new URL(request.url).searchParams;
      // The walk of every device name asks for 500 at a time; the page asks for 50.
      if (params.get("limit") === "50") {
        rows.push(params);
        if (list.rowsHeld) {
          await new Promise<void>((resolve) => {
            list.releaseRows = resolve;
          });
        }
      }
      const none = params.has(page.others[0][2]);
      return HttpResponse.json({
        items: none ? [] : [page.row],
        total: none ? 0 : 120,
        skip: Number(params.get("skip") ?? 0),
        limit: 50,
      });
    }),
    // After the rows: on Inventory the rows route is this same path, and the first match answers.
    http.get("/api/inventory/devices", () =>
      HttpResponse.json({ items: [], total: 0, skip: 0, limit: 500 }),
    ),
    http.get(page.listPath, async () => {
      if (list.state === "loading") {
        await new Promise<void>((resolve) => {
          list.held = true;
          list.release = resolve;
        });
      }
      if (list.state === "failed") {
        return HttpResponse.json({ detail: "the list is down" }, { status: 503 });
      }
      return HttpResponse.json(page.listAnswer(list.values));
    }),
  );
  return { list, rows };
}

function open(page: CheckedPage) {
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
}

const panel = () => within(screen.getByRole("region", { name: "Filters" }));
const select = (page: CheckedPage) => panel().getByLabelText(page.label) as HTMLSelectElement;
const shownText = (page: CheckedPage) => select(page).selectedOptions[0]?.textContent;
const pick = (label: string, value: string) =>
  fireEvent.change(panel().getByLabelText(label), { target: { value } });
const stored = (page: CheckedPage) => usePreferencesStore.getState().savedFilters[page.prefKey];
const save = (page: CheckedPage, extra: Record<string, unknown> = {}) =>
  usePreferencesStore.setState({
    savedFilters: { [page.prefKey]: { search: "", [page.field]: page.value, ...extra } },
  });

/** The page's saved filter in every preferences request sent so far, oldest first. */
function sentFilters(page: CheckedPage): Record<string, unknown>[] {
  _flushPendingPatchForTest();
  return patchPreferencesMock.mock.calls.flatMap(([patch]) => {
    const filter = patch.saved_filters?.[page.prefKey];
    return filter ? [filter] : [];
  });
}

/** Runs every timer a page or the store could still save from, then reads what was sent. */
async function sentAfterEveryTimer(page: CheckedPage) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5_000);
  });
  return sentFilters(page);
}

/** The page's own loading state: Inventory's skeleton or Reservations' sentence. */
const isLoadingRows = (status: HTMLElement) =>
  status.querySelector(".animate-pulse") !== null ||
  status.textContent === "Loading reservations...";
const row = (page: CheckedPage) => screen.queryByText(page.rowText, { selector: page.rowSelector });
const selectAll = (page: CheckedPage) =>
  screen.queryByRole("checkbox", { name: page.selectAllLabel }) as HTMLInputElement | null;
/** The box the previous view's rows stand in, dimmed and busy while they are out of date. */
const rowsBox = (page: CheckedPage) => row(page)?.closest("[aria-busy]");
const bulk = (page: CheckedPage) => screen.queryByRole("button", { name: page.bulkAction });
const retryButton = (page: CheckedPage) =>
  panel().getByRole("button", { name: `Retry loading ${page.what}` });

/** Opens the page and waits until the checked list is in `state`. */
async function openIn(page: CheckedPage, state: "failed" | "loading") {
  const served = serve(page, state);
  open(page);
  if (state === "failed") {
    // The rows are asked for only once the check is over, so they mark the failure.
    await screen.findByText(page.rowText, { selector: page.rowSelector });
  } else {
    // The handler is waiting, so the read is out; its answer has not come.
    await waitFor(() => expect(served.list.held).toBe(true));
  }
  return served;
}

/** Lets the checked list answer: Retry after a failure, else the held read. */
async function letListAnswer(
  page: CheckedPage,
  served: ReturnType<typeof serve>,
  from: "failed" | "loading",
) {
  served.list.state = "loaded";
  if (from === "failed") {
    fireEvent.click(panel().getByRole("button", { name: `Retry loading ${page.what}` }));
  } else {
    await act(async () => served.list.release());
  }
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn();
  HTMLDialogElement.prototype.close = vi.fn();
});

afterEach(() => {
  vi.useRealTimers();
  focusManager.setFocused(undefined);
});

beforeEach(() => {
  useAuthStore.setState({
    user: { id: "me-1", role: "admin", username: "admin", email: "a@b.c" },
  } as never);
  patchPreferencesMock.mockReset();
  patchPreferencesMock.mockResolvedValue({});
  usePreferencesStore.getState().clear();
  usePreferencesStore.setState({ loaded: true });
});

const UNREAD = ["failed", "loading"] as const;

describe.each(PAGES)("$name: a saved $label filter and the list it is checked against (issue #2226)", (page) => {
  describe.each(UNREAD)("while the list is %s", (state) => {
    it.each(page.others)(
      "a %s change keeps the saved value in what is saved, and no later save drops it",
      async (label, value, field) => {
        save(page);
        const served = await openIn(page, state);
        pick(label, value);
        const kept = { search: "", [page.field]: page.value, [field]: value };
        expect(sentFilters(page)).toEqual([kept]);
        expect(stored(page)).toEqual(kept);

        await letListAnswer(page, served, state);
        await waitFor(() => expect(served.rows.at(-1)?.get(page.field)).toBe(page.value));
        pick(label, "");
        expect(sentFilters(page)).toEqual([kept, { search: "", [page.field]: page.value }]);
      },
    );

    it("a typed search keeps the saved value in what is saved", async () => {
      save(page);
      await openIn(page, state);
      fireEvent.change(panel().getByLabelText(page.searchLabel), { target: { value: "abc" } });
      const kept = { search: "abc", [page.field]: page.value };
      await waitFor(() => expect(stored(page)).toEqual(kept));
      expect(sentFilters(page)).toEqual([kept]);
    });

    it("an explicit All erases the saved value for good", async () => {
      save(page);
      const served = await openIn(page, state);
      expect(select(page).value).toBe(page.value);
      pick(page.label, "");
      expect(select(page).value).toBe("");
      expect(sentFilters(page)).toEqual([{ search: "" }]);
      expect(screen.queryByText(page.notApplied, { exact: false })).not.toBeInTheDocument();

      await letListAnswer(page, served, state);
      await waitFor(() => expect(select(page).options.length).toBeGreaterThan(2));
      await screen.findByText(page.rowText, { selector: page.rowSelector });
      expect(select(page).value).toBe("");
      expect(served.rows.some((params) => params.has(page.field))).toBe(false);
    });

    it("Clear filters is offered for the saved value alone, and erases it", async () => {
      save(page);
      await openIn(page, state);
      fireEvent.click(panel().getByRole("button", { name: "Clear filters" }));
      expect(select(page).value).toBe("");
      expect(sentFilters(page)).toEqual([{ search: "" }]);
      expect(panel().queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
    });
  });

  it("while the list loads, holds the rows, shows no error, and saves nothing by itself", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    save(page);
    const served = await openIn(page, "loading");
    expect(shownText(page)).toBe(page.loadingText);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(served.rows).toHaveLength(0);
    expect(await sentAfterEveryTimer(page)).toEqual([]);

    await letListAnswer(page, served, "loading");
    await screen.findByText(page.rowText, { selector: page.rowSelector });
    expect(served.rows.map((params) => params.get(page.field))).toEqual([page.value]);
    expect(await sentAfterEveryTimer(page)).toEqual([]);
  });

  it("a failed list shows the rows unfiltered under the error, and Retry applies the saved filter", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    save(page);
    const served = await openIn(page, "failed");
    expect(served.rows).toHaveLength(1);
    expect(served.rows[0].has(page.field)).toBe(false);
    expect(shownText(page)).toBe(page.uncheckedText);
    const alert = panel().getByRole("alert");
    expect(alert).toHaveTextContent(`Could not load ${page.what}. the list is down`);
    expect(alert).toHaveTextContent(page.notApplied);
    expect(await sentAfterEveryTimer(page)).toEqual([]);

    await letListAnswer(page, served, "failed");
    await waitFor(() => expect(served.rows).toHaveLength(2));
    expect(served.rows[1].get(page.field)).toBe(page.value);
    expect(select(page).value).toBe(page.value);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(await sentAfterEveryTimer(page)).toEqual([]);
    expect(stored(page)).toEqual({ search: "", [page.field]: page.value });
  });

  it("while a Retry runs, the error, its sentence, and the focus on its button stay, and the rows stay live", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    save(page);
    const served = await openIn(page, "failed");
    served.list.state = "loading";
    const alert = panel().getByRole("alert");
    const button = retryButton(page);
    button.focus();
    fireEvent.click(button);
    await waitFor(() => expect(served.list.held).toBe(true));
    await waitFor(() => expect(button).toHaveTextContent("Retrying..."));
    expect(panel().getByRole("alert")).toBe(alert);
    expect(alert).toHaveTextContent(`Could not load ${page.what}. the list is down`);
    expect(alert).toHaveTextContent(page.notApplied);
    expect(document.activeElement).toBe(button);
    expect(shownText(page)).toBe(page.uncheckedText);

    // Another filter is asked for at once, so the old row does not stay under it.
    const [label, value, field] = page.others[0];
    pick(label, value);
    await waitFor(() => expect(served.rows.at(-1)?.get(field)).toBe(value));
    expect(served.rows.at(-1)?.has(page.field)).toBe(false);
    await waitFor(() => expect(row(page)).not.toBeInTheDocument());
    expect(selectAll(page)?.checked ?? false).toBe(false);

    // It fails again: the same error, never gone, and its button works again.
    served.list.state = "failed";
    await act(async () => served.list.release());
    await waitFor(() => expect(button).toHaveTextContent(/^Retry$/));
    expect(panel().getByRole("alert")).toBe(alert);
    expect(document.activeElement).toBe(button);
    const kept = { search: "", [page.field]: page.value, [field]: value };
    expect(await sentAfterEveryTimer(page)).toEqual([kept]);
  });

  it("a return to the window that reads a failed list again never removes the error", async () => {
    save(page);
    const served = await openIn(page, "failed");
    const alert = panel().getByRole("alert");
    served.list.state = "loading";
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(served.list.held).toBe(true));
    await waitFor(() => expect(alert).toHaveTextContent("Retrying..."));
    expect(panel().getByRole("alert")).toBe(alert);
    expect(alert).toHaveTextContent(page.notApplied);
    served.list.state = "failed";
    await act(async () => served.list.release());
    await waitFor(() => expect(alert).not.toHaveTextContent("Retrying..."));
    expect(panel().getByRole("alert")).toBe(alert);
  });

  // The rows on screen answer the filters applied, or the page says it is loading.
  describe("rows and the bulk selection", () => {
    /** The page as it stands when the preferences arrive after its first, unfiltered rows. */
    async function openThenLoadPreferences() {
      const served = serve(page, "loading");
      open(page);
      await screen.findByText(page.rowText, { selector: page.rowSelector });
      fireEvent.click(selectAll(page)!);
      expect(bulk(page)).toBeInTheDocument();
      act(() => save(page));
      return served;
    }

    it("while the list loads, rows fetched before are not shown under another filter", async () => {
      const served = await openThenLoadPreferences();
      const [label, value, field] = page.others[0];
      for (const change of [() => {}, () => pick(label, value)]) {
        change();
        expect(row(page)).not.toBeInTheDocument();
        expect(screen.queryAllByRole("status").some(isLoadingRows)).toBe(true);
        expect(screen.queryByText("(120)")).not.toBeInTheDocument();
      }
      expect(served.rows).toHaveLength(1);

      await letListAnswer(page, served, "loading");
      await waitFor(() => expect(served.rows.at(-1)?.get(page.field)).toBe(page.value));
      expect(served.rows.at(-1)?.get(field)).toBe(value);
      await waitFor(() => expect(screen.queryAllByRole("status").some(isLoadingRows)).toBe(false));
      expect(row(page)).not.toBeInTheDocument();
    });

    it("while the list loads, no row can be selected and no bulk action is offered", async () => {
      const served = await openThenLoadPreferences();
      expect(selectAll(page)).not.toBeInTheDocument();
      expect(bulk(page)).not.toBeInTheDocument();

      // The selection was made on other rows, so it does not come back either.
      await letListAnswer(page, served, "loading");
      await screen.findByText(page.rowText, { selector: page.rowSelector });
      expect(selectAll(page)).not.toBeChecked();
      expect(bulk(page)).not.toBeInTheDocument();
    });

    it("after a failure, another filter's rows are asked for at once, and until they come the old ones cannot be selected", async () => {
      save(page);
      const served = await openIn(page, "failed");
      fireEvent.click(selectAll(page)!);
      expect(bulk(page)).toBeInTheDocument();
      served.list.rowsHeld = true;
      const [label, value] = page.others[1];
      pick(label, value);
      await waitFor(() => expect(served.rows).toHaveLength(2));
      // Not the same request again: the change is in it.
      expect(String(served.rows[1])).not.toBe(String(served.rows[0]));
      expect(served.rows[1].has(page.field)).toBe(false);

      expect(rowsBox(page)).toHaveAttribute("aria-busy", "true");
      expect(rowsBox(page)).toHaveClass("opacity-50");
      const boxes = within(screen.getByRole("table")).getAllByRole("checkbox");
      expect(boxes).toHaveLength(2);
      for (const box of boxes) {
        expect(box).toHaveAttribute("aria-disabled", "true");
        fireEvent.click(box);
        expect(box).not.toBeChecked();
      }
      expect(bulk(page)).not.toBeInTheDocument();

      await act(async () => served.list.releaseRows());
      await waitFor(() => expect(selectAll(page)).not.toHaveAttribute("aria-disabled"));
      expect(rowsBox(page)).toHaveAttribute("aria-busy", "false");
      expect(rowsBox(page)).not.toHaveClass("opacity-50");
      expect(selectAll(page)).not.toBeChecked();
      expect(panel().getByRole("alert")).toHaveTextContent(page.notApplied);
    });

    /** Opens the page with its list loaded and its row on screen. */
    async function openLoaded() {
      const served = serve(page, "loaded");
      open(page);
      await screen.findByText(page.rowText, { selector: page.rowSelector });
      return served;
    }

    it.each([
      ["select-all", 0],
      ["row", 1],
    ])("while a changed filter's rows load, a status says so and a focused %s box keeps the focus", async (_box, index) => {
      const served = await openLoaded();
      expect(screen.queryByText(page.rowsLoadingText)).not.toBeInTheDocument();
      const box = within(screen.getByRole("table")).getAllByRole("checkbox")[index];
      box.focus();
      served.list.rowsHeld = true;
      pick(page.others[1][0], page.others[1][1]);
      await waitFor(() => expect(rowsBox(page)).toHaveAttribute("aria-busy", "true"));
      expect(document.activeElement).toBe(box);
      // A browser takes the focus from a disabled box; jsdom does not.
      expect(box).toBeEnabled();
      const status = screen.getByText(page.rowsLoadingText);
      expect(status.closest('[role="status"]')).not.toBeNull();
      // Outside the busy rows, whose changes assistive technology may hold back.
      expect(status.closest("[aria-busy]")).toBeNull();
      expect(status).toHaveClass("sr-only");

      await act(async () => served.list.releaseRows());
      await waitFor(() => expect(screen.queryByText(page.rowsLoadingText)).not.toBeInTheDocument());
      expect(document.activeElement).toBe(box);
    });

    it("a background read of the same view dims nothing and keeps the selection", async () => {
      const served = await openLoaded();
      fireEvent.click(selectAll(page)!);
      served.list.rowsHeld = true;
      const before = served.rows.length;
      act(() => {
        focusManager.setFocused(false);
        focusManager.setFocused(true);
      });
      await waitFor(() => expect(served.rows).toHaveLength(before + 1));
      expect(String(served.rows.at(-1))).toBe(String(served.rows[0]));
      expect(rowsBox(page)).toHaveAttribute("aria-busy", "false");
      expect(rowsBox(page)).not.toHaveClass("opacity-50");
      for (const box of within(screen.getByRole("table")).getAllByRole("checkbox")) {
        expect(box).toBeEnabled();
        expect(box).not.toHaveAttribute("aria-disabled");
        expect(box).toBeChecked();
      }
      expect(bulk(page)).toBeInTheDocument();
      expect(screen.queryByText(page.rowsLoadingText)).not.toBeInTheDocument();
      await act(async () => served.list.releaseRows());
    });

    it("an empty previous view says it is loading, undimmed, not that nothing matches", async () => {
      const served = await openLoaded();
      pick(page.others[0][0], page.others[0][1]);
      await screen.findByText(/match the current filters/);
      served.list.rowsHeld = true;
      pick(page.others[1][0], page.others[1][1]);
      const loading = await screen.findByText(page.rowsLoadingText);
      expect(loading.closest('[role="status"]')).not.toBeNull();
      expect(loading.closest(".opacity-50")).toBeNull();
      expect(loading.closest('[aria-busy="true"]')).toBeNull();
      expect(loading).not.toHaveClass("sr-only");
      expect(screen.queryByText(/match the current filters/)).not.toBeInTheDocument();
      await act(async () => served.list.releaseRows());
    });
  });

  it("when Retry applies the saved filter, the list goes back to its first page", async () => {
    save(page);
    const served = await openIn(page, "failed");
    fireEvent.click(screen.getByText("Next"));
    await waitFor(() => expect(served.rows.at(-1)?.get("skip")).toBe("50"));
    await letListAnswer(page, served, "failed");
    await waitFor(() => expect(served.rows.at(-1)?.get(page.field)).toBe(page.value));
    expect(
      served.rows.filter((params) => params.has(page.field)).map((params) => params.get("skip")),
    ).toEqual(["0"]);
  });

  it("with no saved value, a failed list shows the error without the saved-filter sentence", async () => {
    const served = serve(page, "failed");
    open(page);
    const alert = await panel().findByRole("alert");
    expect(alert).toHaveTextContent(`Could not load ${page.what}. the list is down`);
    expect(alert).not.toHaveTextContent("saved");
    await screen.findByText(page.rowText, { selector: page.rowSelector });
    expect(served.rows).toHaveLength(1);
    expect(panel().queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
  });

  it("a value the loaded list lacks is not sent, and a save of another filter does not name it", async () => {
    save(page);
    const { rows } = serve(page, "loaded", [page.otherValue]);
    open(page);
    await screen.findByText(page.rowText, { selector: page.rowSelector });
    expect(select(page).value).toBe("");
    expect(rows.map((params) => params.has(page.field))).toEqual([false]);
    expect(sentFilters(page)).toEqual([]);
    const [label, value, field] = page.others[0];
    pick(label, value);
    expect(sentFilters(page)).toEqual([{ search: "", [field]: value }]);
    // Another tab may have saved a value the list has since (issue #2271).
    expect(patchPreferencesMock.mock.lastCall?.[0].saved_filter_fields).toEqual({
      [page.prefKey]: [field],
    });
  });
});

describe("Reservations: the Category filter's own cases (issue #2226)", () => {
  const page = PAGES[1];

  it("a Retry that applies the category takes a fresh period anchor, as choosing it does", async () => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date("2030-01-01T00:00:00Z") });
    save(page, { period: "past" });
    const served = await openIn(page, "failed");
    expect(served.rows.at(-1)?.get("ends_before")).toBe("2030-01-01T00:00:00.000Z");
    vi.setSystemTime(new Date("2030-01-01T01:00:00Z"));
    await letListAnswer(page, served, "failed");
    await waitFor(() => expect(served.rows.at(-1)?.get("purpose_category")).toBe("training"));
    expect(served.rows.at(-1)?.get("ends_before")).toBe("2030-01-01T01:00:00.000Z");
    vi.setSystemTime(new Date("2030-01-01T02:00:00Z"));
    pick("Category", "qa_regression");
    await waitFor(() => expect(served.rows.at(-1)?.get("purpose_category")).toBe("qa_regression"));
    expect(served.rows.at(-1)?.get("ends_before")).toBe("2030-01-01T02:00:00.000Z");
  });

  it("a saved Unclassified is sent while the category list is failed: it is not checked", async () => {
    save(page, { purpose_category: "none" });
    const { rows } = await openIn(page, "failed");
    expect(rows.map((params) => params.get("purpose_category"))).toEqual(["none"]);
    expect(select(page).value).toBe("none");
    expect(panel().getByRole("alert")).not.toHaveTextContent("saved");
  });

  it("an answer with no category list is a failed read, so the saved value is kept", async () => {
    save(page);
    const { rows } = serve({ ...page, listAnswer: () => ({}) }, "loaded");
    open(page);
    await screen.findByText(page.rowText, { selector: page.rowSelector });
    expect(rows[0].has("purpose_category")).toBe(false);
    expect(panel().getByRole("alert")).toHaveTextContent(page.notApplied);
    pick("Status", "FAILED");
    expect(sentFilters(page)).toEqual([
      { search: "", purpose_category: "training", status: "FAILED" },
    ]);
  });
});
