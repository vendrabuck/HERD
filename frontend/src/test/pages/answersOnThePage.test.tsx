import { useState } from "react";
import { http, HttpResponse } from "msw";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { QueryClientProvider, type QueryClient } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { AuthGuard, GuestGuard } from "@/components/guards";
import { AppLayout } from "@/components/layout/AppLayout";
import { createQueryClient } from "@/lib/createQueryClient";
import { Toaster } from "react-hot-toast";
import { resetOnSignOut } from "@/queryClient";
import { SettingsPage } from "@/pages/SettingsPage";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { server } from "../mocks/server";
import {
  ACCOUNT_CHANGES,
  ALICE,
  ALICE_NEXT,
  changeAccount,
  otherTabStores,
  CAROL,
  sentBy,
  signIn,
  startSignedOut,
  tick,
} from "../fixtures/accountChange";

/*
 * What the signed-in person sees when an answer arrives (IAM-UI-2, IAM-UI-15):
 * the header, the Settings forms, the notifications bell, the preferences
 * strip, and the messages, drawn by the real layout, guards, and toaster.
 */

type Prefs = { channels: Record<string, boolean>; events: Record<string, boolean> };
let stored: { profile: Record<string, Record<string, unknown>>; prefs: Record<string, Prefs> };
let writes: { by: string; what: string; body: Record<string, unknown> }[];
let release: () => void;
/** How alice's held save ends. */
let outcome: "saved" | "failed";

function profileOf(who: string) {
  return {
    id: who,
    role: "admin",
    username: who,
    email: `${who}@x`,
    full_name: `${who} name`,
    contact_email: null,
    phone: null,
    is_active: true,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: null,
    ...stored.profile[who],
  };
}

let client: QueryClient;
let stopReset: () => void;

beforeEach(() => {
  stored = {
    profile: { alice: {}, carol: {} },
    prefs: {
      alice: { channels: { in_app: false, email: true }, events: { "reservation.failed": false } },
      carol: { channels: { in_app: true, email: false }, events: {} },
    },
  };
  writes = [];
  outcome = "saved";
  const held = new Promise<void>((resolve) => (release = resolve));
  const save = async (request: Request, what: string, store: (who: string, body: never) => unknown) => {
    const by = sentBy(request);
    const body = (await request.json()) as Record<string, unknown>;
    writes.push({ by, what, body });
    if (by === "alice") await held;
    if (by === "alice" && outcome === "failed") {
      return HttpResponse.json({ detail: "alice's refusal" }, { status: 409 });
    }
    return HttpResponse.json(store(by, body as never) as never);
  };
  server.use(
    http.get("/api/config/status", () => HttpResponse.json({ configured: true })),
    http.get("/api/auth/login-options", () =>
      HttpResponse.json({ auth_method: "local", registration_open: true, password_login: true, sso: null }),
    ),
    http.post("/api/auth/logout", () => new HttpResponse(null, { status: 204 })),
    http.get("/api/auth/me", ({ request }) => HttpResponse.json(profileOf(sentBy(request)))),
    http.patch("/api/auth/me/profile", ({ request }) =>
      save(request, "profile", (who, body) => {
        Object.assign(stored.profile[who], body);
        return profileOf(who);
      }),
    ),
    http.get("/api/user-profile/preferences", ({ request }) =>
      HttpResponse.json({ user_id: sentBy(request), saved_filters: {}, page_sizes: {}, extras: {}, updated_at: "" }),
    ),
    http.get("/api/notifications/notifications/preferences", ({ request }) =>
      HttpResponse.json(stored.prefs[sentBy(request)]),
    ),
    http.put("/api/notifications/notifications/preferences", ({ request }) =>
      save(request, "notifications", (who, body) => (stored.prefs[who] = body)),
    ),
    http.get("/api/notifications/notifications/unread-count", () => HttpResponse.json({ count: 0 })),
    http.get("/api/notifications/notifications", ({ request }) =>
      HttpResponse.json({
        items: [
          { id: "n1", title: `for ${sentBy(request)}`, body: "b", read_at: null, created_at: "2026-01-01T00:00:00Z" },
        ],
        total: 1,
      }),
    ),
  );
  startSignedOut();
  usePreferencesStore.getState().clear();
  client = createQueryClient({ defaultOptions: { queries: { retry: false }, mutations: { retry: false } } });
  stopReset = resetOnSignOut(client);
  signIn(ALICE, "RA");
});

afterEach(() => {
  stopReset();
  localStorage.clear();
});

/** A page with text of its own, and where the tab is. */
function NotesPage() {
  const [text, setText] = useState("");
  const { pathname } = useLocation();
  return (
    <>
      <p>At {pathname}</p>
      <input aria-label="Notes" value={text} onChange={(e) => setText(e.target.value)} />
    </>
  );
}

function renderApp(path: string) {
  render(
    <QueryClientProvider client={client}>
      <Toaster />
      <MemoryRouter initialEntries={[path]}>
        <Routes>
          <Route path="/login" element={<GuestGuard><p>Login page</p></GuestGuard>} />
          <Route element={<AuthGuard><AppLayout /></AuthGuard>}>
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<NotesPage />} />
          </Route>
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const header = () => within(screen.getByRole("banner"));
const openSettings = async () => {
  fireEvent.click(header().getByRole("link", { name: "Settings" }));
  await screen.findByRole("heading", { name: "Settings" });
};

describe.each(Object.keys(ACCOUNT_CHANGES))("a save of the Settings page out during %s", (way) => {
  it.each(["saved", "failed"] as const)(
    "that is %s is not applied, and a later save holds what the form shows",
    { timeout: 20000 },
    async (how) => {
      outcome = how;
      renderApp("/settings");
      await screen.findByRole("heading", { name: "Settings" });
      const name = await screen.findByLabelText(/^name/i);
      expect(name).toHaveValue("alice name");
      fireEvent.change(name, { target: { value: "alice saved" } });
      const saves = () => screen.getAllByRole("button", { name: /^save/i });
      fireEvent.click(saves()[0]);
      fireEvent.click(screen.getByLabelText(/show in-app notifications/i));
      fireEvent.click(saves().at(-1)!);
      await waitFor(() => expect(writes.map((w) => w.what).sort()).toEqual(["notifications", "profile"]));

      await changeAccount(way);
      await waitFor(() => expect(header().getByText("carol name")).toBeInTheDocument());
      await openSettings();
      await waitFor(() => expect(screen.getByLabelText(/^name/i)).toHaveValue("carol name"));
      release();
      await tick(80);

      expect(header().getByText("carol name")).toBeInTheDocument();
      expect(screen.getByLabelText(/^name/i)).toHaveValue("carol name");
      expect(screen.getByLabelText(/show in-app notifications/i)).toBeChecked();
      expect(document.body.textContent).not.toContain("alice");
      expect(screen.queryByText(/saved$|^Failed to|refusal/)).not.toBeInTheDocument();

      fireEvent.click(screen.getByLabelText(/show in-app notifications/i));
      fireEvent.click(saves().at(-1)!);
      await screen.findByText("Preferences saved");
      expect(writes.at(-1)).toEqual({ by: "carol", what: "notifications", body: { channels: { in_app: false }, events: {} } });
    },
  );
});

it("a save is shown when the same account has new tokens by then", async () => {
  renderApp("/settings");
  fireEvent.change(await screen.findByLabelText(/^name/i), { target: { value: "alice saved" } });
  fireEvent.click(screen.getAllByRole("button", { name: /^save/i })[0]);
  await waitFor(() => expect(writes).toHaveLength(1));
  signIn(ALICE_NEXT, "RA2");
  release();
  expect(await screen.findByText("Profile saved")).toBeInTheDocument();
  expect(header().getByText("alice saved")).toBeInTheDocument();
});

describe("the layout's own parts belong to the account", () => {
  it("the page stays, with its text, when the account's profile answers", async () => {
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    server.use(
      http.get("/api/auth/me", async ({ request }) => {
        await held;
        return HttpResponse.json(profileOf(sentBy(request)));
      }),
    );
    renderApp("/notes");
    const input = await screen.findByLabelText("Notes");
    fireEvent.change(input, { target: { value: "typed early" } });
    await act(async () => answer());
    expect(await header().findByText("alice name")).toBeInTheDocument();
    expect(screen.getByLabelText("Notes")).toBe(input);
    expect(input).toHaveValue("typed early");
  });

  it("the page and the open bell stay for new tokens of the same account", async () => {
    renderApp("/notes");
    const input = await screen.findByLabelText("Notes");
    fireEvent.change(input, { target: { value: "typed" } });
    fireEvent.click(screen.getByRole("button", { name: "Notifications" }));
    expect(await screen.findByText("for alice")).toBeInTheDocument();
    signIn(ALICE_NEXT, "RA2");
    expect(screen.getByText("for alice")).toBeInTheDocument();
    expect(screen.getByLabelText("Notes")).toBe(input);
    expect(input).toHaveValue("typed");
  });

  it("the bell starts closed, with no message, for another account", async () => {
    renderApp("/notes");
    fireEvent.click(await screen.findByRole("button", { name: "Notifications" }));
    server.use(
      http.delete("/api/notifications/notifications/n1", () =>
        HttpResponse.json({ detail: "refused" }, { status: 409 }),
      ),
    );
    fireEvent.click(await screen.findByRole("button", { name: "Delete notification" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("refused");
    signIn(CAROL, "RC");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText("for alice")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Notifications" }));
    expect(await screen.findByText("for carol")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("the preferences strip offers Retry at once to another account", async () => {
    let hold = false;
    server.use(
      http.get("/api/user-profile/preferences", async () => {
        if (hold) await new Promise(() => {});
        return HttpResponse.json({ detail: "down" }, { status: 503 });
      }),
    );
    renderApp("/notes");
    const retry = await screen.findByRole("button", { name: /^Retry loading/ });
    hold = true;
    fireEvent.click(retry);
    expect(await screen.findByRole("button", { name: "Retrying..." })).toBeInTheDocument();
    hold = false;
    signIn(CAROL, "RC");
    expect(await screen.findByRole("button", { name: /^Retry loading/ })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retrying..." })).not.toBeInTheDocument();
  });

  it("Logout answered after another tab signed in leaves that account on its page", async () => {
    let answer!: () => void;
    const held = new Promise<void>((resolve) => (answer = resolve));
    let logouts = 0;
    server.use(
      http.post("/api/auth/logout", async () => {
        logouts += 1;
        await held;
        return new HttpResponse(null, { status: 204 });
      }),
    );
    renderApp("/notes");
    fireEvent.click(await screen.findByRole("button", { name: "Logout" }));
    await waitFor(() => expect(logouts).toBe(1));
    otherTabStores(CAROL, "RC");
    await waitFor(() => expect(header().getByText("carol name")).toBeInTheDocument());
    const input = screen.getByLabelText("Notes");
    fireEvent.change(input, { target: { value: "carol's" } });
    answer();
    await tick(50);
    expect(useAuthStore.getState().accessToken).toBe(CAROL);
    expect(localStorage.getItem("access_token")).toBe(CAROL);
    expect(client.getQueryData(["currentUser"])).toMatchObject({ id: "carol" });
    expect(screen.getByLabelText("Notes")).toBe(input);
    expect(input).toHaveValue("carol's");
  });

  it("Logout goes to the login page", async () => {
    renderApp("/notes");
    fireEvent.click(await screen.findByRole("button", { name: "Logout" }));
    expect(await screen.findByText("Login page")).toBeInTheDocument();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });
});
