import { http, HttpResponse } from "msw";
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider, focusManager, type QueryClient } from "@tanstack/react-query";
import { Link, RouterProvider, createMemoryRouter } from "react-router-dom";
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
import { HELD_CONTROL_CLASS } from "@/hooks/useReadAfterAction";
import { useAuthStore } from "@/stores/authStore";
import { HypervisorsPage } from "@/pages/admin/HypervisorsPage";
import { SecretsPage } from "@/pages/admin/SecretsPage";
import { TopologyPage } from "@/pages/TopologyPage";
import { server } from "../mocks/server";

// The list pages' guard after their own action (issues #1782, #1799),
// through real pages with their real hooks, only the network scripted:
// `useReadAfterAction` holds a row's actions from the page's own success
// until the read that success started has landed or failed, also across
// leaving the page and coming back, and at no other time. Before any
// success, a window-focus refetch, a page change, and an invalidation by
// another component leave the actions as they are (and focus where it is),
// and so does a page change after the read has landed; the read after a
// success holds them (aria-disabled, so a held control keeps focus, and its
// click or Enter does nothing) until it lands; a failed read lets them go,
// the page shows its load error, and a later read holds nothing.

const NOW = "2026-01-01T00:00:00Z";

function page<T>(items: T[], total = items.length) {
  return { items, total, skip: 0, limit: 50 };
}

function hypervisor(id: string, name: string) {
  return {
    id,
    name,
    description: null,
    endpoint: `https://${id}.example.test`,
    hypervisor_type: "proxmox",
    secret_id: "sec-1",
    enabled: true,
    device_group_id: null,
    created_at: NOW,
    updated_at: NOW,
    modified_by: null,
  };
}

let reads = 0;
let holding = false;
let failHeldRead = false;
let releaseHeld: () => void = () => {};
let held: Promise<void> = Promise.resolve();

function hold() {
  holding = true;
  held = new Promise<void>((resolve) => {
    releaseHeld = resolve;
  });
}

/** One rendering tick of jsdom, after which a focus fixup would have run. */
async function renderingTicks() {
  for (let i = 0; i < 2; i += 1) {
    await act(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
  }
}

function mount(element: ReactElement, path: string): QueryClient {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  // A data router: the secret dialogs guard leaving the page with useBlocker.
  const router = createMemoryRouter(
    [
      { path, element },
      { path: "*", element: <p>Elsewhere</p> },
    ],
    { initialEntries: [path] },
  );
  render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return client;
}

/** The list read: counted, held while `holding`, and a 500 once released when `failHeldRead`. */
function listRead(path: string, answer: (url: URL) => unknown) {
  return http.get(path, async ({ request }) => {
    reads += 1;
    if (holding) {
      await held;
      if (failHeldRead) return new HttpResponse("Internal Server Error", { status: 500 });
    }
    return HttpResponse.json(answer(new URL(request.url)) as never);
  });
}

function row(text: string): HTMLElement {
  const tr = screen.getByText(text).closest("tr");
  if (!tr) throw new Error(`no row shows ${text}`);
  return tr;
}

function expectHeld(button: HTMLElement) {
  expect(button).toHaveAttribute("aria-disabled", "true");
  // Held, never natively disabled, so a focused control keeps its focus.
  expect(button).toBeEnabled();
  for (const cls of HELD_CONTROL_CLASS.split(" ")) expect(button).toHaveClass(cls);
}

function expectFree(button: HTMLElement) {
  expect(button).not.toHaveAttribute("aria-disabled");
  expect(button).toBeEnabled();
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  reads = 0;
  holding = false;
  failHeldRead = false;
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

describe("a list page holds its row actions only for the read its own success started (Hypervisors, issue #1799)", () => {
  let stored: ReturnType<typeof hypervisor>[] = [];
  const deletes: string[] = [];
  const updates: string[] = [];

  beforeEach(() => {
    stored = [hypervisor("hv-1", "Lab Cluster"), hypervisor("hv-2", "Edge Cluster")];
    deletes.length = 0;
    updates.length = 0;
    server.use(
      listRead("/api/inventory/hypervisors", () => page(stored)),
      http.get("/api/secrets/secrets", () => HttpResponse.json([])),
      http.get("/api/inventory/device-groups", () => HttpResponse.json(page([]))),
      http.delete("/api/inventory/hypervisors/:id", ({ params }) => {
        deletes.push(String(params.id));
        stored = stored.filter((h) => h.id !== params.id);
        return new HttpResponse(null, { status: 204 });
      }),
      http.put("/api/inventory/hypervisors/:id", ({ params }) => {
        updates.push(String(params.id));
        return HttpResponse.json(stored.find((h) => h.id === params.id));
      }),
    );
  });

  async function shown() {
    mount(<HypervisorsPage />, "/admin/hypervisors");
    await screen.findByText("Edge Cluster");
    await waitFor(() => expect(reads).toBe(1));
  }

  it("a window-focus refetch leaves the row actions free, and focus stays on the one the user is on", async () => {
    await shown();
    const del = within(row("Lab Cluster")).getByRole("button", { name: "Delete" });
    del.focus();
    hold();
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(reads).toBe(2));
    expectFree(del);
    expectFree(within(row("Lab Cluster")).getByRole("button", { name: "Edit" }));
    await renderingTicks();
    expect(document.activeElement).toBe(del);
    fireEvent.click(del);
    expect(await screen.findByRole("dialog", { name: "Delete Hypervisor" })).toBeInTheDocument();
  });

  it("an invalidation by another component leaves the row actions free", async () => {
    const client = mount(<HypervisorsPage />, "/admin/hypervisors");
    await screen.findByText("Edge Cluster");
    hold();
    act(() => {
      void client.invalidateQueries({ queryKey: ["hypervisors"] });
    });
    await waitFor(() => expect(reads).toBe(2));
    expectFree(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    expectFree(within(row("Lab Cluster")).getByRole("button", { name: "Edit" }));
  });

  it("a page change leaves the shown rows' actions free while the next page is read", async () => {
    // 51 hypervisors: two pages.
    stored = Array.from({ length: 50 }, (_, i) => hypervisor(`hv-${i + 1}`, `Cluster ${i + 1}`));
    server.use(
      listRead("/api/inventory/hypervisors", (url) =>
        url.searchParams.get("skip") === "50" ? page([hypervisor("hv-51", "Far Cluster")], 51) : page(stored, 51),
      ),
    );
    mount(<HypervisorsPage />, "/admin/hypervisors");
    await screen.findByText("Cluster 1");
    hold();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(reads).toBe(2));
    // The first page is still shown while the next one is read.
    expectFree(within(row("Cluster 1")).getByRole("button", { name: "Delete" }));
    expectFree(within(row("Cluster 1")).getByRole("button", { name: "Edit" }));
  });

  it("after a delete the server took, the rows' Edit and Delete are held until its read lands, and a click or Enter does nothing", async () => {
    await shown();
    hold();
    fireEvent.click(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete Hypervisor" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Hypervisor deleted"));
    await waitFor(() => expect(reads).toBe(2));
    // The old list is still shown, the deleted row included.
    const staleDelete = within(row("Lab Cluster")).getByRole("button", { name: "Delete" });
    const edit = within(row("Edge Cluster")).getByRole("button", { name: "Edit" });
    const del = within(row("Edge Cluster")).getByRole("button", { name: "Delete" });
    expectHeld(staleDelete);
    expectHeld(edit);
    expectHeld(del);
    fireEvent.click(staleDelete);
    fireEvent.click(edit);
    del.focus();
    await userEvent.keyboard("{Enter}");
    expect(screen.queryByRole("dialog", { name: "Delete Hypervisor" })).not.toBeInTheDocument();
    expect(screen.queryByRole("dialog", { name: "Edit Hypervisor" })).not.toBeInTheDocument();
    await renderingTicks();
    expect(document.activeElement).toBe(del);
    act(() => releaseHeld());
    await waitFor(() => expect(screen.queryByText("Lab Cluster")).not.toBeInTheDocument());
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Edit" }));
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Delete" }));
    expect(deletes).toEqual(["hv-1"]);
    fireEvent.click(within(row("Edge Cluster")).getByRole("button", { name: "Edit" }));
    expect(await screen.findByRole("dialog", { name: "Edit Hypervisor" })).toBeInTheDocument();
  });

  it("after an edit the server took, the Edit that opened the dialog keeps focus when it gets it back, and ignores Enter until the read lands", async () => {
    await shown();
    hold();
    fireEvent.click(within(row("Lab Cluster")).getByRole("button", { name: "Edit" }));
    const dialog = await screen.findByRole("dialog", { name: "Edit Hypervisor" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Hypervisor updated"));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Edit Hypervisor" })).not.toBeInTheDocument());
    await waitFor(() => expect(reads).toBe(2));
    const edit = within(row("Lab Cluster")).getByRole("button", { name: "Edit" });
    expectHeld(edit);
    // A browser gives focus back to the control that opened the dialog.
    edit.focus();
    await renderingTicks();
    expect(document.activeElement).toBe(edit);
    await userEvent.keyboard("{Enter}");
    expect(screen.queryByRole("dialog", { name: "Edit Hypervisor" })).not.toBeInTheDocument();
    act(() => releaseHeld());
    await waitFor(() => expectFree(within(row("Lab Cluster")).getByRole("button", { name: "Edit" })));
    expect(updates).toEqual(["hv-1"]);
  });

  it("when the read after a success fails, the row actions come back and the page shows its load error", async () => {
    await shown();
    hold();
    failHeldRead = true;
    fireEvent.click(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete Hypervisor" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(reads).toBe(2));
    await waitFor(() => expectHeld(within(row("Edge Cluster")).getByRole("button", { name: "Delete" })));
    act(() => releaseHeld());
    expect(await screen.findByText(/Could not refresh hypervisors\./)).toBeInTheDocument();
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Delete" }));
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Edit" }));
    fireEvent.click(within(row("Edge Cluster")).getByRole("button", { name: "Delete" }));
    expect(await screen.findByRole("dialog", { name: "Delete Hypervisor" })).toBeInTheDocument();
  });

  it("after the failed read, a later read holds nothing while it is out and replaces the rows when it lands", async () => {
    await shown();
    hold();
    failHeldRead = true;
    fireEvent.click(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Delete Hypervisor" })).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(reads).toBe(2));
    act(() => releaseHeld());
    expect(await screen.findByText(/Could not refresh hypervisors\./)).toBeInTheDocument();
    failHeldRead = false;
    hold();
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true);
    });
    await waitFor(() => expect(reads).toBe(3));
    // The old rows are still shown while that read is out, and nothing holds them.
    expectFree(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Edit" }));
    act(() => releaseHeld());
    await waitFor(() => expect(screen.queryByText("Lab Cluster")).not.toBeInTheDocument());
    expect(screen.queryByText(/Could not refresh hypervisors\./)).not.toBeInTheDocument();
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Delete" }));
    expect(deletes).toEqual(["hv-1"]);
  });

  /** The page beside a link away, and a page with a link back: a route change unmounts it. */
  function mountWithElsewhere(): QueryClient {
    const client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
    const router = createMemoryRouter(
      [
        {
          path: "/admin/hypervisors",
          element: (
            <>
              <Link to="/elsewhere">Away</Link>
              <HypervisorsPage />
            </>
          ),
        },
        { path: "/elsewhere", element: <Link to="/admin/hypervisors">Back</Link> },
      ],
      { initialEntries: ["/admin/hypervisors"] },
    );
    render(
      <QueryClientProvider client={client}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    return client;
  }

  it("leaving the page and coming back before the delete's read lands shows the old rows held: the second DELETE is never sent", async () => {
    const client = mountWithElsewhere();
    await screen.findByText("Edge Cluster");
    hold();
    fireEvent.click(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Delete Hypervisor" })).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Hypervisor deleted"));
    await waitFor(() => expect(reads).toBe(2));
    fireEvent.click(screen.getByRole("link", { name: "Away" }));
    fireEvent.click(await screen.findByRole("link", { name: "Back" }));
    await screen.findByText("Lab Cluster");
    // The read the delete started is still out; the remounted page shows the cached rows.
    expect(client.isFetching()).toBeGreaterThan(0);
    const stale = within(row("Lab Cluster")).getByRole("button", { name: "Delete" });
    expectHeld(stale);
    expectHeld(within(row("Edge Cluster")).getByRole("button", { name: "Edit" }));
    fireEvent.click(stale);
    expect(screen.queryByRole("dialog", { name: "Delete Hypervisor" })).not.toBeInTheDocument();
    act(() => releaseHeld());
    await waitFor(() => expect(screen.queryByText("Lab Cluster")).not.toBeInTheDocument());
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Delete" }));
    expect(deletes).toEqual(["hv-1"]);
  });

  it("leaving the page while the DELETE is out: when it is taken, the page shown again holds the old rows until its read lands", async () => {
    let answerDelete: () => void = () => {};
    server.use(
      http.delete("/api/inventory/hypervisors/:id", ({ params }) => {
        deletes.push(String(params.id));
        return new Promise<Response>((resolve) => {
          answerDelete = () => {
            stored = stored.filter((h) => h.id !== params.id);
            resolve(new HttpResponse(null, { status: 204 }));
          };
        });
      }),
    );
    const client = mountWithElsewhere();
    await screen.findByText("Edge Cluster");
    fireEvent.click(within(row("Lab Cluster")).getByRole("button", { name: "Delete" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Delete Hypervisor" })).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(deletes).toEqual(["hv-1"]));
    fireEvent.click(screen.getByRole("link", { name: "Away" }));
    await screen.findByRole("link", { name: "Back" });
    act(() => answerDelete());
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Hypervisor deleted"));
    // No list was shown, so nothing was read again.
    expect(reads).toBe(1);
    await waitFor(() => expect(client.isMutating()).toBe(0));
    hold();
    fireEvent.click(screen.getByRole("link", { name: "Back" }));
    await screen.findByText("Lab Cluster");
    await waitFor(() => expect(reads).toBe(2));
    const stale = within(row("Lab Cluster")).getByRole("button", { name: "Delete" });
    expectHeld(stale);
    fireEvent.click(stale);
    expect(screen.queryByRole("dialog", { name: "Delete Hypervisor" })).not.toBeInTheDocument();
    act(() => releaseHeld());
    await waitFor(() => expect(screen.queryByText("Lab Cluster")).not.toBeInTheDocument());
    expectFree(within(row("Edge Cluster")).getByRole("button", { name: "Delete" }));
    expect(deletes).toEqual(["hv-1"]);
  });

  it("after the read a delete started has landed, a page change holds nothing while the next page is read", async () => {
    // 52 hypervisors: two pages, before the delete and after it.
    stored = Array.from({ length: 52 }, (_, i) => hypervisor(`hv-${i + 1}`, `Cluster ${i + 1}`));
    server.use(
      listRead("/api/inventory/hypervisors", (url) =>
        url.searchParams.get("skip") === "50"
          ? page(stored.slice(50), stored.length)
          : page(stored.slice(0, 50), stored.length),
      ),
    );
    const client = mount(<HypervisorsPage />, "/admin/hypervisors");
    await screen.findByText("Cluster 1");
    fireEvent.click(within(row("Cluster 2")).getByRole("button", { name: "Delete" }));
    fireEvent.click(
      within(await screen.findByRole("dialog", { name: "Delete Hypervisor" })).getByRole("button", { name: "Delete" }),
    );
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Hypervisor deleted"));
    await waitFor(() => expect(screen.queryByText("Cluster 2")).not.toBeInTheDocument());
    await waitFor(() => expect(client.isFetching()).toBe(0));
    expectFree(within(row("Cluster 1")).getByRole("button", { name: "Delete" }));
    const before = reads;
    hold();
    fireEvent.click(screen.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(reads).toBe(before + 1));
    // The first page is still shown while the next one is read; nothing holds it.
    expectFree(within(row("Cluster 1")).getByRole("button", { name: "Delete" }));
    expectFree(within(row("Cluster 1")).getByRole("button", { name: "Edit" }));
  });
});

describe("the Secrets page holds Edit after its own delete or edit (issue #1799)", () => {
  function secret(id: string, name: string) {
    return {
      id,
      name,
      type: "password",
      description: null as string | null,
      managed_by: null,
      key_version: 1,
      created_by: "user-1",
      updated_by: "user-1",
      created_at: NOW,
      updated_at: NOW,
    };
  }
  let stored: ReturnType<typeof secret>[] = [];

  beforeEach(() => {
    stored = [secret("s-1", "pve-root"), secret("s-2", "esx-root")];
    server.use(
      listRead("/api/secrets/secrets", () => stored),
      http.delete("/api/secrets/secrets/:id", ({ params }) => {
        stored = stored.filter((s) => s.id !== params.id);
        return new HttpResponse(null, { status: 204 });
      }),
      http.put("/api/secrets/secrets/:id", async ({ params, request }) => {
        const body = (await request.json()) as { description?: string };
        stored = stored.map((s) => (s.id === params.id ? { ...s, description: body.description ?? null } : s));
        return HttpResponse.json(stored.find((s) => s.id === params.id));
      }),
    );
  });

  it("after a delete the server took, another row's Edit is held until the read lands", async () => {
    mount(<SecretsPage />, "/admin/secrets");
    await screen.findByRole("button", { name: "Edit secret esx-root" });
    hold();
    fireEvent.click(screen.getByRole("button", { name: "Delete secret pve-root" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete secret" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret deleted"));
    await waitFor(() => expect(reads).toBe(2));
    const edit = screen.getByRole("button", { name: "Edit secret esx-root" });
    expectHeld(edit);
    fireEvent.click(edit);
    expect(screen.queryByRole("dialog", { name: /Edit secret/ })).not.toBeInTheDocument();
    act(() => releaseHeld());
    await waitFor(() => expect(screen.queryByRole("button", { name: "Edit secret pve-root" })).not.toBeInTheDocument());
    expectFree(screen.getByRole("button", { name: "Edit secret esx-root" }));
  });

  it("after an edit the server took, the row's Edit is held until the read lands", async () => {
    mount(<SecretsPage />, "/admin/secrets");
    fireEvent.click(await screen.findByRole("button", { name: "Edit secret pve-root" }));
    const dialog = await screen.findByRole("dialog", { name: /Edit secret/ });
    hold();
    fireEvent.change(within(dialog).getByLabelText(/Description/), { target: { value: "root on pve" } });
    fireEvent.click(within(dialog).getByRole("button", { name: "Save" }));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Secret updated"));
    await waitFor(() => expect(reads).toBe(2));
    const edit = screen.getByRole("button", { name: "Edit secret pve-root" });
    expectHeld(edit);
    fireEvent.click(edit);
    expect(screen.queryByRole("dialog", { name: /Edit secret/ })).not.toBeInTheDocument();
    act(() => releaseHeld());
    expect(await screen.findByText("root on pve")).toBeInTheDocument();
    expectFree(screen.getByRole("button", { name: "Edit secret pve-root" }));
  });
});

describe("the Topologies page holds Clone after its own delete (issue #1799)", () => {
  function topology(id: string, name: string) {
    return {
      id,
      name,
      description: null,
      created_by: "user-1",
      owner_name: "Admin",
      created_at: NOW,
      updated_at: NOW,
      modified_by: null,
      node_count: 0,
      edge_count: 0,
    };
  }
  let stored: ReturnType<typeof topology>[] = [];

  beforeEach(() => {
    stored = [topology("topo-1", "Spine Leaf Lab"), topology("topo-2", "Ring Lab")];
    server.use(
      listRead("/api/cabling/topologies", () => page(stored)),
      http.delete("/api/cabling/topologies/:id", ({ params }) => {
        stored = stored.filter((t) => t.id !== params.id);
        return new HttpResponse(null, { status: 204 });
      }),
    );
  });

  it("after a delete the server took, Clone on the deleted row and on the others is held until the read lands", async () => {
    mount(<TopologyPage />, "/topology");
    await screen.findByText("Ring Lab");
    hold();
    fireEvent.click(screen.getByRole("button", { name: "Delete topology Spine Leaf Lab" }));
    const confirm = await screen.findByRole("dialog", { name: "Delete topology?" });
    fireEvent.click(within(confirm).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(screen.queryByRole("dialog", { name: "Delete topology?" })).not.toBeInTheDocument());
    await waitFor(() => expect(reads).toBe(2));
    const clone = within(row("Spine Leaf Lab")).getByRole("button", { name: "Clone" });
    expectHeld(clone);
    expectHeld(within(row("Ring Lab")).getByRole("button", { name: "Clone" }));
    fireEvent.click(clone);
    expect(screen.queryByRole("dialog", { name: "Clone Topology" })).not.toBeInTheDocument();
    act(() => releaseHeld());
    await waitFor(() => expect(screen.queryByText("Spine Leaf Lab")).not.toBeInTheDocument());
    const free = within(row("Ring Lab")).getByRole("button", { name: "Clone" });
    expectFree(free);
    fireEvent.click(free);
    expect(await screen.findByRole("dialog", { name: "Clone Topology" })).toBeInTheDocument();
  });
});
