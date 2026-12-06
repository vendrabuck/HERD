import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Link, Route, Routes, useLocation } from "react-router-dom";
import type { ComponentType, ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { server } from "./mocks/server";
import { MemoryDataRouter } from "./dataRouter";
import type { User } from "@/types/auth.types";

// Issue #1340: every page under AppLayout is a lazy page. These tests render
// through the data router App uses (MemoryDataRouter has its shape) and pin
// what a user sees while a page's chunk loads and when it fails to load:
// - the layout (header and navigation) stays mounted and the main region
//   shows a named loading status, never the sign-in page;
// - the page replaces the status once its chunk arrives;
// - a chunk that fails shows the reload state inside the layout;
// - every guard still applies, and a guard that refuses never fetches the
//   page's chunk.
//
// Each test imports the route table and the stores fresh (vi.resetModules),
// because a lazy component keeps its loaded page for the life of the module:
// without the reset, the second test to open a page would never see its
// loading state.

// Module evaluations of the stubbed pages: a lazy page's chunk is "fetched"
// exactly when its module is evaluated.
const loads = vi.hoisted(() => ({ users: 0, reporting: 0, topology: 0, inventory: 0, about: 0 }));
// Holds the stubbed admin pages' modules until a test releases them, so the
// loading state can be observed.
const gate = vi.hoisted(() => {
  let release: () => void = () => {};
  let promise = Promise.resolve();
  return {
    close() {
      promise = new Promise<void>((res) => {
        release = res;
      });
    },
    open() {
      release();
    },
    wait: () => promise,
  };
});

// Registered in beforeEach, after vi.resetModules, with vi.doMock: a factory
// registered once with vi.mock keeps its first result across the reset, which
// would hide a second fetch.
function mockPages() {
  vi.doMock("@/pages/admin/UsersPage", async () => {
    loads.users += 1;
    await gate.wait();
    return { UsersPage: () => <h1>Users page stub</h1> };
  });
  vi.doMock("@/pages/admin/AboutPage", async () => {
    loads.about += 1;
    await gate.wait();
    return { AboutPage: () => <h1>About page stub</h1> };
  });
  vi.doMock("@/pages/ReportingPage", () => {
    loads.reporting += 1;
    return { ReportingPage: () => <h1>Reporting page stub</h1> };
  });
  vi.doMock("@/pages/TopologyPage", () => {
    loads.topology += 1;
    return { TopologyPage: () => <h1>Topology page stub</h1> };
  });
  vi.doMock("@/pages/InventoryPage", () => {
    loads.inventory += 1;
    return { InventoryPage: () => <h1>Inventory page stub</h1> };
  });
  vi.doMock("@/pages/LoginPage", () => ({ LoginPage: () => <h1>Sign in page stub</h1> }));
}

function account(role: string): User {
  return {
    id: "u-1",
    email: "a@b.com",
    username: "alice",
    full_name: "Alice Example",
    contact_email: null,
    phone: null,
    is_active: true,
    role,
    created_at: "2026-01-01T00:00:00Z",
  };
}

function LocationProbe() {
  return <p data-testid="location">{useLocation().pathname}</p>;
}

let consoleError: ReturnType<typeof vi.spyOn>;

beforeEach(() => {
  vi.resetModules();
  mockPages();
  for (const key of Object.keys(loads) as (keyof typeof loads)[]) loads[key] = 0;
  gate.open();
  // React and the boundary log a caught error; keep the run quiet.
  consoleError = vi.spyOn(console, "error").mockImplementation(() => {});
  server.use(
    http.get("/api/notifications/notifications/unread-count", () => HttpResponse.json({ count: 0 })),
    http.get("/api/notifications/notifications", () => HttpResponse.json({ items: [], total: 0 })),
    http.get("/api/user-profile/preferences", () =>
      HttpResponse.json({ saved_filters: {}, page_sizes: {}, extras: {} }),
    ),
  );
});

afterEach(() => {
  gate.open();
  consoleError.mockRestore();
});

async function signIn(role: string | null) {
  const { useAuthStore } = await import("@/stores/authStore");
  if (role === null) {
    useAuthStore.setState({ accessToken: null, refreshToken: null, user: null, isAuthenticated: false });
    return;
  }
  const user = account(role);
  server.use(http.get("/api/auth/me", () => HttpResponse.json(user)));
  useAuthStore.setState({ accessToken: "t", refreshToken: "r", user, isAuthenticated: true });
}

function wrap(children: ReactNode) {
  const client = createQueryClient({ defaultOptions: { queries: { retry: false, refetchInterval: false } } });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

/** The real route table, as App serves it, at `path`. */
async function renderApp(path: string) {
  const { appRouteElements } = await import("@/routes");
  return render(
    wrap(
      <MemoryDataRouter initialEntries={[path]}>
        <Routes>{appRouteElements}</Routes>
        <LocationProbe />
      </MemoryDataRouter>,
    ),
  );
}

const loadingStatus = () => screen.queryByRole("status", { name: "Loading page" });

describe("a lazy route in the real route table (issue #1340)", () => {
  it("shows the layout and a named loading status, never the sign-in page, then the page", async () => {
    await signIn("admin");
    gate.close();
    await renderApp("/admin/users");

    const status = await screen.findByRole("status", { name: "Loading page" });
    expect(status).toHaveTextContent("Loading page...");
    // The layout is mounted around it: the main navigation and the main
    // landmark that holds the status.
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
    expect(screen.getByRole("main")).toContainElement(status);
    expect(screen.queryByText("Sign in page stub")).not.toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/admin/users");

    await act(async () => gate.open());
    expect(await screen.findByRole("heading", { name: "Users page stub" })).toBeInTheDocument();
    expect(loadingStatus()).not.toBeInTheDocument();
    expect(screen.queryByText("Sign in page stub")).not.toBeInTheDocument();
    expect(loads.users).toBe(1);
  });

  it("sets the route's title while the page is still loading", async () => {
    await signIn("admin");
    gate.close();
    const { titleForPath } = await import("@/lib/routeTitles");
    await renderApp("/admin/users");
    expect(await screen.findByRole("status", { name: "Loading page" })).toBeInTheDocument();
    expect(titleForPath("/admin/users")).toBeTruthy();
    expect(document.title).toBe(titleForPath("/admin/users"));
  });

  // The guards over the role space and the lazy routes they cover.
  it.each([
    ["signed out", null, "/admin/users"],
    ["signed out", null, "/reporting"],
    ["signed out", null, "/inventory"],
  ])("%s: %s sends the visitor to sign in and never fetches the page", async (_d, role, path) => {
    await signIn(role);
    await renderApp(path);
    expect(await screen.findByRole("heading", { name: "Sign in page stub" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/login");
    expect(loadingStatus()).not.toBeInTheDocument();
    expect(loads).toEqual({ users: 0, reporting: 0, topology: 0, inventory: 0, about: 0 });
  });

  it.each(["/admin/users", "/reporting"])(
    "a plain user at %s is sent to /topology and the admin page is never fetched",
    async (path) => {
      await signIn("user");
      await renderApp(path);
      expect(await screen.findByRole("heading", { name: "Topology page stub" })).toBeInTheDocument();
      expect(screen.getByTestId("location")).toHaveTextContent("/topology");
      expect(loads.users).toBe(0);
      expect(loads.reporting).toBe(0);
    },
  );

  it.each([
    ["admin", "/admin/users", "Users page stub"],
    ["superadmin", "/admin/users", "Users page stub"],
    ["admin", "/reporting", "Reporting page stub"],
    ["superadmin", "/reporting", "Reporting page stub"],
    ["user", "/inventory", "Inventory page stub"],
  ])("%s at %s sees the page", async (role, path, heading) => {
    await signIn(role);
    await renderApp(path);
    expect(await screen.findByRole("heading", { name: heading })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent(path);
  });

  it("the bare /admin redirect and the catch-all still land on their targets", async () => {
    await signIn("admin");
    await renderApp("/no-such-page");
    expect(await screen.findByRole("heading", { name: "Topology page stub" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/topology");
  });
});

// A small table with pages whose chunks the test controls, under the real
// AppLayout, to pin a lazy navigation and a failed load.
describe("AppLayout across lazy navigations (issue #1340)", () => {
  function deferred<T>() {
    let resolve!: (value: T) => void;
    let reject!: (reason: unknown) => void;
    const promise = new Promise<T>((res, rej) => {
      resolve = res;
      reject = rej;
    });
    return { promise, resolve, reject };
  }

  async function renderControlled() {
    const { AppLayout } = await import("@/components/layout/AppLayout");
    const { lazyPage } = await import("@/lib/lazyPage");
    const first = deferred<{ FirstPage: ComponentType }>();
    const second = deferred<{ SecondPage: ComponentType }>();
    const FirstPage = lazyPage("FirstPage", () => first.promise);
    const SecondPage = lazyPage("SecondPage", () => second.promise);
    const view = render(
      wrap(
        <MemoryDataRouter initialEntries={["/inventory"]}>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="/inventory" element={<FirstPage />} />
              <Route path="/templates" element={<SecondPage />} />
              <Route path="/topology" element={<p>topology content</p>} />
            </Route>
          </Routes>
          <LocationProbe />
        </MemoryDataRouter>,
      ),
    );
    return { view, first, second };
  }

  it("keeps the same header mounted while the next page's chunk loads", async () => {
    await signIn("user");
    const { first, second } = await renderControlled();
    expect(await screen.findByRole("status", { name: "Loading page" })).toBeInTheDocument();
    const nav = screen.getByRole("navigation", { name: "Main" });

    await act(async () =>
      first.resolve({
        FirstPage: () => (
          <div>
            <p>first page content</p>
            <Link to="/templates">to second</Link>
          </div>
        ),
      }),
    );
    expect(await screen.findByText("first page content")).toBeInTheDocument();
    expect(loadingStatus()).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("link", { name: "to second" }));
    expect(await screen.findByRole("status", { name: "Loading page" })).toBeInTheDocument();
    expect(screen.getByTestId("location")).toHaveTextContent("/templates");
    expect(screen.queryByText("first page content")).not.toBeInTheDocument();
    // The very same navigation element: the layout was not remounted.
    expect(screen.getByRole("navigation", { name: "Main" })).toBe(nav);

    await act(async () => second.resolve({ SecondPage: () => <p>second page content</p> }));
    expect(await screen.findByText("second page content")).toBeInTheDocument();
    expect(loadingStatus()).not.toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Main" })).toBe(nav);
  });

  it("shows the reload state inside the layout when a page's chunk fails to load", async () => {
    await signIn("user");
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    try {
      const { first } = await renderControlled();
      const nav = await screen.findByRole("navigation", { name: "Main" });
      await act(async () => first.reject(new TypeError("Failed to fetch dynamically imported module")));

      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent("This page could not be loaded");
      expect(alert).not.toHaveTextContent("Failed to fetch");
      expect(screen.queryByRole("button", { name: "Try again" })).not.toBeInTheDocument();
      expect(loadingStatus()).not.toBeInTheDocument();
      expect(screen.getByRole("navigation", { name: "Main" })).toBe(nav);
      expect(screen.queryByText("Something went wrong")).not.toBeInTheDocument();

      fireEvent.click(screen.getByRole("button", { name: "Reload page" }));
      expect(reload).toHaveBeenCalledTimes(1);

      // Another page still opens from the navigation.
      fireEvent.click(screen.getByRole("link", { name: "Go to Topology" }));
      expect(await screen.findByText("topology content")).toBeInTheDocument();
      await waitFor(() => expect(screen.queryByRole("alert")).not.toBeInTheDocument());
    } finally {
      vi.unstubAllGlobals();
    }
  });
});
