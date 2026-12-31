import { http, HttpResponse } from "msw";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter, Route, Routes, createMemoryRouter, RouterProvider, useLocation } from "react-router-dom";
import { act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, it, expect, beforeEach } from "vitest";
import { ADMIN_NAV } from "@/lib/adminNav";

import { server } from "../mocks/server";
import { AppLayout } from "@/components/layout/AppLayout";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { resetOnSignOut } from "@/queryClient";
import type { User } from "@/types/auth.types";
import { APP_VERSION } from "@/lib/appVersion";
import { flushPending } from "../flushPending";
import { ALICE, ALICE_NEXT, CAROL, sentBy, signIn, startSignedOut } from "../fixtures/accountChange";

function user(overrides: Partial<User> = {}): User {
  return {
    id: "u-1",
    email: "a@b.com",
    username: "alice",
    full_name: "alice",
    contact_email: null,
    phone: null,
    is_active: true,
    role: "user",
    created_at: "2026-01-01T00:00:00Z",
    ...overrides,
  };
}

function renderLayout(
  initialEntry = "/inventory",
  client = createQueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  }),
) {
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route element={<AppLayout />}>
            <Route path="*" element={<div>page content</div>} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

// Reports the router's current location so a test can assert navigation
// happened, without relying on renderLayout's static "page content" stub.
function LocationProbe() {
  const location = useLocation();
  return <div data-testid="location-probe">{location.pathname}</div>;
}

function renderLayoutWithLocationProbe(initialEntry = "/inventory") {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route element={<AppLayout />}>
            <Route path="*" element={<LocationProbe />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const ADMIN_DROPDOWN_ENTRIES: [string, string][] = [
  ["/admin/add-device", "Add Device"],
  ["/admin/create-with-ai", "Create with AI"],
  ["/admin/groups", "User Groups"],
  ["/admin/device-groups", "Device Groups"],
  ["/admin/connections", "Connections"],
  ["/admin/drivers", "Drivers"],
  ["/admin/grants", "Grants"],
  ["/admin/hypervisors", "Hypervisors"],
  ["/admin/ldap-sync", "LDAP Sync"],
  ["/admin/users", "Users"],
  ["/admin/api-tokens", "API Tokens"],
  ["/admin/webhooks", "Webhooks"],
  ["/admin/secrets", "Secrets"],
  ["/admin/about", "About"],
];

beforeEach(() => {
  useAuthStore.setState({
    accessToken: "t",
    refreshToken: "r",
    user: null,
    isAuthenticated: true,
  });
  usePreferencesStore.setState({
    savedFilters: {},
    pageSizes: {},
    extras: {},
    loaded: false,
  });
  server.use(
    http.get("/api/notifications/notifications/unread-count", () =>
      HttpResponse.json({ count: 0 }),
    ),
    http.get("/api/notifications/notifications", () =>
      HttpResponse.json({ items: [], total: 0 }),
    ),
    http.get("/api/user-profile/preferences", () =>
      HttpResponse.json({ saved_filters: {}, page_sizes: {}, extras: {} }),
    ),
    http.get("/api/ai/status", () => HttpResponse.json({ enabled: true, admin_assistant: true })),
  );
});

describe("AppLayout", () => {
  it("renders the primary nav items and outlet content", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayout("/inventory");

    await screen.findByText("alice");
    for (const label of ["Inventory", "Templates", "Topology", "Reservations"]) {
      expect(screen.getByRole("link", { name: label })).toBeInTheDocument();
    }
    expect(screen.getByText("page content")).toBeInTheDocument();
  });

  it("shows the full name in the header (issue #1252)", async () => {
    server.use(
      http.get("/api/auth/me", () => HttpResponse.json(user({ full_name: "Alice Smith" }))),
    );
    renderLayout("/inventory");
    const name = await screen.findByText("Alice Smith");
    expect(name).toHaveAttribute("title", "alice");
    expect(screen.queryByText("alice")).not.toBeInTheDocument();
  });

  it("falls back to the username when the full name is empty (issue #1252)", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ full_name: "" }))));
    renderLayout("/inventory");
    expect(await screen.findByText("alice")).toBeInTheDocument();
  });

  it("shows the injected app version beside the HERD wordmark (issue #846)", () => {
    renderLayout("/inventory");
    expect(screen.getByTestId("app-version-header")).toHaveTextContent(`v${APP_VERSION}`);
  });

  it("does not render the Administration menu for a plain user", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "user" }))));
    renderLayout("/inventory");

    await screen.findByText("alice");
    expect(screen.queryByRole("button", { name: "Administration" })).not.toBeInTheDocument();
  });

  it("renders the Administration menu for an admin user and reveals items on hover", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    renderLayout("/inventory");

    await screen.findByText("alice");
    const adminButton = screen.getByRole("button", { name: "Administration" });
    expect(adminButton).toBeInTheDocument();

    // Dropdown items are not present until the trigger is hovered.
    expect(screen.queryByRole("link", { name: "Users" })).not.toBeInTheDocument();
    fireEvent.mouseEnter(adminButton.parentElement as HTMLElement);
    expect(screen.getByRole("link", { name: "Users" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "LDAP Sync" })).toBeInTheDocument();

    fireEvent.mouseLeave(adminButton.parentElement as HTMLElement);
    expect(screen.queryByRole("link", { name: "Users" })).not.toBeInTheDocument();
  });

  it("highlights each admin dropdown item as active on its own route", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    const adminRoutes = ADMIN_DROPDOWN_ENTRIES;

    for (const [path, label] of adminRoutes) {
      const { unmount } = renderLayout(path);
      await screen.findByText("alice");
      const adminButton = screen.getByRole("button", { name: "Administration" });
      fireEvent.mouseEnter(adminButton.parentElement as HTMLElement);
      const link = screen.getByRole("link", { name: label });
      expect(link.className).toContain("bg-gray-700 text-white");
      // A sibling item on the same dropdown stays inactive (only the
      // hover:bg-gray-700 variant, never the plain active class).
      const otherLabel = adminRoutes.find(([, l]) => l !== label)![1];
      const other = screen.getByRole("link", { name: otherLabel });
      expect(other.className).not.toContain("bg-gray-700 text-white");
      unmount();
    }
  });

  it.each(ADMIN_DROPDOWN_ENTRIES)(
    "clicking the %s dropdown entry (%s) closes the dropdown and navigates to it",
    async (path, label) => {
      server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
      renderLayoutWithLocationProbe("/inventory");

      await screen.findByText("alice");
      const adminButton = screen.getByRole("button", { name: "Administration" });
      fireEvent.mouseEnter(adminButton.parentElement as HTMLElement);
      const entry = screen.getByRole("link", { name: label });
      fireEvent.click(entry);

      // The onClick={() => setAdminOpen(false)} handler on this NavLink
      // closes the dropdown: its own entry (and every sibling entry, since
      // the whole dropdown content unmounts) is gone from the document.
      expect(screen.queryByRole("link", { name: label })).not.toBeInTheDocument();
      // The click also navigated: the router's location moved to this
      // entry's href.
      await waitFor(() =>
        expect(screen.getByTestId("location-probe")).toHaveTextContent(path),
      );
    },
  );

  it("also renders the Administration menu for superadmin (case-sensitive isAdminRole)", async () => {
    server.use(
      http.get("/api/auth/me", () => HttpResponse.json(user({ role: "superadmin" }))),
    );
    renderLayout("/inventory");

    await screen.findByText("alice");
    expect(screen.getByRole("button", { name: "Administration" })).toBeInTheDocument();
  });

  it("marks the Reservations nav link active for a nested reservations path", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayout("/reservations/res-1");

    await screen.findByText("alice");
    const reservationsLink = screen.getByRole("link", { name: "Reservations" });
    expect(reservationsLink.className).toContain("bg-gray-700");
  });

  it("does not mark Inventory active while on a reservations sub-path", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayout("/reservations/res-1");

    await screen.findByText("alice");
    const inventoryLink = screen.getByRole("link", { name: "Inventory" });
    expect(inventoryLink.className).not.toContain("bg-gray-700");
  });

  it("logs out, clears preferences, and navigates to /login", async () => {
    // resetOnSignOut owns the preferences clear on every sign-out edge, and the
    // app wires it once at startup; without it here the clear is never observed.
    const client = createQueryClient({
      defaultOptions: { queries: { retry: false, refetchInterval: false } },
    });
    const stopReset = resetOnSignOut(client);
    server.use(
      http.get("/api/auth/me", () => HttpResponse.json(user())),
      http.post("/api/auth/logout", () => new HttpResponse(null, { status: 204 })),
    );
    render(
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/inventory"]}>
          <Routes>
            <Route element={<AppLayout />}>
              <Route path="*" element={<div>page content</div>} />
            </Route>
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    );

    await screen.findByText("alice");
    fireEvent.click(screen.getByRole("button", { name: "Logout" }));

    await waitFor(() => expect(screen.getByText("page content")).toBeInTheDocument());
    // Logout clears auth (mirrors real navigation to /login, verified by
    // isAuthenticated flipping so a re-render would blank currentUser).
    await waitFor(() => expect(useAuthStore.getState().isAuthenticated).toBe(false));
    expect(usePreferencesStore.getState().loaded).toBe(false);
    stopReset();
  });

  // Issue #2274: who is signed in is known from the access token, so `/auth/me` is not
  // waited for, whatever becomes of it, and another account's token reads anew.
  const ME: [string, () => Response | Promise<Response>][] = [
    ["answers", () => HttpResponse.json(user())],
    ["fails", () => HttpResponse.json({ detail: "auth is down" }, { status: 503 })],
    ["never answers", () => new Promise(() => {})],
  ];
  it.each(ME)("reads the preferences of each account signed in, once, when /auth/me %s", async (_how, me) => {
    const readers: (string | null)[] = [];
    server.use(
      http.get("/api/auth/me", me),
      http.get("/api/user-profile/preferences", ({ request }) => {
        readers.push(sentBy(request));
        return HttpResponse.json({ saved_filters: {}, page_sizes: {}, extras: {} });
      }),
    );
    const client = createQueryClient({ defaultOptions: { queries: { retry: false } } });
    const stopReset = resetOnSignOut(client);
    const loaded = () => waitFor(() => expect(usePreferencesStore.getState().loaded).toBe(true));
    usePreferencesStore.getState().clear();
    signIn(ALICE, "RA");
    renderLayout("/inventory", client);
    await loaded();
    // New tokens of the same account, then another account with no moment of nobody.
    signIn(ALICE_NEXT, "RA2");
    await flushPending();
    expect(readers).toEqual(["alice"]);
    signIn(CAROL, "RC");
    await loaded();
    expect(readers).toEqual(["alice", "carol"]);

    // A token whose account cannot be read is no other token's account.
    signIn("unreadable-1", "R1");
    await loaded();
    signIn("unreadable-2", "R2");
    await loaded();
    expect(readers).toHaveLength(4);

    act(() => useAuthStore.getState().clearAuth());
    await flushPending();
    expect(readers).toHaveLength(4);
    stopReset();
    startSignedOut();
  });

  it("does not read again on new tokens of the same account after a failed read", async () => {
    // A read answered 401 renews the tokens: asking again for each would never end.
    let reads = 0;
    server.use(
      http.get("/api/auth/me", () => HttpResponse.json(user())),
      http.get("/api/user-profile/preferences", () => {
        reads += 1;
        return HttpResponse.json({ detail: "down" }, { status: 503 });
      }),
    );
    usePreferencesStore.getState().clear();
    signIn(ALICE, "RA");
    renderLayout("/inventory");
    await screen.findByRole("alert");
    signIn(ALICE_NEXT, "RA2");
    await flushPending();
    expect(reads).toBe(1);
    startSignedOut();
  });

  it("disables the Logout button while the logout request is pending", async () => {
    server.use(
      http.get("/api/auth/me", () => HttpResponse.json(user())),
      http.post(
        "/api/auth/logout",
        () => new Promise(() => {}), // never resolves, keeps mutation pending
      ),
    );
    renderLayout("/inventory");

    await screen.findByText("alice");
    const logoutButton = screen.getByRole("button", { name: "Logout" });
    fireEvent.click(logoutButton);

    await waitFor(() => expect(logoutButton).toBeDisabled());
  });

  it("renders the notification bell for an authenticated user", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayout("/inventory");

    await screen.findByText("alice");
    // NotificationBell renders its own bell button once authenticated.
    expect(screen.getByRole("button", { name: /notifications/i })).toBeInTheDocument();
  });

  it("does not render a username when no user has loaded yet", () => {
    // No /auth/me handler registered: useCurrentUser stays in a pending
    // state, so `user` is undefined and the username span never renders.
    renderLayout("/inventory");
    expect(screen.queryByText("alice")).not.toBeInTheDocument();
  });

  it("renders a Settings link and a help link to the published manual", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayout("/inventory");

    await screen.findByText("alice");
    expect(screen.getByRole("link", { name: "Settings" })).toHaveAttribute("href", "/settings");
    const help = screen.getByRole("link", { name: "Help" });
    // The literal on purpose (issue #960): the help icon must open the published
    // manual, not a raw markdown file on GitHub.
    expect(help).toHaveAttribute("href", "https://vendrabuck.github.io/HERD/manual/");
    expect(help).toHaveAttribute("rel", "noopener noreferrer");
    expect(help).toHaveAttribute("target", "_blank");
  });

  it("closes the admin dropdown after clicking an admin item", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    renderLayout("/inventory");

    await screen.findByText("alice");
    const adminButton = screen.getByRole("button", { name: "Administration" });
    fireEvent.mouseEnter(adminButton.parentElement as HTMLElement);
    const usersLink = screen.getByRole("link", { name: "Users" });
    fireEvent.click(usersLink);
    // The click handler closes the dropdown synchronously.
    expect(screen.queryByRole("link", { name: "Users" })).not.toBeInTheDocument();
  });
});

function renderLayoutInDataRouter(initialEntry = "/inventory") {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  const router = createMemoryRouter(
    [{ element: <AppLayout />, children: [{ path: "*", element: <LocationProbe /> }] }],
    { initialEntries: [initialEntry] },
  );
  const utils = render(
    <QueryClientProvider client={client}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return { ...utils, router };
}

describe("AppLayout Administration disclosure, keyboard (issue #1317)", () => {
  async function adminButton() {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    const utils = renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    // The one link that waits for the AI status (AI-PLAN-18).
    await screen.findByText("Create with AI");
    return { ...utils, button: screen.getByRole("button", { name: "Administration" }) };
  }

  it("is a disclosure button: collapsed, controlling a hidden list of every ADMIN_NAV link", async () => {
    const { button } = await adminButton();
    expect(button).toHaveAttribute("aria-expanded", "false");
    // A disclosure, not an ARIA menu: no menu role and no aria-haspopup.
    expect(button).not.toHaveAttribute("aria-haspopup");
    expect(screen.queryByRole("menu")).toBe(null);
    const panel = document.getElementById(button.getAttribute("aria-controls") ?? "");
    expect(panel).not.toBe(null);
    expect(panel).not.toBeVisible();
    // The panel's links come from ADMIN_NAV, in order.
    const hrefs = [...(panel as HTMLElement).querySelectorAll("a")].map((a) => a.getAttribute("href"));
    expect(hrefs).toEqual(ADMIN_NAV.map((item) => item.to));
  });

  it("Tab focuses the button, Enter opens it, Tab walks its links, Escape closes and restores focus", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();

    while (document.activeElement !== button) await kb.tab();
    await kb.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("link", { name: "Add Device" })).toBeVisible();

    // The next Tab stops are the links themselves, in ADMIN_NAV order.
    for (const item of ADMIN_NAV.slice(0, 3)) {
      await kb.tab();
      expect(document.activeElement).toBe(screen.getByRole("link", { name: item.label }));
    }

    await kb.keyboard("{Escape}");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByRole("link", { name: "Add Device" })).toBe(null);
    expect(document.activeElement).toBe(button);
  });

  it("Space toggles it open and closed", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    button.focus();
    await kb.keyboard(" ");
    expect(button).toHaveAttribute("aria-expanded", "true");
    await kb.keyboard(" ");
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("Enter on a link navigates to it and closes the panel", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    button.focus();
    await kb.keyboard("{Enter}");
    const target = screen.getByRole("link", { name: "User Groups" });
    for (let tabs = 0; tabs < ADMIN_NAV.length && document.activeElement !== target; tabs++) await kb.tab();
    expect(document.activeElement).toBe(target);
    await kb.keyboard("{Enter}");
    await waitFor(() =>
      expect(screen.getByTestId("location-probe")).toHaveTextContent("/admin/groups"),
    );
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("closes on a route change made elsewhere", async () => {
    const { button, router } = await adminButton();
    const kb = userEvent.setup();
    button.focus();
    await kb.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");

    await act(async () => {
      await router.navigate("/topology");
    });

    expect(screen.getByTestId("location-probe")).toHaveTextContent("/topology");
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("closes on a click outside it", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    await kb.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    await kb.click(screen.getByTestId("location-probe"));
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("closes on a pointerdown outside it that moves no focus", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    button.focus();
    await kb.keyboard("{Enter}");
    expect(button).toHaveAttribute("aria-expanded", "true");
    // The HERD wordmark is not focusable, so no blur can close the panel; only
    // the outside-pointerdown listener can.
    fireEvent.pointerDown(screen.getByText("HERD"));
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(document.activeElement).toBe(button);
  });

  it("a pointerdown inside it does not close it", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    button.focus();
    await kb.keyboard("{Enter}");
    fireEvent.pointerDown(screen.getByRole("link", { name: "Drivers" }));
    expect(button).toHaveAttribute("aria-expanded", "true");
  });

  it("stays open with focus kept when the mouse leaves while a link inside holds focus", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    const wrapper = button.parentElement as HTMLElement;
    fireEvent.mouseEnter(wrapper);
    expect(button).toHaveAttribute("aria-expanded", "true");
    button.focus();
    await kb.tab();
    const link = screen.getByRole("link", { name: ADMIN_NAV[0].label });
    expect(document.activeElement).toBe(link);

    fireEvent.mouseLeave(wrapper);

    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(link).toBeVisible();
    expect(document.activeElement).toBe(link);
    // Pinned now: Escape still closes it and returns focus to the button.
    await kb.keyboard("{Escape}");
    expect(button).toHaveAttribute("aria-expanded", "false");
    expect(document.activeElement).toBe(button);
  });

  it("closes when keyboard focus leaves it", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    button.focus();
    await kb.keyboard("{Enter}");
    // Shift+Tab from the button moves focus to the main nav, outside the disclosure.
    await kb.tab({ shift: true });
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "Reporting" }));
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("a click while hover-opened keeps it open (the e2e helper hovers, then clicks)", async () => {
    const { button } = await adminButton();
    const kb = userEvent.setup();
    // userEvent.click moves the pointer onto the button first, which fires
    // mouseenter on the wrapper and opens it by hover.
    await kb.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    // Pinned by the click: leaving with the mouse no longer closes it.
    fireEvent.mouseLeave(button.parentElement as HTMLElement);
    expect(button).toHaveAttribute("aria-expanded", "true");
    // A second click closes it.
    await kb.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("hover alone opens it and mouse leave closes it, with aria-expanded tracking both", async () => {
    const { button } = await adminButton();
    fireEvent.mouseEnter(button.parentElement as HTMLElement);
    expect(button).toHaveAttribute("aria-expanded", "true");
    fireEvent.mouseLeave(button.parentElement as HTMLElement);
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("is absent for a plain user, and no admin link is in the document", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "user" }))));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    expect(screen.queryByRole("button", { name: "Administration" })).toBe(null);
    for (const item of ADMIN_NAV) {
      expect(document.querySelector(`a[href="${item.to}"]`), item.to).toBe(null);
    }
  });
});

describe("AppLayout: a link that needs a feature (AI-PLAN-18, issue #2592)", () => {
  const link = () => document.querySelector('a[href="/admin/create-with-ai"]');
  async function asRole(role: User["role"], status: () => Response) {
    const asked: string[] = [];
    server.use(
      http.get("/api/auth/me", () => HttpResponse.json(user({ role }))),
      http.get("/api/ai/status", () => {
        asked.push("status");
        return status();
      }),
    );
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    return asked;
  }

  it.each([
    ["the feature is off", { enabled: true, admin_assistant: false }],
    ["the answer has no such key", { enabled: true }],
  ])("Create with AI is not in the menu while %s", async (_why, answer) => {
    const asked = await asRole("admin", () => HttpResponse.json(answer));
    await waitFor(() => expect(asked).toEqual(["status"]));
    await flushPending();
    expect(link()).toBe(null);
    expect(document.querySelector('a[href="/admin/add-device"]')).not.toBe(null);
  });

  it("a status that could not be read is said in the menu, and Retry brings the link", async () => {
    let works = false;
    await asRole("superadmin", () =>
      works
        ? HttpResponse.json({ enabled: false, admin_assistant: true })
        : HttpResponse.json({ detail: "restarting" }, { status: 503 }),
    );
    await userEvent.click(screen.getByRole("button", { name: "Administration" }));
    expect(await screen.findByText(/Could not load the AI status\. restarting/)).toBeVisible();
    expect(link()).toBe(null);
    works = true;
    await userEvent.click(screen.getByRole("button", { name: "Retry loading the AI status" }));
    expect(await screen.findByRole("link", { name: "Create with AI" })).toBeVisible();
    expect(screen.queryByText(/Could not load the AI status/)).toBe(null);
  });

  it("a plain user has no such link and the status is not asked for them", async () => {
    const asked = await asRole("user", () => HttpResponse.json({ enabled: true, admin_assistant: true }));
    await flushPending();
    expect(asked).toEqual([]);
    expect(link()).toBe(null);
  });
});

describe("AppLayout landmarks and titles (issue #1317)", () => {
  it("wraps the routed content in a main landmark that the skip link focuses", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    const main = screen.getByRole("main");
    expect(main).toContainElement(screen.getByTestId("location-probe"));
    expect(screen.getAllByRole("main")).toHaveLength(1);

    const kb = userEvent.setup();
    await kb.tab();
    const skip = screen.getByRole("link", { name: "Skip to main content" });
    // The skip link is the first Tab stop on the page.
    expect(document.activeElement).toBe(skip);
    expect(skip).toHaveAttribute("href", `#${main.id}`);
    await kb.keyboard("{Enter}");
    expect(document.activeElement).toBe(main);
  });

  it("names the primary navigation", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user())));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
  });

  it("sets document.title per route and restores the original title on unmount", async () => {
    document.title = "HERD original";
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    const { router, unmount } = renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    expect(document.title).toBe("Inventory - HERD");

    await act(async () => {
      await router.navigate("/topology/abc");
    });
    expect(document.title).toBe("Topology editor - HERD");

    await act(async () => {
      await router.navigate("/admin/ldap-sync");
    });
    expect(document.title).toBe("LDAP Sync - HERD");

    await act(async () => {
      await router.navigate("/no-such-page");
    });
    expect(document.title).toBe("HERD original");

    unmount();
    expect(document.title).toBe("HERD original");
  });
});

// Issue #1402: the main navigation offers Reporting, an AdminGuard page, only to
// a role that guard lets in (isAdminRole), and to no unknown role. Hidden means
// absent from the DOM: no link, no aria-hidden copy, no disabled stand-in.
describe("AppLayout main navigation by role (issue #1402)", () => {
  const PLAIN_LABELS = ["Inventory", "Templates", "Topology", "Reservations"];

  function mainNav() {
    return screen.getByRole("navigation", { name: "Main" });
  }

  // The nav's own links, not the Administration panel's (which sits inside the
  // same nav element, one level down).
  function mainNavLinkLabels() {
    return [...mainNav().querySelectorAll(":scope > a")].map((a) => a.textContent);
  }

  // Neither admin-only header entry (IAM-UI-17): no Reporting link and no
  // Administration menu. Every caller first anchors on the state it is about
  // (the account rendered, the request in flight, or the failed answer
  // handled), since both are already absent before GET /me answers.
  function expectNoAdminOnlyEntries() {
    expect(screen.queryByRole("link", { name: "Reporting" })).toBe(null);
    // Not merely hidden from the accessibility tree: no element links there.
    expect(document.querySelector('a[href="/reporting"]')).toBe(null);
    expect(screen.queryByText("Reporting")).toBe(null);
    expect(screen.queryByRole("button", { name: "Administration" })).toBe(null);
  }

  it.each([
    ["admin", "admin"],
    ["superadmin", "superadmin"],
  ])("shows Reporting last in the main navigation for role %s", async (_d, role) => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role }))));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    expect(mainNavLinkLabels()).toEqual([...PLAIN_LABELS, "Reporting"]);
    expect(screen.getByRole("link", { name: "Reporting" })).toHaveAttribute("href", "/reporting");
  });

  it.each([
    ["user", { role: "user" }],
    ["malformed: wrong case", { role: "Admin" }],
    ["malformed: empty", { role: "" }],
    ["malformed: unrecognized", { role: "auditor" }],
  ])("omits Reporting from the DOM for role %s", async (_d, overrides) => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json({ ...user(), ...overrides })));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    expect(mainNavLinkLabels()).toEqual(PLAIN_LABELS);
    expectNoAdminOnlyEntries();
  });

  it.each([
    ["is not a string", { role: 1 }],
    ["is missing", { role: undefined }],
    ["is there and whose id is not", { id: undefined }],
  ])("an answer whose role %s is an account that could not be read: no admin entry, and it is said", async (_d, overrides) => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json({ ...user(), ...overrides })));
    renderLayoutInDataRouter("/inventory");
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Could not load your account. The server's answer could not be read.",
    );
    expect(mainNavLinkLabels()).toEqual(PLAIN_LABELS);
    expectNoAdminOnlyEntries();
    // No account, not one without rights: AdminGuard sends the second away from its page.
    expect(useAuthStore.getState().user).toBeNull();
  });

  it("omits Reporting while the account is still loading, and shows it once an admin loads", async () => {
    let answer: ((value: Response) => void) | null = null;
    server.use(
      http.get("/api/auth/me", () => new Promise<Response>((resolve) => (answer = resolve))),
    );
    renderLayoutInDataRouter("/inventory");
    // Wait until GET /me is actually in flight, so the assertions below see
    // the loading state rather than a render before the request started.
    await waitFor(() => expect(answer).not.toBe(null));
    // The plain links do not wait for the account.
    expect(mainNavLinkLabels()).toEqual(PLAIN_LABELS);
    expectNoAdminOnlyEntries();

    await act(async () => answer!(HttpResponse.json(user({ role: "admin" }))));
    expect(await screen.findByRole("link", { name: "Reporting" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Administration" })).toBeInTheDocument();
  });

  it("omits Reporting when the account cannot be loaded", async () => {
    let answered = false;
    server.use(
      http.get("/api/auth/me", () => {
        answered = true;
        return new HttpResponse(null, { status: 500 });
      }),
    );
    renderLayoutInDataRouter("/inventory");
    // The plain links and the absences below already hold while GET /me is
    // pending, so anchor on the 500 having been served and handled first.
    await waitFor(() => expect(answered).toBe(true));
    await flushPending();
    expect(mainNavLinkLabels()).toEqual(PLAIN_LABELS);
    expectNoAdminOnlyEntries();
  });

  it("Tab walks a plain user's main navigation without a Reporting stop", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "user" }))));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    const kb = userEvent.setup();
    await kb.tab();
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "Skip to main content" }));
    for (const label of PLAIN_LABELS) {
      await kb.tab();
      expect(document.activeElement).toBe(screen.getByRole("link", { name: label }));
    }
    // No Reporting and no Administration: the next stop is the header's help link.
    await kb.tab();
    expect(document.activeElement).toBe(screen.getByRole("link", { name: "Help" }));
  });

  it("Tab walks an admin's main navigation through Reporting to the Administration button", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    renderLayoutInDataRouter("/inventory");
    await screen.findByText("alice");
    const kb = userEvent.setup();
    await kb.tab();
    for (const label of [...PLAIN_LABELS, "Reporting"]) {
      await kb.tab();
      expect(document.activeElement).toBe(screen.getByRole("link", { name: label }));
    }
    await kb.tab();
    expect(document.activeElement).toBe(screen.getByRole("button", { name: "Administration" }));
  });

  it("marks Reporting as the current page for an admin on /reporting, and only it", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "admin" }))));
    renderLayoutInDataRouter("/reporting");
    await screen.findByText("alice");
    const reporting = screen.getByRole("link", { name: "Reporting" });
    expect(reporting).toHaveAttribute("aria-current", "page");
    expect(reporting.className).toContain("bg-gray-700 text-white");
    const current = [...mainNav().querySelectorAll('[aria-current="page"]')];
    expect(current).toEqual([reporting]);
  });

  it("marks the remaining links normally for a plain user, with no Reporting left to mark", async () => {
    server.use(http.get("/api/auth/me", () => HttpResponse.json(user({ role: "user" }))));
    renderLayoutInDataRouter("/topology");
    await screen.findByText("alice");
    const current = [...mainNav().querySelectorAll('[aria-current="page"]')];
    expect(current).toEqual([screen.getByRole("link", { name: "Topology" })]);
    expectNoAdminOnlyEntries();
  });
});
