import { http, HttpResponse } from "msw";
import { act, render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider, focusManager } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

/**
 * Issue #2252: the Topologies page never selects or deletes, in bulk, rows
 * that do not answer the filters shown, nor deletes one by its row's own
 * Delete. The time before a typed search applies is in
 * rowsDuringTypedSearch.test.tsx, for every list page. The real page, hooks, and API client
 * run against a list route that filters as cabling does and whose answers a
 * test can hold, fail, or change.
 */

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

vi.mock("@/api/userProfile", () => ({
  getPreferences: vi.fn(),
  patchPreferences: vi.fn(() =>
    Promise.resolve({ user_id: "u", saved_filters: {}, page_sizes: {}, extras: {}, updated_at: "" }),
  ),
  resetPreferences: vi.fn(),
}));

const { toastSuccess, toastError } = vi.hoisted(() => ({
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
}));
vi.mock("react-hot-toast", () => ({ default: { success: toastSuccess, error: toastError } }));

vi.mock("@/api/bulk", () => ({ exportTopologies: vi.fn(), importTopologies: vi.fn() }));

import { server } from "../mocks/server";
import { topologyListKey } from "@/api/topologies";
import { createQueryClient } from "@/lib/createQueryClient";
import { TopologyPage } from "@/pages/TopologyPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

const ME = "me-id";
const LOADING = "Loading topologies...";

const topo = (name: string, createdBy = "other-id") => ({
  id: `id-of-${name}`,
  name,
  created_by: createdBy,
  owner_name: createdBy === ME ? "me" : "someone",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-02T00:00:00Z",
  canvas_data: null,
});
type Row = ReturnType<typeof topo>;

const ALPHA = topo("alpha");
const BRAVO = topo("bravo");
const TARGET = topo("target", ME);

/** The list route and the delete route. `list` is what a test changes while the page runs. */
function serve(items: Row[] = [ALPHA, BRAVO, TARGET]) {
  const reads: URLSearchParams[] = [];
  const deleted: string[] = [];
  let open = () => {};
  let gate: Promise<void> | null = null;
  const list = {
    items,
    /** How many of the next reads answer 500. */
    failures: 0,
    hold() {
      gate = new Promise((resolve) => (open = resolve));
    },
    release() {
      gate = null;
      open();
    },
  };
  server.use(
    http.get("/api/cabling/topologies", async ({ request }) => {
      const params = new URL(request.url).searchParams;
      reads.push(params);
      if (gate) await gate;
      if (list.failures > 0) {
        list.failures -= 1;
        return HttpResponse.json({ detail: "boom" }, { status: 500 });
      }
      const search = params.get("search")?.toLowerCase() ?? "";
      const matches = list.items.filter(
        (t) =>
          t.name.includes(search) && (params.get("owner") !== "mine" || t.created_by === ME),
      );
      // A second page, so a page change can be asked for: it holds the target.
      const page = params.get("skip") === "50" ? matches.filter((t) => t === TARGET) : matches;
      return HttpResponse.json({ items: page, total: 51, skip: 0, limit: 50 });
    }),
    http.delete("/api/cabling/topologies/:id", ({ params }) => {
      deleted.push(String(params.id));
      list.items = list.items.filter((t) => t.id !== params.id);
      return new HttpResponse(null, { status: 204 });
    }),
  );
  return { reads, deleted, list };
}

function open(retry: number | false = false) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry, retryDelay: 1 }, mutations: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <TopologyPage />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return client;
}

const rowLink = (name: string) => screen.queryByRole("link", { name });
const box = (name: string) => screen.getByRole("checkbox", { name: `Select topology ${name}` });
const selectAll = () => screen.getByRole("checkbox", { name: "Select all topologies on this page" });
const boxes = () => within(screen.getByRole("table")).getAllByRole("checkbox");
/** What the rows stand in, dimmed and busy while they are the previous view's. */
const rowsBox = () => screen.getByRole("table").parentElement!;
const selectionBar = () => screen.getByRole("status", { name: "Selection" });
const deleteSelected = () => screen.queryByRole("button", { name: "Delete selected" });
const dialog = () => screen.queryByRole("dialog", { name: "Delete Topologies" });
/** The rows' own Delete buttons, and the dialog one opens. */
const rowDeletes = () =>
  within(screen.getByRole("table")).getAllByRole("button", { name: /^Delete topology/ });
const rowDialog = () => screen.queryByRole("dialog", { name: "Delete topology?" });
const typeSearch = (value: string) =>
  fireEvent.change(screen.getByLabelText("Search topologies"), { target: { value } });

function expectInert() {
  expect(rowsBox()).toHaveAttribute("aria-busy", "true");
  expect(rowsBox()).toHaveClass("opacity-50");
  for (const each of boxes()) {
    expect(each).toHaveAttribute("aria-disabled", "true");
    // Never `disabled`, which takes the focus from a box that has it.
    expect(each).toBeEnabled();
    fireEvent.click(each);
    expect(each).not.toBeChecked();
  }
  expect(selectionBar()).toBeEmptyDOMElement();
  expect(deleteSelected()).not.toBeInTheDocument();
  for (const each of rowDeletes()) {
    expect(each).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(each);
    expect(rowDialog()).not.toBeInTheDocument();
  }
}

async function expectCurrent() {
  await waitFor(() => expect(rowsBox()).toHaveAttribute("aria-busy", "false"));
  expect(rowsBox()).not.toHaveClass("opacity-50");
  for (const each of [...boxes(), ...rowDeletes()]) expect(each).not.toHaveAttribute("aria-disabled");
}

/** The window gets the focus back, which reads the shown view again. */
const returnToWindow = () =>
  act(() => {
    focusManager.setFocused(false);
    focusManager.setFocused(true);
  });

beforeEach(() => {
  useAuthStore.setState({
    user: {
      id: ME,
      email: "a@b.c",
      username: "u",
      full_name: "u",
      contact_email: null,
      phone: null,
      is_active: true,
      role: "admin",
      created_at: "2026-01-01T00:00:00Z",
    },
  });
  toastSuccess.mockReset();
  toastError.mockReset();
  usePreferencesStore.getState().clear();
  usePreferencesStore.setState({ loaded: true });
});

afterEach(() => focusManager.setFocused(undefined));

const CHANGES: [string, () => void, [string, string], string[]][] = [
  ["search", () => typeSearch("target"), ["search", "target"], ["target"]],
  [
    "Owner",
    () => fireEvent.change(screen.getByLabelText("Owner"), { target: { value: "mine" } }),
    ["owner", "mine"],
    ["target"],
  ],
  [
    "sort",
    () => fireEvent.click(screen.getByRole("button", { name: "Name" })),
    ["sort_by", "name"],
    ["alpha", "bravo", "target"],
  ],
  [
    "page",
    () => fireEvent.click(screen.getByRole("button", { name: /next/i })),
    ["skip", "50"],
    ["target"],
  ],
];

describe("rows that do not answer the filters applied (issue #2252)", () => {
  it.each(CHANGES)(
    "while the answer to a %s change is out nothing can be selected, and then only its rows are deleted",
    async (_what, change, [param, value], answer) => {
      const { reads, deleted, list } = serve();
      open();
      await screen.findByRole("link", { name: "alpha" });
      expect(screen.queryByText(LOADING)).not.toBeInTheDocument();
      selectAll().focus();

      list.hold();
      change();
      await waitFor(() => expect(reads.at(-1)!.get(param)).toBe(value));
      await waitFor(() => expect(rowsBox()).toHaveAttribute("aria-busy", "true"));
      expect(rowLink("alpha")).toBeInTheDocument();
      expectInert();
      expect(document.activeElement).toBe(selectAll());
      // Said outside the busy rows, for a screen reader only.
      const status = screen.getByText(LOADING);
      expect(status).toHaveAttribute("role", "status");
      expect(status).toHaveClass("sr-only");
      expect(rowsBox()).not.toContainElement(status);

      list.release();
      await expectCurrent();
      expect(screen.queryByText(LOADING)).not.toBeInTheDocument();
      expect(boxes()).toHaveLength(answer.length + 1);
      expect(selectAll()).not.toBeChecked();

      fireEvent.click(selectAll());
      fireEvent.click(deleteSelected()!);
      const count = answer.length === 1 ? "1 topology" : `${answer.length} topologies`;
      fireEvent.click(within(dialog()!).getByRole("button", { name: `Delete ${count}` }));
      await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith(`Deleted ${count}`));
      expect([...deleted].sort()).toEqual(answer.map((name) => `id-of-${name}`));
    },
  );

  it("a selection of several rows does not carry a match into the view of a search", async () => {
    const { deleted } = serve();
    open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(selectAll());
    expect(selectionBar()).toHaveTextContent("3 selected");
    typeSearch("target");
    await waitFor(() => expect(rowLink("alpha")).not.toBeInTheDocument());
    await expectCurrent();
    expect(box("target")).not.toBeChecked();
    expect(selectionBar()).toBeEmptyDOMElement();
    expect(deleteSelected()).not.toBeInTheDocument();
    expect(deleted).toEqual([]);
  });

  it("a change of the sort's direction alone clears the selection for good", async () => {
    const { reads } = serve();
    open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(screen.getByRole("button", { name: "Name" }));
    await waitFor(() => expect(reads.at(-1)!.get("sort_dir")).toBe("asc"));
    await expectCurrent();
    fireEvent.click(selectAll());
    expect(selectionBar()).toHaveTextContent("3 selected");

    fireEvent.click(screen.getByRole("button", { name: "Name" }));
    await waitFor(() => expect(reads.at(-1)!.get("sort_dir")).toBe("desc"));
    expect(reads.at(-1)!.get("sort_by")).toBe("name");
    // The same three rows answer, none of them selected.
    await expectCurrent();
    expect(boxes()).toHaveLength(4);
    for (const each of boxes()) expect(each).not.toBeChecked();
    expect(selectionBar()).toBeEmptyDOMElement();
  });

  it("while an answer is out a row's own Delete is inert, and its link and Clone are not", async () => {
    const { reads, deleted, list } = serve();
    open();
    await screen.findByRole("link", { name: "alpha" });
    list.hold();
    typeSearch("target");
    await waitFor(() => expect(reads.at(-1)!.get("search")).toBe("target"));
    expectInert();
    expect(rowLink("alpha")).not.toHaveAttribute("aria-disabled");
    const clone = within(screen.getByRole("table")).getAllByRole("button", { name: "Clone" })[0];
    expect(clone).not.toHaveAttribute("aria-disabled");
    fireEvent.click(clone);
    expect(screen.getByLabelText("Name for the clone")).toHaveValue("alpha (copy)");

    list.release();
    await expectCurrent();
    fireEvent.click(rowDeletes()[0]);
    fireEvent.click(within(rowDialog()!).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleted).toEqual(["id-of-target"]));
  });

  it("the automatic retry and a Retry keep the old rows inert, and a failed read leaves none", async () => {
    const { reads, deleted, list } = serve();
    open(1);
    await screen.findByRole("link", { name: "alpha" });

    // The first answer fails at once; the automatic retry is held.
    server.use(
      http.get(
        "/api/cabling/topologies",
        ({ request }) => {
          reads.push(new URL(request.url).searchParams);
          list.hold();
          return HttpResponse.json({ detail: "boom" }, { status: 500 });
        },
        { once: true },
      ),
    );
    typeSearch("target");
    await waitFor(() => expect(reads.filter((p) => p.get("search") === "target")).toHaveLength(2));
    expectInert();

    list.failures = 1;
    list.release();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Could not load topologies. boom");
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
    expect(deleteSelected()).not.toBeInTheDocument();

    list.hold();
    fireEvent.click(within(alert).getByRole("button", { name: "Retry loading topologies" }));
    await waitFor(() => expect(reads.filter((p) => p.get("search") === "target")).toHaveLength(3));
    await screen.findByRole("table");
    expectInert();

    list.release();
    await expectCurrent();
    expect(rowLink("alpha")).not.toBeInTheDocument();
    expect(rowLink("target")).toBeInTheDocument();
    expect(deleted).toEqual([]);
  });

  it("an empty previous view says it is loading, not that nothing matches", async () => {
    const { reads, list } = serve();
    open();
    await screen.findByRole("link", { name: "alpha" });
    typeSearch("nothing");
    await screen.findByText("No topologies match these filters.");
    list.hold();
    typeSearch("target");
    await waitFor(() => expect(reads.at(-1)!.get("search")).toBe("target"));
    const status = await screen.findByText(LOADING);
    expect(status).toHaveAttribute("role", "status");
    expect(status).not.toHaveClass("sr-only");
    expect(screen.queryByText("No topologies match these filters.")).not.toBeInTheDocument();
    list.release();
    expect(await screen.findByRole("link", { name: "target" })).toBeInTheDocument();
  });

  it("a background read of the same view dims nothing and keeps the selection, except a topology that is gone", async () => {
    const { reads, list } = serve();
    open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(box("alpha"));
    fireEvent.click(box("bravo"));

    list.hold();
    const before = reads.length;
    returnToWindow();
    await waitFor(() => expect(reads).toHaveLength(before + 1));
    expect(String(reads.at(-1))).toBe(String(reads[0]));
    await expectCurrent();
    expect(screen.queryByText(LOADING)).not.toBeInTheDocument();
    expect(selectionBar()).toHaveTextContent("2 selected");
    expect(deleteSelected()).toBeEnabled();

    // Someone else deleted bravo.
    list.items = [ALPHA, TARGET];
    list.release();
    await waitFor(() => expect(rowLink("bravo")).not.toBeInTheDocument());
    expect(selectionBar()).toHaveTextContent("1 selected");
    expect(box("alpha")).toBeChecked();

    // It left the selection for good: listed again, it is not selected.
    list.items = [ALPHA, BRAVO, TARGET];
    returnToWindow();
    await screen.findByRole("link", { name: "bravo" });
    expect(box("bravo")).not.toBeChecked();
    expect(selectionBar()).toHaveTextContent("1 selected");
  });
});

describe("the bulk delete confirmation (issue #2252)", () => {
  async function openWithAllSelected() {
    const served = serve();
    const client = open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(selectAll());
    return { ...served, client };
  }
  const named = () =>
    within(dialog()!)
      .getAllByRole("listitem")
      .map((item) => item.textContent);

  it("names each topology it will delete, not the skipped ones, and shows no id", async () => {
    useAuthStore.setState((s) => ({ user: { ...s.user!, role: "user" } }));
    const mine = topo("my\u202Elab", ME);
    serve([ALPHA, mine, TARGET]);
    open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(selectAll());
    fireEvent.click(deleteSelected()!);
    expect(dialog()).toHaveTextContent("Delete 2 of the 3 selected topologies?");
    expect(named()).toEqual(["my\u202Elab", "target"]);
    // Operator text stays inside its own isolate.
    expect(within(dialog()!).getByText("my\u202Elab").tagName).toBe("BDI");
    expect(dialog()).not.toHaveTextContent("id-of");
    expect(dialog()).not.toHaveTextContent("alpha");
  });

  it("closes at the first keystroke of a search, and stays closed when the answer lands", async () => {
    const { reads, deleted, list } = await openWithAllSelected();
    fireEvent.click(deleteSelected()!);
    expect(named()).toEqual(["alpha", "bravo", "target"]);
    list.hold();
    typeSearch("target");
    expect(dialog()).not.toBeInTheDocument();

    await waitFor(() => expect(reads.at(-1)!.get("search")).toBe("target"));
    await waitFor(() => expect(rowsBox()).toHaveAttribute("aria-busy", "true"));
    expectInert();
    list.release();
    await expectCurrent();
    expect(dialog()).not.toBeInTheDocument();
    fireEvent.click(selectAll());
    expect(dialog()).not.toBeInTheDocument();
    expect(deleted).toEqual([]);
  });

  it("counts and names again when a read of the list drops a topology it named, and closes when none is left", async () => {
    const { deleted, list } = await openWithAllSelected();
    fireEvent.click(deleteSelected()!);
    expect(named()).toEqual(["alpha", "bravo", "target"]);

    list.items = [ALPHA, TARGET];
    returnToWindow();
    await waitFor(() => expect(named()).toEqual(["alpha", "target"]));
    expect(dialog()).toHaveTextContent("Delete 2 topologies?");
    expect(within(dialog()!).getByRole("button", { name: "Delete 2 topologies" })).toBeEnabled();

    list.items = [];
    returnToWindow();
    await waitFor(() => expect(dialog()).not.toBeInTheDocument());

    list.items = [ALPHA, BRAVO, TARGET];
    returnToWindow();
    await screen.findByRole("link", { name: "alpha" });
    expect(dialog()).not.toBeInTheDocument();
    expect(deleted).toEqual([]);
  });

  it("Confirm sends nothing for an answer that already lost a named topology, and asks again without it", async () => {
    const { deleted, client } = await openWithAllSelected();
    fireEvent.click(deleteSelected()!);
    const confirm = within(dialog()!).getByRole("button", { name: "Delete 3 topologies" });

    // The new answer is in the cache and the page has not drawn it: the click
    // lands on the dialog that still names three.
    client.setQueryData(topologyListKey(0, 50), {
      items: [ALPHA, TARGET],
      total: 2,
      skip: 0,
      limit: 50,
    });
    expect(confirm).toHaveTextContent("Delete 3 topologies");
    fireEvent.click(confirm);

    const again = await within(dialog()!).findByRole("button", { name: "Delete 2 topologies" });
    expect(named()).toEqual(["alpha", "target"]);
    expect(deleted).toEqual([]);
    await waitFor(() => expect(again).toBeEnabled());
    fireEvent.click(again);
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Deleted 2 topologies"));
    expect([...deleted].sort()).toEqual(["id-of-alpha", "id-of-target"]);
  });
});

describe("the confirmation of a row's own Delete (issue #2252)", () => {
  async function openFor(row: Row) {
    const served = serve([row, BRAVO]);
    open();
    await screen.findByRole("link", { name: "bravo" });
    fireEvent.click(rowDeletes()[0]);
    return served;
  }

  it("names the topology it deletes, in its own isolate, and shows no id", async () => {
    const { deleted } = await openFor(topo("my\u202Elab"));
    expect(rowDialog()).toHaveTextContent(
      'This will permanently delete the topology "my\u202Elab" and its canvas data.',
    );
    expect(within(rowDialog()!).getByText("my\u202Elab").tagName).toBe("BDI");
    expect(rowDialog()).not.toHaveTextContent("id-of");
    fireEvent.click(within(rowDialog()!).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleted).toEqual(["id-of-my\u202Elab"]));
  });

  it("closes for good when a read of the list no longer has its topology, and only then", async () => {
    const { deleted, list } = serve();
    open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(screen.getByRole("button", { name: "Delete topology alpha" }));

    // A read that drops another topology leaves it open.
    list.items = [ALPHA, BRAVO];
    returnToWindow();
    await waitFor(() => expect(rowLink("target")).not.toBeInTheDocument());
    expect(rowDialog()).toBeInTheDocument();

    list.items = [BRAVO];
    returnToWindow();
    await waitFor(() => expect(rowLink("alpha")).not.toBeInTheDocument());
    expect(rowDialog()).not.toBeInTheDocument();

    list.items = [ALPHA, BRAVO];
    returnToWindow();
    await screen.findByRole("link", { name: "alpha" });
    expect(rowDialog()).not.toBeInTheDocument();
    expect(deleted).toEqual([]);
  });

  it("a delete answered after a read closed its dialog leaves another row's dialog open", async () => {
    const { deleted, list } = serve();
    let answer = () => {};
    const answered = new Promise<void>((resolve) => (answer = resolve));
    server.use(
      http.delete("/api/cabling/topologies/:id", async ({ params }) => {
        deleted.push(String(params.id));
        await answered;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    const client = open();
    await screen.findByRole("link", { name: "alpha" });
    fireEvent.click(screen.getByRole("button", { name: "Delete topology alpha" }));
    fireEvent.click(within(rowDialog()!).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(deleted).toEqual(["id-of-alpha"]));

    // The server took it, and a read says so before the delete's own answer.
    list.items = [BRAVO, TARGET];
    returnToWindow();
    await waitFor(() => expect(rowDialog()).not.toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: "Delete topology bravo" }));
    expect(rowDialog()).toHaveTextContent('"bravo"');

    await act(async () => {
      answer();
      await waitFor(() => expect(client.isMutating()).toBe(0));
    });
    expect(rowDialog()).toHaveTextContent('"bravo"');
    expect(deleted).toEqual(["id-of-alpha"]);
  });

  it("says Unnamed topology for a blank name, never the id", async () => {
    await openFor(topo(" "));
    expect(rowDialog()).toHaveTextContent("This will permanently delete Unnamed topology and its canvas data.");
    expect(rowDialog()).not.toHaveTextContent("id-of");
  });
});
