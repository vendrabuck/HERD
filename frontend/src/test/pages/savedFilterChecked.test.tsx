import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ComponentType } from "react";
import { beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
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
  /** Where the row's text stands; a closed confirm dialog may hold it too. */
  rowSelector: string;
  searchLabel: string;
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
    rowSelector: "td *",
    searchLabel: "Search devices",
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
    rowSelector: "td span",
    searchLabel: "Search reservations",
    others: [
      ["Status", "FAILED", "status"],
      ["Period", "past", "period"],
    ],
  },
];

type ListState = "failed" | "loading" | "loaded";

/** Serves the page; `list.state` decides how the checked list's next read ends. */
function serve(page: CheckedPage, state: ListState, values = [page.value, page.otherValue]) {
  const list = { state, values, held: false, release: () => {} };
  const rows: URLSearchParams[] = [];
  server.use(
    http.get(page.rowsPath, ({ request }) => {
      const params = new URL(request.url).searchParams;
      // The walk of every device name asks for 500 at a time; the page asks for 50.
      if (params.get("limit") === "50") rows.push(params);
      return HttpResponse.json({
        items: [page.row],
        total: 120,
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
    save(page);
    const served = await openIn(page, "loading");
    expect(shownText(page)).toBe(page.loadingText);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(served.rows).toHaveLength(0);

    await letListAnswer(page, served, "loading");
    await screen.findByText(page.rowText, { selector: page.rowSelector });
    expect(served.rows.map((params) => params.get(page.field))).toEqual([page.value]);
    expect(sentFilters(page)).toEqual([]);
  });

  it("a failed list shows the rows unfiltered under the error, and Retry applies the saved filter", async () => {
    save(page);
    const served = await openIn(page, "failed");
    expect(served.rows).toHaveLength(1);
    expect(served.rows[0].has(page.field)).toBe(false);
    expect(shownText(page)).toBe(page.uncheckedText);
    const alert = panel().getByRole("alert");
    expect(alert).toHaveTextContent(`Could not load ${page.what}. the list is down`);
    expect(alert).toHaveTextContent(page.notApplied);

    await letListAnswer(page, served, "failed");
    await waitFor(() => expect(served.rows).toHaveLength(2));
    expect(served.rows[1].get(page.field)).toBe(page.value);
    expect(select(page).value).toBe(page.value);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(stored(page)).toEqual({ search: "", [page.field]: page.value });
    expect(sentFilters(page)).toEqual([]);
  });

  it("a Retry that fails again shows the error again and still keeps the value", async () => {
    save(page);
    const served = await openIn(page, "failed");
    served.list.state = "loading";
    fireEvent.click(panel().getByRole("button", { name: `Retry loading ${page.what}` }));
    // While the Retry runs the list reads as loading, and the rows stay.
    await waitFor(() => expect(panel().queryByRole("alert")).not.toBeInTheDocument());
    expect(shownText(page)).toBe(page.loadingText);
    expect(screen.getByText(page.rowText, { selector: page.rowSelector })).toBeInTheDocument();
    await waitFor(() => expect(served.list.held).toBe(true));

    served.list.state = "failed";
    await act(async () => served.list.release());
    expect(await panel().findByRole("alert")).toHaveTextContent(page.notApplied);
    expect(stored(page)).toEqual({ search: "", [page.field]: page.value });
    expect(sentFilters(page)).toEqual([]);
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

  it("a value the loaded list lacks is not sent, and the next save drops it", async () => {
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
  });
});

describe("Reservations: the Category filter's own cases (issue #2226)", () => {
  const page = PAGES[1];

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
