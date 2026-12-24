import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, focusManager, type QueryClient } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { createQueryClient } from "@/lib/createQueryClient";

// Issue #2253: the preferences store belongs to one account. It is cleared, and
// read again, when the signed-in account changes, by whatever path the account
// changes. The real login page, guards, layout, list pages, stores, and API
// client run here against a preferences service kept in memory: one record per
// account, chosen by the token of each request, a PATCH merged one level deep.

vi.mock("react-hot-toast", () => ({
  default: { success: vi.fn(), error: vi.fn(), remove: vi.fn() },
}));

import { server } from "../mocks/server";
import { fakeJwt } from "../fixtures/jwt";
import apiClient from "@/api/client";
import { adoptSignInTokens } from "@/api/auth";
import { AuthGuard, GuestGuard } from "@/components/guards";
import { AppLayout } from "@/components/layout/AppLayout";
import { InventoryPage } from "@/pages/InventoryPage";
import { LoginPage } from "@/pages/LoginPage";
import { ReservationsPage } from "@/pages/ReservationsPage";
import { TopologyPage } from "@/pages/TopologyPage";
import { resetOnSignOut } from "@/queryClient";
import { tokenSubject, useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";

const ALICE = fakeJwt("alice");
const CAROL = fakeJwt("carol");

type Stored = {
  saved_filters: Record<string, Record<string, string>>;
  page_sizes: Record<string, number>;
  extras: Record<string, unknown>;
};
const PAGES = [
  {
    name: "Inventory",
    link: "Inventory",
    prefKey: "inventory",
    searchLabel: "Search devices",
    alices: { search: "alice-search", topology_type: "CLOUD" },
    carols: { search: "carol-search", topology_type: "PHYSICAL" },
    /** What alice picks, and what carol picks after her, on one control. */
    label: "Status",
    field: "status",
    aliceValue: "OFFLINE",
    carolValue: "MAINTENANCE",
  },
  {
    name: "Reservations",
    link: "Reservations",
    prefKey: "reservations",
    searchLabel: "Search reservations",
    alices: { search: "alice-search", purpose_category: "training" },
    carols: { search: "carol-search", purpose_category: "testing" },
    label: "Status",
    field: "status",
    aliceValue: "FAILED",
    carolValue: "ACTIVE",
  },
  {
    name: "Topologies",
    link: "Topology",
    prefKey: "topologies",
    searchLabel: "Search topologies",
    alices: { search: "alice-search" },
    carols: { search: "carol-search" },
    label: "Owner",
    field: "owner",
    // The only choice beside the default; carol makes it again for herself.
    aliceValue: "mine",
    carolValue: "mine",
  },
];
type ListPage = (typeof PAGES)[number];

const storedFor = (who: "alices" | "carols"): Stored => ({
  saved_filters: Object.fromEntries(PAGES.map((p) => [p.prefKey, { ...p[who] }])) as never,
  page_sizes: { inventory: who === "alices" ? 25 : 100 },
  extras: { mark: who },
});

/** How alice's preferences read ends; "held" waits for `release`. */
type ReadMode = "read" | "failed" | "held";

function serve(aliceMode: ReadMode) {
  const prefs = {
    stored: { alice: storedFor("alices"), carol: storedFor("carols") } as Record<string, Stored>,
    reads: [] as string[],
    patches: [] as { by: string; body: Partial<Stored> }[],
    release: () => {},
    /** Alice's saves are refused while true. */
    refuseAlicesSaves: false,
    /** Answers carol's sign-in, once the login form was submitted. */
    answerSignIn: () => {},
    refreshes: 0,
    /** Whose requests `/thing` got. */
    things: [] as string[],
  };
  const by = (request: Request) =>
    tokenSubject((request.headers.get("Authorization") ?? "").replace("Bearer ", "")) ?? "nobody";
  const list = (path: string) =>
    http.get(path, () => HttpResponse.json({ items: [], total: 0, skip: 0, limit: 50 }));
  server.use(
    http.get("/api/config/status", () => HttpResponse.json({ configured: true })),
    http.get("/api/auth/login-options", () =>
      HttpResponse.json({ auth_method: "local", registration_open: true, password_login: true, sso: null }),
    ),
    http.post("/api/auth/login", async () => {
      await new Promise<void>((resolve) => {
        prefs.answerSignIn = resolve;
      });
      return HttpResponse.json({ access_token: CAROL, refresh_token: "RC" });
    }),
    http.post("/api/auth/logout", () => new HttpResponse(null, { status: 204 })),
    http.post("/api/auth/refresh", () => {
      prefs.refreshes += 1;
      return HttpResponse.json({ access_token: CAROL, refresh_token: "RC" });
    }),
    // Refuses alice's token only.
    http.get("/api/thing", ({ request }) => {
      prefs.things.push(by(request));
      return by(request) === "alice"
        ? HttpResponse.json({ detail: "expired" }, { status: 401 })
        : HttpResponse.json({});
    }),
    http.get("/api/auth/me", ({ request }) =>
      HttpResponse.json({ id: by(request), role: "admin", username: by(request), email: "a@b.c" }),
    ),
    http.get("/api/user-profile/preferences", async ({ request }) => {
      const who = by(request);
      prefs.reads.push(who);
      if (who === "alice" && aliceMode === "failed") {
        return HttpResponse.json({ detail: "preferences are down" }, { status: 503 });
      }
      if (who === "alice" && aliceMode === "held") {
        await new Promise<void>((resolve) => {
          prefs.release = resolve;
        });
      }
      return HttpResponse.json({ user_id: who, updated_at: "", ...prefs.stored[who] });
    }),
    http.patch("/api/user-profile/preferences", async ({ request }) => {
      const who = by(request);
      const body = (await request.json()) as Partial<Stored>;
      prefs.patches.push({ by: who, body });
      if (who === "alice" && prefs.refuseAlicesSaves) {
        return HttpResponse.json({ detail: "saving is down" }, { status: 503 });
      }
      const old = prefs.stored[who];
      prefs.stored[who] = {
        saved_filters: { ...old.saved_filters, ...body.saved_filters },
        page_sizes: { ...old.page_sizes, ...body.page_sizes },
        extras: { ...old.extras, ...body.extras },
      };
      return HttpResponse.json({ user_id: who, updated_at: "", ...prefs.stored[who] });
    }),
    http.get("/api/notifications/notifications/unread-count", () => HttpResponse.json({ count: 0 })),
    http.get("/api/notifications/notifications", () => HttpResponse.json({ items: [], total: 0 })),
    http.get("/api/reservations/purpose-categories", () =>
      HttpResponse.json({ categories: ["training", "testing"] }),
    ),
    list("/api/inventory/templates"),
    list("/api/inventory/devices"),
    list("/api/reservations/"),
    list("/api/cabling/topologies"),
  );
  return prefs;
}

let client: QueryClient;
let stopReset: () => void;

function renderApp(path: string) {
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route
            path="/login"
            element={
              <GuestGuard>
                <LoginPage />
              </GuestGuard>
            }
          />
          <Route
            element={
              <AuthGuard>
                <AppLayout />
              </AuthGuard>
            }
          >
            <Route path="/inventory" element={<InventoryPage />} />
            <Route path="/reservations" element={<ReservationsPage />} />
            <Route path="/topology" element={<TopologyPage />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

/** Another tab's sign-in or sign-out: it writes the shared storage, this tab gets the event. */
function otherTabStores(access: string | null, refresh: string | null) {
  act(() => {
    if (access && refresh) {
      localStorage.setItem("refresh_token", refresh);
      localStorage.setItem("access_token", access);
    } else {
      localStorage.clear();
    }
    window.dispatchEvent(
      new StorageEvent("storage", { key: access ? "access_token" : null, storageArea: localStorage }),
    );
  });
}

async function submitLogin() {
  fireEvent.change(await screen.findByLabelText("Email"), { target: { value: "carol@x" } });
  fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } });
  fireEvent.click(screen.getByRole("button", { name: "Sign in" }));
}

const panel = () => within(screen.getByRole("region", { name: "Filters" }));
const control = (label: string) => panel().getByLabelText(label) as HTMLInputElement;
const change = (label: string, value: string) =>
  fireEvent.change(control(label), { target: { value } });
const openPage = async (page: ListPage) => {
  fireEvent.click(screen.getByRole("link", { name: page.link }));
  await screen.findByLabelText(page.searchLabel);
};

/** Runs every timer a page or the store could still save from, and lets its request land. */
async function settle() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(5_000);
  });
}

/** Alice, on her page, picks a filter that is kept and types a search the page has not applied yet. */
async function aliceWorksOn(page: ListPage, prefs: ReturnType<typeof serve>, mode: ReadMode) {
  await openPage(page);
  await waitFor(() => expect(prefs.reads).toContain("alice"));
  if (mode === "read") {
    await waitFor(() => expect(control(page.searchLabel).value).toBe("alice-search"));
  }
  if (mode === "failed") await screen.findByRole("alert");
  change(page.label, page.aliceValue);
  await settle();
  // No timer has run since: only the page itself holds this text.
  change(page.searchLabel, "alice-typed");
}

/**
 * After the change to carol: the store was cleared and read again, the page
 * shows what that read returned, and a filter change is saved merged over it.
 */
async function expectReadAnew(page: ListPage, prefs: ReturnType<typeof serve>, patchesBefore: number) {
  await screen.findByText("carol");
  prefs.release();
  await settle();
  await openPage(page);
  await waitFor(() => expect(control(page.searchLabel).value).toBe("carol-search"));
  expect(control(page.label).value).not.toBe(page.aliceValue);
  expect(prefs.patches.slice(patchesBefore)).toEqual([]);
  expect(prefs.reads.filter((who) => who === "carol")).toHaveLength(1);

  change(page.label, page.carolValue);
  await settle();
  const saved = { ...page.carols, [page.field]: page.carolValue };
  expect(prefs.patches.slice(patchesBefore)).toHaveLength(1);
  expect(prefs.patches.at(-1)).toMatchObject({
    by: "carol",
    body: { saved_filters: { [page.prefKey]: saved } },
  });
  const carols = storedFor("carols");
  expect(prefs.stored.carol).toEqual({
    ...carols,
    saved_filters: { ...carols.saved_filters, [page.prefKey]: saved },
  });
}

beforeEach(() => {
  // Every timer is fake but still runs with the clock, so waitFor and MSW work
  // and `settle` can jump past every debounce.
  vi.useFakeTimers({ shouldAdvanceTime: true });
  localStorage.clear();
  useAuthStore.setState({
    accessToken: null,
    refreshToken: null,
    user: null,
    isAuthenticated: false,
    lastSubject: null,
  });
  usePreferencesStore.getState().clear();
  client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  stopReset = resetOnSignOut(client);
});

afterEach(() => {
  stopReset();
  vi.useRealTimers();
  focusManager.setFocused(undefined);
  localStorage.clear();
});

const signedInAsAlice = () => act(() => useAuthStore.getState().setTokens(ALICE, "RA"));

/** Every way the signed-in account of a tab changes; `arrive` signs alice in, `change` carol. */
const CHANGES: Record<
  string,
  { arrive: () => Promise<void>; change: (prefs: ReturnType<typeof serve>) => Promise<void> }
> = {
  "a sign-out and a sign-in": {
    arrive: async () => {
      signedInAsAlice();
      renderApp("/inventory");
    },
    change: async () => {
      fireEvent.click(screen.getByRole("button", { name: "Logout" }));
      await submitLogin();
      await settle();
    },
  },
  "another tab's session adopted": {
    arrive: async () => {
      signedInAsAlice();
      renderApp("/inventory");
    },
    change: async () => otherTabStores(CAROL, "RC"),
  },
  "a refresh that returns another account": {
    arrive: async () => {
      signedInAsAlice();
      renderApp("/inventory");
    },
    // The request is alice's: it is not sent again for carol, and nothing that
    // waited for it goes on (IAM-UI-2).
    change: async (prefs) => {
      const goesOn = vi.fn();
      apiClient.get("/thing").then(goesOn, goesOn);
      await settle();
      expect(prefs.refreshes).toBe(1);
      expect(prefs.things).toEqual(["alice"]);
      expect(goesOn).not.toHaveBeenCalled();
    },
  },
  "storage cleared by another tab, then a sign-in": {
    arrive: async () => {
      signedInAsAlice();
      renderApp("/inventory");
    },
    change: async () => {
      otherTabStores(null, null);
      await submitLogin();
      await settle();
    },
  },
};

describe.each(Object.entries(CHANGES))(
  "the preferences store is cleared and read again on %s (issue #2253)",
  (_name, path) => {
    it.each(["read", "failed", "held"] as const)(
      "when the first account's read was %s",
      async (mode) => {
        const page = PAGES[0];
        const prefs = serve(mode);
        await path.arrive();
        await screen.findByText("alice");
        await aliceWorksOn(page, prefs, mode);
        const patchesBefore = prefs.patches.length;
        // Read: her change was sent as hers. Not read: it is held.
        expect(patchesBefore).toBe(mode === "read" ? 1 : 0);
        const alices = structuredClone(prefs.stored.alice);

        await path.change(prefs);
        await act(async () => prefs.answerSignIn());
        await expectReadAnew(page, prefs, patchesBefore);
        expect(prefs.stored.alice).toEqual(alices);
      },
    );
  },
);

it.each(Object.entries(CHANGES))(
  "a change whose save failed is dropped, with its notice, on %s (issue #2272)",
  async (_name, path) => {
    const page = PAGES[0];
    const prefs = serve("read");
    prefs.refuseAlicesSaves = true;
    await path.arrive();
    await screen.findByText("alice");
    await aliceWorksOn(page, prefs, "read");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not save your list settings.");
    const patchesBefore = prefs.patches.length;

    await path.change(prefs);
    await act(async () => prefs.answerSignIn());
    await expectReadAnew(page, prefs, patchesBefore);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(prefs.stored.alice).toEqual(storedFor("alices"));
  },
);

it("a Retry of the first account still out leaves the next account's Retry working", async () => {
  const prefs = serve("read");
  prefs.refuseAlicesSaves = true;
  signedInAsAlice();
  renderApp("/inventory");
  await aliceWorksOn(PAGES[0], prefs, "read");
  const retry = { name: "Retry saving your list settings" };
  const button = await screen.findByRole("button", retry);
  let saves = 0;
  server.use(
    http.patch("/api/user-profile/preferences", async ({ request }) => {
      saves += 1;
      if (request.headers.get("Authorization") === `Bearer ${ALICE}`) await new Promise(() => {});
      return HttpResponse.json({ detail: "saving is down" }, { status: 503 });
    }),
  );
  fireEvent.click(button);
  await waitFor(() => expect(saves).toBe(1));
  expect(button).toHaveTextContent("Retrying...");

  // Carol's tokens replace alice's with no moment of nobody: the layout stays.
  act(() => useAuthStore.getState().setTokens(CAROL, "RC"));
  await waitFor(() => expect(control(PAGES[0].searchLabel).value).toBe("carol-search"));
  change(PAGES[0].label, PAGES[0].carolValue);
  await settle();
  fireEvent.click(await screen.findByRole("button", retry));
  await waitFor(() => expect(saves).toBe(3));
});

it("a sign-in answered after its page is gone leaves the signed-in account as it is", async () => {
  const page = PAGES[0];
  const prefs = serve("read");
  renderApp("/login");
  await submitLogin();
  await settle();
  otherTabStores(ALICE, "RA");
  await screen.findByText("alice");
  await aliceWorksOn(page, prefs, "read");

  await act(async () => prefs.answerSignIn());
  await settle();
  expect(useAuthStore.getState().accessToken).toBe(ALICE);
  expect(localStorage.getItem("access_token")).toBe(ALICE);
  expect(screen.getByText("alice")).toBeInTheDocument();
  expect(control(page.searchLabel).value).toBe("alice-typed");
  expect(prefs.reads).toEqual(["alice"]);
});

describe.each(PAGES)("$name, open while the signed-in account changes (issue #2253)", (page) => {
  it("starts anew with the new account's stored filters", async () => {
    const prefs = serve("read");
    signedInAsAlice();
    renderApp("/topology");
    await screen.findByText("alice");
    await aliceWorksOn(page, prefs, "read");
    const alices = structuredClone(prefs.stored.alice);

    // The page stays where it is: no sign-out, no navigation.
    act(() => adoptSignInTokens(client, { access_token: CAROL, refresh_token: "RC" }));
    // Until her own values are read, the page shows defaults.
    expect(control(page.searchLabel).value).toBe("");
    expect(control(page.label).value).not.toBe(page.aliceValue);
    await expectReadAnew(page, prefs, 1);
    expect(prefs.stored.alice).toEqual(alices);
  });

  it("keeps what the person typed when the same account gets new tokens", async () => {
    const prefs = serve("read");
    signedInAsAlice();
    renderApp("/topology");
    await screen.findByText("alice");
    await aliceWorksOn(page, prefs, "read");

    act(() => useAuthStore.getState().setTokens(fakeJwt("alice", 2), "RA2"));
    expect(control(page.searchLabel).value).toBe("alice-typed");
    await settle();
    expect(prefs.reads).toEqual(["alice"]);
    expect(prefs.stored.alice.saved_filters[page.prefKey]).toEqual({
      ...page.alices,
      [page.field]: page.aliceValue,
      search: "alice-typed",
    });
  });
});
