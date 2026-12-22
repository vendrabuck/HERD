import { http, HttpResponse } from "msw";
import { render, screen, waitFor, fireEvent, within } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { describe, it, expect, vi, afterEach, beforeEach } from "vitest";

// setup.ts already polyfills HTMLDialogElement.showModal/close to toggle the
// `open` attribute, so dialogs become queryable by the "dialog" role. Do not
// override it with no-op spies here, or the dialog never opens.

// Spy on the toast surface so we can assert success and validation feedback.
const toastSuccess = vi.fn();
const toastError = vi.fn();
vi.mock("react-hot-toast", () => ({
  default: { success: (m: string) => toastSuccess(m), error: (m: string) => toastError(m) },
}));

// The page is reached only through the AdminGuard route group in routes.tsx,
// so admin-ness is
// not this page's concern; pin an admin user anyway since apiClient's
// request interceptor reads useAuthStore.getState().accessToken on every
// call, so the mock must expose getState as well as the selector hook, or
// every axios request throws and no network calls ever reach MSW.
const AUTH_STATE = {
  user: { id: "1", role: "admin", username: "admin", email: "a@b.c" },
  accessToken: "t",
  refreshToken: null,
  clearAuth: () => {},
  setTokens: () => {},
};
vi.mock("@/stores/authStore", () => {
  const useAuthStore = (sel: (s: unknown) => unknown) => sel(AUTH_STATE);
  useAuthStore.getState = () => AUTH_STATE;
  useAuthStore.setState = () => {};
  return { useAuthStore };
});

import { server } from "../mocks/server";
import { flushPending } from "../flushPending";
import { GrantsPage } from "@/pages/admin/GrantsPage";
import { fetchAdminReservationNames } from "@/api/reservations";

function renderWithProviders(node: ReactNode) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter>{node}</MemoryRouter>
    </QueryClientProvider>,
  );
}

const GROUPS = [
  { id: "grp-1", name: "Network Team", description: null, created_by: null, created_at: "2026-01-01T00:00:00Z" },
  { id: "grp-2", name: "QA Team", description: null, created_by: null, created_at: "2026-01-01T00:00:00Z" },
];

const GRANT = {
  id: "grant-1",
  group_id: "grp-1",
  resource_type: "device",
  resource_id: "11111111-1111-1111-1111-111111111111",
  permission: "view",
  granted_by: "admin-1",
  granted_at: "2026-07-01T00:00:00Z",
};

function grantsHandler(items: typeof GRANT[]) {
  return http.get("/api/acl/grants", () =>
    HttpResponse.json({ items, total: items.length, skip: 0, limit: 50 }),
  );
}

beforeEach(() => {
  toastSuccess.mockClear();
  toastError.mockClear();
  server.use(
    http.get("/api/auth/groups", () =>
      HttpResponse.json({ items: GROUPS, total: GROUPS.length, skip: 0, limit: 500 }),
    ),
  );
});

// The row action and the confirm dialog both label a button "Delete". The
// table renders before the ConfirmDialog in JSX, so the row button is first
// in document order; the confirm button is then scoped via the dialog role.
function clickRowDelete() {
  return screen.getAllByRole("button", { name: "Delete" })[0];
}

describe("GrantsPage", () => {
  it("shows the loading state before grants resolve", () => {
    server.use(
      http.get("/api/acl/grants", async () => {
        await new Promise(() => {});
        return HttpResponse.json({});
      }),
    );
    renderWithProviders(<GrantsPage />);
    expect(screen.getByText(/Loading grants/i)).toBeInTheDocument();
  });

  // Issue #2152: what a grant is about is named, with its id under the name.
  describe("the Resource column", () => {
    const id = (n: number) => `5c1fa0d${n}-1111-4222-8333-444455556666`;
    const TYPES = ["device", "topology", "reservation", "secret"];
    const rows = (perType = 1) =>
      TYPES.flatMap((resource_type, t) =>
        Array.from({ length: perType }, (_, i) => ({
          ...GRANT,
          id: `g-${resource_type}-${i}`,
          resource_type,
          resource_id: perType === 1 ? id(t) : id(t).slice(0, -2) + String(10 + i),
        })),
      );
    let requests: string[] = [];

    /** Every request the page sends, whether or not a handler answers it, as `METHOD path`. */
    const sent: string[] = [];
    const record = ({ request }: { request: Request }) => {
      sent.push(`${request.method} ${new URL(request.url).pathname}`);
    };
    beforeEach(() => {
      sent.length = 0;
      server.events.on("request:start", record);
    });
    afterEach(() => server.events.removeListener("request:start", record));
    const PAGE_READS = ["GET /api/acl/grants", "GET /api/auth/groups"];
    const NAME_READS = [
      "POST /api/inventory/devices/batch",
      "GET /api/cabling/topologies",
      "GET /api/reservations/",
      "GET /api/secrets/secrets",
    ];

    /** Answers the four reads; each returns the entries it holds for what was asked. */
    function names(answer: () => Response | null | Promise<Response>, held = true) {
      requests = [];
      const read =
        (what: string, body: (url: URL, json: unknown) => unknown) =>
        async ({ request }: { request: Request }) => {
          requests.push(what);
          const other = await answer();
          if (other) return other;
          const json = request.method === "POST" ? await request.json() : null;
          return HttpResponse.json(body(new URL(request.url), json) as Record<string, unknown>);
        };
      const list = (items: unknown[]) => ({ items, total: items.length, skip: 0, limit: 100 });
      server.use(
        http.post(
          "/api/inventory/devices/batch",
          read("device", (_url, json) => ({
            items: held
              ? (json as { device_ids: string[] }).device_ids.map((i) => ({ id: i, name: "fw-1" }))
              : [],
          })),
        ),
        http.get(
          "/api/cabling/topologies",
          read("topology", (url) =>
            list(held ? url.searchParams.getAll("id").map((i) => ({ id: i, name: "HA pair" })) : []),
          ),
        ),
        http.get(
          "/api/reservations/",
          read("reservation", (url) => {
            expect(url.searchParams.get("all")).toBe("true");
            return list(
              held
                ? url.searchParams.getAll("id").map((i) => ({ id: i, purpose: "soak", owner_name: "ann" }))
                : [],
            );
          }),
        ),
        http.get(
          "/api/secrets/secrets",
          read("secret", () => (held ? [{ id: id(3), name: "pve-login" }] : [])),
        ),
      );
    }

    async function cells() {
      const table = await screen.findByRole("table");
      return within(table)
        .getAllByRole("row")
        .slice(1)
        .map((row) => {
          const cell = within(row).getAllByRole("cell")[2];
          return { name: cell.children[0].textContent, reference: cell.children[1].textContent };
        });
    }
    const namesShown = async () => (await cells()).map((c) => c.name);

    it("names each resource by its type, and keeps the id under the name", async () => {
      names(() => null);
      server.use(grantsHandler(rows()));
      renderWithProviders(<GrantsPage />);
      await waitFor(async () =>
        expect(await namesShown()).toEqual([
          "fw-1",
          "HA pair",
          "\u2068soak\u2069 (\u2068ann\u2069)",
          "pve-login",
        ]),
      );
      expect((await cells()).map((c) => c.reference)).toEqual([0, 1, 2, 3].map(id));
      expect(screen.getByRole("columnheader", { name: "Resource" })).toBeInTheDocument();
    });

    const NAMELESS: Array<[string, () => Response | null | Promise<Response>, boolean, string[]]> = [
      ["while the reads are out", () => new Promise<Response>(() => {}), true,
        ["Loading name", "Loading", "Loading name", "Loading name"]],
      ["after the reads failed", () => HttpResponse.json({ detail: "down" }, { status: 503 }), true,
        ["Unknown device", "Name not available", "Unknown reservation", "Unknown secret"]],
      ["for resources that no longer exist", () => null, false,
        ["Unknown device", "Deleted topology", "Unknown reservation", "Deleted secret 5c1fa0d3"]],
    ];
    it.each(NAMELESS)(
      "shows words %s, never the id as the name",
      async (_state, answer, held, words) => {
        names(answer, held);
        server.use(grantsHandler(rows()));
        renderWithProviders(<GrantsPage />);
        await waitFor(async () => expect(await namesShown()).toEqual(words));
      },
    );

    it("sends one read per type for a full page of grants, none for a type it does not show, and no other", async () => {
      names(() => null);
      server.use(grantsHandler(rows(12)));
      const { unmount } = renderWithProviders(<GrantsPage />);
      await waitFor(async () => expect((await namesShown()).slice(0, 36)).not.toContain("Loading name"));
      await waitFor(() => expect([...requests].sort()).toEqual([...TYPES].sort()));
      await flushPending();
      expect([...sent].sort()).toEqual([...PAGE_READS, ...NAME_READS].sort());
      unmount();
      for (const [n, name] of ["fw-1", "HA pair", "\u2068soak\u2069 (\u2068ann\u2069)", "pve-login"].entries()) {
        names(() => null);
        sent.length = 0;
        server.use(grantsHandler(rows().slice(n, n + 1)));
        const one = renderWithProviders(<GrantsPage />);
        await waitFor(async () => expect(await namesShown()).toEqual([name]));
        await flushPending();
        expect([...sent].sort()).toEqual([...PAGE_READS, NAME_READS[n]].sort());
        one.unmount();
      }
    });

    it("fails the reservations read on an answer it did not ask for or cannot read, never a name", async () => {
      const item = { id: id(2), purpose: null, owner_name: "ann" };
      const answer = (items: unknown) =>
        server.use(http.get("/api/reservations/", () => HttpResponse.json({ items } as never)));
      answer([item]);
      expect(await fetchAdminReservationNames([id(2), id(2)])).toEqual(new Map([[id(2), item]]));
      for (const items of [[{ ...item, id: id(9) }], [{ ...item, owner_name: null }], null]) {
        answer(items);
        await expect(fetchAdminReservationNames([id(2)])).rejects.toThrow("could not be read");
      }
    });
  });

  it("renders an empty state when there are no grants", async () => {
    server.use(grantsHandler([]));
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());
  });

  it("renders a grant row resolved to its group name", async () => {
    server.use(grantsHandler([GRANT]));
    renderWithProviders(<GrantsPage />);

    // The filter select and the create modal's selects also render "device",
    // "view", etc. as <option> text (the modal is mounted but closed, not
    // unmounted), so scope assertions to the grants table itself.
    const table = await screen.findByRole("table");
    const row = within(table);
    await waitFor(() => expect(row.getByText("Network Team")).toBeInTheDocument());
    expect(row.getByText("device")).toBeInTheDocument();
    expect(row.getByText("view")).toBeInTheDocument();
    expect(row.getByText(GRANT.resource_id)).toBeInTheDocument();
  });

  it("blocks create and shows a validation toast when no group is selected", async () => {
    server.use(grantsHandler([]));
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    fireEvent.click(screen.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("Group is required"));
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("blocks create and shows a validation toast when resource id is not a uuid", async () => {
    server.use(grantsHandler([]));
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    const dialog = screen.getByRole("dialog", { name: "Create Grant" });
    const form = within(dialog);
    fireEvent.change(form.getByLabelText("Group"), { target: { value: "grp-1" } });
    fireEvent.change(form.getByLabelText("Resource ID"), { target: { value: "not-a-uuid" } });
    fireEvent.click(form.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Resource ID must be a valid UUID"),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("creates a grant through the modal and posts the right payload", async () => {
    let captured: unknown = null;
    server.use(
      grantsHandler([]),
      http.post("/api/acl/grants", async ({ request }) => {
        captured = await request.json();
        return HttpResponse.json(GRANT, { status: 201 });
      }),
    );
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    const dialog = screen.getByRole("dialog", { name: "Create Grant" });
    const form = within(dialog);

    fireEvent.change(form.getByLabelText("Group"), { target: { value: "grp-1" } });
    fireEvent.change(form.getByLabelText("Resource Type"), { target: { value: "topology" } });
    fireEvent.change(form.getByLabelText("Resource ID"), {
      target: { value: "22222222-2222-2222-2222-222222222222" },
    });
    fireEvent.change(form.getByLabelText("Permission"), { target: { value: "manage" } });
    fireEvent.click(form.getByRole("button", { name: "Create" }));

    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Grant created"));
    expect(captured).toEqual({
      group_id: "grp-1",
      resource_type: "topology",
      resource_id: "22222222-2222-2222-2222-222222222222",
      permission: "manage",
    });
  });

  it("surfaces the server detail message when create fails", async () => {
    server.use(
      grantsHandler([]),
      http.post("/api/acl/grants", () =>
        HttpResponse.json({ detail: "This grant already exists" }, { status: 409 }),
      ),
    );
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    const dialog = screen.getByRole("dialog", { name: "Create Grant" });
    const form = within(dialog);
    fireEvent.change(form.getByLabelText("Group"), { target: { value: "grp-1" } });
    fireEvent.change(form.getByLabelText("Resource ID"), {
      target: { value: "22222222-2222-2222-2222-222222222222" },
    });
    fireEvent.click(form.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("This grant already exists"),
    );
  });

  it("toasts a list-shaped detail as readable text instead of rendering the list", async () => {
    // FastAPI/pydantic validation errors shape `detail` as a list of error
    // objects, not a string. Passing that straight to toast.error would throw
    // "Objects are not valid as a React child" inside the Toaster, which
    // sits outside the app's ErrorBoundary and would blank the whole page.
    server.use(
      grantsHandler([]),
      http.post("/api/acl/grants", () =>
        HttpResponse.json(
          { detail: [{ type: "uuid_parsing", loc: ["body", "resource_id"], msg: "bad uuid" }] },
          { status: 422 },
        ),
      ),
    );
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    const dialog = screen.getByRole("dialog", { name: "Create Grant" });
    const form = within(dialog);
    fireEvent.change(form.getByLabelText("Group"), { target: { value: "grp-1" } });
    // A syntactically valid UUID so the client-side check passes and the
    // request actually reaches the (mocked) 422 server response.
    fireEvent.change(form.getByLabelText("Resource ID"), {
      target: { value: "22222222-2222-2222-2222-222222222222" },
    });
    fireEvent.click(form.getByRole("button", { name: "Create" }));

    // Issue #1314: errorDetail formats the list as "field: message".
    await waitFor(() => expect(toastError).toHaveBeenCalledWith("resource_id: bad uuid"));
  });

  it("renders an error state when the grants query fails", async () => {
    server.use(
      http.get("/api/acl/grants", () => HttpResponse.json({ detail: "boom" }, { status: 500 })),
    );
    renderWithProviders(<GrantsPage />);
    await waitFor(() =>
      expect(screen.getByRole("alert")).toHaveTextContent("Could not load grants. boom"),
    );
    expect(screen.queryByText("No grants found")).not.toBeInTheDocument();

    // Issue #1320: Retry refetches, and a good empty answer is the empty state.
    server.use(grantsHandler([]));
    fireEvent.click(screen.getByRole("button", { name: "Retry loading grants" }));
    expect(await screen.findByText("No grants found")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("deletes a grant through the confirm dialog", async () => {
    let deleteCalled = false;
    server.use(
      grantsHandler([GRANT]),
      http.delete("/api/acl/grants/grant-1", () => {
        deleteCalled = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderWithProviders(<GrantsPage />);
    const table = await screen.findByRole("table");
    await within(table).findByText("Network Team");

    fireEvent.click(clickRowDelete());
    const confirm = within(screen.getByRole("dialog", { name: /Delete Grant/i }));
    fireEvent.click(confirm.getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(deleteCalled).toBe(true));
    await waitFor(() => expect(toastSuccess).toHaveBeenCalledWith("Grant deleted"));
  });

  it("surfaces the server detail message when delete fails", async () => {
    server.use(
      grantsHandler([GRANT]),
      http.delete("/api/acl/grants/grant-1", () =>
        HttpResponse.json({ detail: "grant not found" }, { status: 404 }),
      ),
    );
    renderWithProviders(<GrantsPage />);
    const table = await screen.findByRole("table");
    await within(table).findByText("Network Team");

    fireEvent.click(clickRowDelete());
    const confirm = within(screen.getByRole("dialog", { name: /Delete Grant/i }));
    fireEvent.click(confirm.getByRole("button", { name: "Delete" }));

    await waitFor(() => expect(toastError).toHaveBeenCalledWith("grant not found"));
  });

  it("blocks create with a validation toast when the resource id is left blank", async () => {
    server.use(grantsHandler([]));
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    const dialog = screen.getByRole("dialog", { name: "Create Grant" });
    const form = within(dialog);
    fireEvent.change(form.getByLabelText("Group"), { target: { value: "grp-1" } });
    fireEvent.click(form.getByRole("button", { name: "Create" }));

    await waitFor(() =>
      expect(toastError).toHaveBeenCalledWith("Resource ID is required"),
    );
    expect(toastSuccess).not.toHaveBeenCalled();
  });

  it("cancel closes the create modal without submitting", async () => {
    server.use(grantsHandler([]));
    renderWithProviders(<GrantsPage />);
    await waitFor(() => expect(screen.getByText("No grants found")).toBeInTheDocument());

    fireEvent.click(screen.getByRole("button", { name: "Create Grant" }));
    const dialog = screen.getByRole("dialog", { name: "Create Grant" });
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));

    expect(screen.queryByRole("dialog", { name: "Create Grant" })).not.toBeInTheDocument();
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(toastError).not.toHaveBeenCalled();
  });

  it("cancelling the delete confirm dialog issues no delete call", async () => {
    let deleteCalled = false;
    server.use(
      grantsHandler([GRANT]),
      http.delete("/api/acl/grants/grant-1", () => {
        deleteCalled = true;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderWithProviders(<GrantsPage />);
    const table = await screen.findByRole("table");
    await within(table).findByText("Network Team");

    fireEvent.click(clickRowDelete());
    const confirmEl = screen.getByRole("dialog", { name: /Delete Grant/i });
    fireEvent.click(within(confirmEl).getByRole("button", { name: "Cancel" }));

    // Issue #1142: a delete the click started reaches the handler only after
    // a few async hops, so let them run before asserting it never happened.
    await flushPending();
    expect(deleteCalled).toBe(false);
    expect(confirmEl).not.toHaveAttribute("open");
  });

  describe("filters", () => {
    it("filters by group, then resource type, and resets to the first page on each change", async () => {
      const requests: { group_id: string | null; resource_type: string | null; skip: string | null }[] = [];
      server.use(
        http.get("/api/acl/grants", ({ request }) => {
          const url = new URL(request.url);
          requests.push({
            group_id: url.searchParams.get("group_id"),
            resource_type: url.searchParams.get("resource_type"),
            skip: url.searchParams.get("skip"),
          });
          return HttpResponse.json({ items: [GRANT], total: 1, skip: 0, limit: 50 });
        }),
      );
      renderWithProviders(<GrantsPage />);
      await waitFor(() => expect(requests.length).toBeGreaterThan(0));

      // The create modal (closed, but always mounted) has its own "Group"
      // and "Resource Type" labels, so getByLabelText would find two matches;
      // the filter controls have distinct ids to select by instead.
      const filterGroup = document.getElementById("grant-filter-group") as HTMLSelectElement;
      const filterResourceType = document.getElementById(
        "grant-filter-resource-type",
      ) as HTMLSelectElement;

      fireEvent.change(filterGroup, { target: { value: "grp-2" } });
      await waitFor(() =>
        expect(requests[requests.length - 1]).toEqual({
          group_id: "grp-2",
          resource_type: null,
          skip: "0",
        }),
      );

      fireEvent.change(filterResourceType, { target: { value: "topology" } });
      await waitFor(() =>
        expect(requests[requests.length - 1]).toEqual({
          group_id: "grp-2",
          resource_type: "topology",
          skip: "0",
        }),
      );
    });

    it("ignores a partial resource-id filter as unparseable, then applies it once it is a full uuid", async () => {
      const requests: (string | null)[] = [];
      server.use(
        http.get("/api/acl/grants", ({ request }) => {
          requests.push(new URL(request.url).searchParams.get("resource_id"));
          return HttpResponse.json({ items: [GRANT], total: 1, skip: 0, limit: 50 });
        }),
      );
      renderWithProviders(<GrantsPage />);
      await waitFor(() => expect(requests.length).toBeGreaterThan(0));

      const filterResourceId = document.getElementById(
        "grant-filter-resource-id",
      ) as HTMLInputElement;

      fireEvent.change(filterResourceId, { target: { value: "not-a-full-uuid" } });
      // Issue #1142: a waitFor on "last request is null" is already true from
      // the initial load, so it proves nothing. Let any request the keystroke
      // started arrive, then assert the partial id was never sent.
      await flushPending();
      expect(requests).not.toContain("not-a-full-uuid");
      expect(requests[requests.length - 1]).toBeNull();

      fireEvent.change(filterResourceId, {
        target: { value: "11111111-1111-1111-1111-111111111111" },
      });
      await waitFor(() =>
        expect(requests[requests.length - 1]).toBe("11111111-1111-1111-1111-111111111111"),
      );
      expect(requests).not.toContain("not-a-full-uuid");
    });

    it("shows Clear filters only once a filter is active, and clearing resets every field", async () => {
      server.use(grantsHandler([GRANT]));
      renderWithProviders(<GrantsPage />);
      await waitFor(() => expect(screen.getByRole("table")).toBeInTheDocument());

      expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();

      const filterGroup = document.getElementById("grant-filter-group") as HTMLSelectElement;
      fireEvent.change(filterGroup, { target: { value: "grp-1" } });
      const clearBtn = await screen.findByRole("button", { name: "Clear filters" });
      fireEvent.click(clearBtn);

      expect(screen.queryByRole("button", { name: "Clear filters" })).not.toBeInTheDocument();
      expect(filterGroup.value).toBe("");
    });
  });
});
