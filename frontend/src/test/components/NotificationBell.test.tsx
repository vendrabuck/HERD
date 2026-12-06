import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { describe, it, expect, beforeEach, afterEach } from "vitest";

import { server } from "../mocks/server";
import { NotificationBell } from "@/components/NotificationBell";
import { useAuthStore } from "@/stores/authStore";

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  return (
    <QueryClientProvider client={client}>
      <MemoryRouter>{children}</MemoryRouter>
    </QueryClientProvider>
  );
}

beforeEach(() => {
  useAuthStore.setState({
    accessToken: "t",
    refreshToken: "r",
    user: null,
    isAuthenticated: true,
  });
});

describe("NotificationBell", () => {
  it("returns null when not authenticated", () => {
    useAuthStore.setState({
      accessToken: null,
      refreshToken: null,
      user: null,
      isAuthenticated: false,
    });
    const { container } = render(<NotificationBell />, { wrapper });
    expect(container.firstChild).toBeNull();
  });

  it("shows unread badge when count > 0", async () => {
    server.use(
      http.get("/api/notifications/notifications/unread-count", () =>
        HttpResponse.json({ count: 3 }),
      ),
      http.get("/api/notifications/notifications", () =>
        HttpResponse.json({ items: [], total: 0, unread: 0 }),
      ),
    );

    render(<NotificationBell />, { wrapper });
    const badge = await screen.findByText("3");
    expect(badge).toBeInTheDocument();
  });

  it("opens the panel and lists notifications", async () => {
    server.use(
      http.get("/api/notifications/notifications/unread-count", () =>
        HttpResponse.json({ count: 1 }),
      ),
      http.get("/api/notifications/notifications", () =>
        HttpResponse.json({
          items: [
            {
              id: "11111111-1111-1111-1111-111111111111",
              user_id: "22222222-2222-2222-2222-222222222222",
              event_type: "reservation.created",
              title: "Reservation confirmed",
              body: "Test body",
              data: {},
              read_at: null,
              created_at: new Date().toISOString(),
            },
          ],
          total: 1,
          unread: 1,
        }),
      ),
    );

    render(<NotificationBell />, { wrapper });
    const button = await screen.findByLabelText("Notifications");
    fireEvent.click(button);
    await waitFor(() =>
      expect(screen.getByText("Reservation confirmed")).toBeInTheDocument(),
    );
    expect(screen.getByText("Test body")).toBeInTheDocument();
  });

  it("shows empty state when there are no notifications", async () => {
    server.use(
      http.get("/api/notifications/notifications/unread-count", () =>
        HttpResponse.json({ count: 0 }),
      ),
      http.get("/api/notifications/notifications", () =>
        HttpResponse.json({ items: [], total: 0, unread: 0 }),
      ),
    );

    render(<NotificationBell />, { wrapper });
    fireEvent.click(await screen.findByLabelText("Notifications"));
    await waitFor(() =>
      expect(screen.getByText(/No notifications yet/i)).toBeInTheDocument(),
    );
  });

  describe("item controls (issue #1076)", () => {
    const LIST_URL = "/api/notifications/notifications";
    const UNREAD = {
      id: "11111111-1111-1111-1111-111111111111",
      user_id: "22222222-2222-2222-2222-222222222222",
      event_type: "reservation.created",
      title: "Reservation confirmed",
      body: "Test body",
      data: {},
      read_at: null,
      created_at: new Date().toISOString(),
    };
    const READ = {
      ...UNREAD,
      id: "33333333-3333-3333-3333-333333333333",
      title: "Reservation ended",
      body: "Older body",
      read_at: new Date().toISOString(),
    };

    function serveList(calls: { patched: string[]; deleted: string[] }) {
      server.use(
        http.get(`${LIST_URL}/unread-count`, () => HttpResponse.json({ count: 1 })),
        http.get(LIST_URL, () =>
          HttpResponse.json({ items: [UNREAD, READ], total: 2, unread: 1 }),
        ),
        http.patch(`${LIST_URL}/:id/read`, ({ params }) => {
          calls.patched.push(params.id as string);
          return HttpResponse.json({ ...UNREAD, read_at: new Date().toISOString() });
        }),
        http.delete(`${LIST_URL}/:id`, ({ params }) => {
          calls.deleted.push(params.id as string);
          return new HttpResponse(null, { status: 204 });
        }),
      );
    }

    async function openPanel() {
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByLabelText("Notifications"));
      await screen.findByText("Reservation confirmed");
    }

    function itemFor(title: string): HTMLElement {
      return screen.getByText(title).closest("li") as HTMLElement;
    }

    it("makes no list request while signed out", async () => {
      useAuthStore.setState({
        accessToken: null,
        refreshToken: null,
        user: null,
        isAuthenticated: false,
      });
      let listRequests = 0;
      let countRequests = 0;
      server.use(
        http.get(`${LIST_URL}/unread-count`, () => {
          countRequests += 1;
          return HttpResponse.json({ count: 0 });
        }),
        http.get(LIST_URL, () => {
          listRequests += 1;
          return HttpResponse.json({ items: [], total: 0, unread: 0 });
        }),
      );
      render(<NotificationBell />, { wrapper });
      // Give a query that should not run every chance to fire.
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(listRequests).toBe(0);
      expect(countRequests).toBe(0);
    });

    it("clicking an unread notification marks it read through the API", async () => {
      const calls = { patched: [] as string[], deleted: [] as string[] };
      serveList(calls);
      const user = userEvent.setup();
      await openPanel();
      await user.click(
        within(itemFor("Reservation confirmed")).getByRole("button", {
          name: /Reservation confirmed/,
        }),
      );
      await waitFor(() => expect(calls.patched).toEqual([UNREAD.id]));
      expect(calls.deleted).toEqual([]);
    });

    it("clicking a read notification sends nothing", async () => {
      const calls = { patched: [] as string[], deleted: [] as string[] };
      serveList(calls);
      const user = userEvent.setup();
      await openPanel();
      await user.click(
        within(itemFor("Reservation ended")).getByRole("button", { name: /Reservation ended/ }),
      );
      await new Promise((resolve) => setTimeout(resolve, 50));
      expect(calls.patched).toEqual([]);
    });

    it("Delete removes that notification through the API and does not mark it read", async () => {
      const calls = { patched: [] as string[], deleted: [] as string[] };
      serveList(calls);
      const user = userEvent.setup();
      await openPanel();
      await user.click(
        within(itemFor("Reservation confirmed")).getByRole("button", {
          name: "Delete notification",
        }),
      );
      await waitFor(() => expect(calls.deleted).toEqual([UNREAD.id]));
      expect(calls.patched).toEqual([]);
    });

    it("the item and its Delete are separate keyboard stops with their own names", async () => {
      const calls = { patched: [] as string[], deleted: [] as string[] };
      serveList(calls);
      const user = userEvent.setup();
      await openPanel();
      const item = itemFor("Reservation confirmed");
      const buttons = within(item).getAllByRole("button");
      expect(buttons).toHaveLength(2);
      const [primary, remove] = buttons;
      expect(primary).toHaveAccessibleName(/Reservation confirmed/);
      expect(primary).not.toHaveAccessibleName(/Delete notification/);
      expect(remove).toHaveAccessibleName("Delete notification");
      expect(primary.contains(remove)).toBe(false);

      primary.focus();
      await user.tab();
      expect(remove).toHaveFocus();
      await user.keyboard("{Enter}");
      await waitFor(() => expect(calls.deleted).toEqual([UNREAD.id]));

      primary.focus();
      await user.keyboard("{Enter}");
      await waitFor(() => expect(calls.patched).toEqual([UNREAD.id]));
    });

    it("Mark all read is disabled while nothing is unread", async () => {
      server.use(
        http.get(`${LIST_URL}/unread-count`, () => HttpResponse.json({ count: 0 })),
        http.get(LIST_URL, () => HttpResponse.json({ items: [READ], total: 1, unread: 0 })),
      );
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByLabelText("Notifications"));
      await screen.findByText("Reservation ended");
      expect(screen.getByRole("button", { name: "Mark all read" })).toBeDisabled();
    });

    it("Mark all read is enabled while something is unread", async () => {
      serveList({ patched: [], deleted: [] });
      await openPanel();
      await waitFor(() =>
        expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled(),
      );
    });

    it("never nests a button inside a button", async () => {
      serveList({ patched: [], deleted: [] });
      await openPanel();
      const buttons = screen.getAllByRole("button");
      expect(buttons.length).toBeGreaterThan(3);
      for (const button of buttons) {
        expect(button.parentElement?.closest("button") ?? null).toBeNull();
      }
    });
  });

  describe("action failures (issue #1781)", () => {
    // The bell with its real hooks and the real API client; only the network
    // answers are scripted. The stored notifications live here, so a failure
    // with no usable answer can still have changed them, as the server may.
    const LIST_URL = "/api/notifications/notifications";
    const FIRST = {
      id: "11111111-1111-1111-1111-111111111111",
      user_id: "22222222-2222-2222-2222-222222222222",
      event_type: "reservation.created",
      title: "Reservation confirmed",
      body: "First body",
      data: {},
      read_at: null as string | null,
      created_at: new Date().toISOString(),
    };
    const SECOND = {
      ...FIRST,
      id: "33333333-3333-3333-3333-333333333333",
      title: "Reservation ended",
      body: "Second body",
    };
    const NOT_FOUND = "Notification not found";

    type Answer = () => Response | Promise<Response>;
    let stored: (typeof FIRST)[] = [];
    let listReads = 0;
    let countReads = 0;
    let requests: string[] = [];
    // What the next request of each action gets; the stored list is changed
    // first when `applied` is true.
    let answer: { response: Answer; applied: boolean };

    let unhandled: unknown[] = [];
    const onUnhandled = (reason: unknown) => unhandled.push(reason);

    const markRead = (id: string) => {
      stored = stored.map((n) => (n.id === id ? { ...n, read_at: new Date().toISOString() } : n));
    };
    const ok = (): Response => new HttpResponse(null, { status: 204 });

    beforeEach(() => {
      stored = [{ ...FIRST }, { ...SECOND }];
      listReads = 0;
      countReads = 0;
      requests = [];
      answer = { response: ok, applied: true };
      unhandled = [];
      process.on("unhandledRejection", onUnhandled);
      server.use(
        http.get(`${LIST_URL}/unread-count`, () => {
          countReads += 1;
          return HttpResponse.json({ count: stored.filter((n) => !n.read_at).length });
        }),
        http.get(LIST_URL, () => {
          listReads += 1;
          const unread = stored.filter((n) => !n.read_at).length;
          return HttpResponse.json({ items: stored, total: stored.length, unread });
        }),
        http.patch(`${LIST_URL}/:id/read`, async ({ params }) => {
          requests.push(`read ${String(params.id)}`);
          const { response, applied } = answer;
          if (applied) markRead(String(params.id));
          return response();
        }),
        http.post(`${LIST_URL}/read-all`, async () => {
          requests.push("read-all");
          const { response, applied } = answer;
          if (applied) stored.forEach((n) => markRead(n.id));
          return response();
        }),
        http.delete(`${LIST_URL}/:id`, async ({ params }) => {
          requests.push(`delete ${String(params.id)}`);
          const { response, applied } = answer;
          if (applied) stored = stored.filter((n) => n.id !== String(params.id));
          return response();
        }),
      );
    });

    afterEach(() => {
      process.off("unhandledRejection", onUnhandled);
    });

    async function openBell() {
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByLabelText("Notifications"));
      await screen.findByText("Reservation confirmed");
      // Settled: the badge shows the stored count and the open's own list read is in.
      await screen.findByText("2");
      await waitFor(() => expect(listReads).toBe(2));
    }

    function rowOf(title: string): HTMLElement {
      return screen.getByText(title).closest("li") as HTMLElement;
    }

    const actions = {
      delete: {
        click: () =>
          fireEvent.click(
            within(rowOf("Reservation confirmed")).getByRole("button", { name: "Delete notification" }),
          ),
        request: `delete ${FIRST.id}`,
        fallback: "Failed to delete notification",
        lost: "No usable answer came back, so the notification may have been deleted. Check the list before trying again.",
        // What the bell shows once the action took effect: the row gone, one unread left.
        applied: async () => {
          await waitFor(() => expect(screen.queryByText("Reservation confirmed")).not.toBeInTheDocument());
          expect(screen.getByText("1")).toBeInTheDocument();
        },
        notApplied: () => {
          expect(screen.getByText("Reservation confirmed")).toBeInTheDocument();
          expect(screen.getByText("2")).toBeInTheDocument();
        },
      },
      "mark read": {
        click: () =>
          fireEvent.click(
            within(rowOf("Reservation confirmed")).getByRole("button", { name: /Reservation confirmed/ }),
          ),
        request: `read ${FIRST.id}`,
        fallback: "Failed to mark the notification read",
        lost: "No usable answer came back, so the notification may have been marked read. Check the list before trying again.",
        applied: async () => {
          await waitFor(() => expect(screen.getByText("1")).toBeInTheDocument());
          expect(rowOf("Reservation confirmed")).toHaveClass("bg-white");
        },
        notApplied: () => {
          expect(screen.getByText("2")).toBeInTheDocument();
          expect(rowOf("Reservation confirmed")).toHaveClass("bg-blue-50");
        },
      },
      "mark all read": {
        click: () => fireEvent.click(screen.getByRole("button", { name: "Mark all read" })),
        request: "read-all",
        fallback: "Failed to mark all notifications read",
        lost: "No usable answer came back, so the notifications may have been marked read. Check the list before trying again.",
        applied: async () => {
          await waitFor(() => expect(screen.queryByText("2")).not.toBeInTheDocument());
          expect(screen.getByRole("button", { name: "Mark all read" })).toBeDisabled();
        },
        notApplied: () => {
          expect(screen.getByText("2")).toBeInTheDocument();
          expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled();
        },
      },
    } as const;
    type ActionName = keyof typeof actions;
    const ACTION_NAMES = Object.keys(actions) as ActionName[];

    /** One task turn, then no rejection may have been left unhandled. */
    async function noUnhandledRejection() {
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 0));
      });
      expect(unhandled).toEqual([]);
    }

    const refusals: Array<[string, Answer, (a: (typeof actions)[ActionName]) => string]> = [
      ["a 404 with the server's text", () => HttpResponse.json({ detail: NOT_FOUND }, { status: 404 }), () => NOT_FOUND],
      ["a 403 with no text", () => new HttpResponse(null, { status: 403 }), (a) => a.fallback],
      ["a gateway 503", () => new HttpResponse("Service Unavailable", { status: 503 }), (a) => a.fallback],
    ];
    const lostAnswers: Array<[string, Answer]> = [
      ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 })],
      ["a gateway 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
      ["a gateway 504", () => new HttpResponse("Gateway Timeout", { status: 504 })],
      ["a network error", () => HttpResponse.error()],
      [
        "an unreadable 2xx",
        () => new HttpResponse("<!doctype html><title>x</title>", { status: 200, headers: { "Content-Type": "text/html" } }),
      ],
    ];

    // Every action with every answer of each kind.
    const refusalCases = ACTION_NAMES.flatMap((name) =>
      refusals.map(([label, response, text]) => [name, label, response, text] as const),
    );
    const lostAnswerCases = ACTION_NAMES.flatMap((name) =>
      lostAnswers.map(([label, response]) => [name, label, response] as const),
    );

    it.each(refusalCases)(
      "%s refused with %s says so in the open bell, reads the list and the count again, and keeps what is stored",
      async (name, _label, response, text) => {
        const action = actions[name];
        answer = { response, applied: false };
        await openBell();
        const [lists, counts] = [listReads, countReads];
        action.click();
        const alert = await screen.findByRole("alert");
        expect(alert).toHaveTextContent(text(action));
        expect(alert.textContent).toBe(text(action));
        await waitFor(() => expect(listReads).toBe(lists + 1));
        await waitFor(() => expect(countReads).toBe(counts + 1));
        expect(requests).toEqual([action.request]);
        action.notApplied();
        expect(screen.getByRole("alert")).toHaveTextContent(text(action));
        await noUnhandledRejection();
      },
    );

    it.each(lostAnswerCases)(
      "%s with no usable answer (%s) says it may have happened and shows what is stored after it",
      async (name, _label, response) => {
        const action = actions[name];
        // It took effect after all: the list and the count read again show it.
        answer = { response, applied: true };
        await openBell();
        const [lists, counts] = [listReads, countReads];
        action.click();
        expect((await screen.findByRole("alert")).textContent).toBe(action.lost);
        await waitFor(() => expect(listReads).toBe(lists + 1));
        await waitFor(() => expect(countReads).toBe(counts + 1));
        await action.applied();
        expect(screen.getByRole("alert").textContent).toBe(action.lost);
        await noUnhandledRejection();
      },
    );

    it.each(ACTION_NAMES)("%s the server takes shows no error and reads the list and the count again", async (name) => {
      const action = actions[name];
      await openBell();
      const [lists, counts] = [listReads, countReads];
      action.click();
      await waitFor(() => expect(listReads).toBe(lists + 1));
      await waitFor(() => expect(countReads).toBe(counts + 1));
      await action.applied();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("the next action clears the shown failure, and its own failure replaces it", async () => {
      answer = { response: () => HttpResponse.json({ detail: NOT_FOUND }, { status: 404 }), applied: false };
      await openBell();
      actions.delete.click();
      expect((await screen.findByRole("alert")).textContent).toBe(NOT_FOUND);

      // A failing Mark all read: the delete's text is gone the moment it starts.
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      answer = {
        response: async () => {
          await held;
          return new HttpResponse(null, { status: 500 });
        },
        applied: false,
      };
      actions["mark all read"].click();
      await waitFor(() => expect(requests).toEqual([actions.delete.request, "read-all"]));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await act(async () => {
        release();
      });
      expect((await screen.findByRole("alert")).textContent).toBe(actions["mark all read"].lost);

      // A mark read the server takes clears it and leaves none.
      answer = { response: ok, applied: true };
      actions["mark read"].click();
      await actions["mark read"].applied();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("closing the bell clears the failure, and one that lands while it is closed shows when it opens", async () => {
      answer = { response: () => HttpResponse.json({ detail: NOT_FOUND }, { status: 404 }), applied: false };
      await openBell();
      // Each way the panel closes: the bell button, a click outside, Settings.
      const closes: Array<[string, () => void]> = [
        ["the bell button", () => fireEvent.click(screen.getByLabelText("Notifications"))],
        ["a click outside", () => fireEvent.mouseDown(document.body)],
        ["Settings", () => fireEvent.click(screen.getByRole("button", { name: "Settings" }))],
      ];
      for (const [how, close] of closes) {
        const before = requests.length;
        actions.delete.click();
        await waitFor(() => expect(requests).toHaveLength(before + 1));
        expect((await screen.findByRole("alert")).textContent, how).toBe(NOT_FOUND);
        close();
        expect(screen.queryByText("Reservation confirmed"), how).not.toBeInTheDocument();
        fireEvent.click(screen.getByLabelText("Notifications"));
        await screen.findByText("Reservation confirmed");
        expect(screen.queryByRole("alert"), how).not.toBeInTheDocument();
      }

      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      answer = {
        response: async () => {
          await held;
          return new HttpResponse(null, { status: 403 });
        },
        applied: false,
      };
      actions.delete.click();
      await waitFor(() => expect(requests).toHaveLength(4));
      // Closed by a click outside it, as a user leaves a popover.
      fireEvent.mouseDown(document.body);
      expect(screen.queryByText("Reservation confirmed")).not.toBeInTheDocument();
      await act(async () => {
        release();
      });
      fireEvent.click(screen.getByLabelText("Notifications"));
      expect((await screen.findByRole("alert")).textContent).toBe(actions.delete.fallback);
      await noUnhandledRejection();
    });

    it("an earlier action's failure is shown even when a later action started before it failed", async () => {
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      answer = {
        response: async () => {
          await held;
          return new HttpResponse(null, { status: 500 });
        },
        applied: false,
      };
      await openBell();
      actions.delete.click();
      await waitFor(() => expect(requests).toEqual([actions.delete.request]));
      // A second delete on the same hook, answered at once.
      answer = { response: ok, applied: true };
      fireEvent.click(
        within(rowOf("Reservation ended")).getByRole("button", { name: "Delete notification" }),
      );
      await waitFor(() => expect(screen.queryByText("Reservation ended")).not.toBeInTheDocument());
      await act(async () => {
        release();
      });
      expect((await screen.findByRole("alert")).textContent).toBe(actions.delete.lost);
      await noUnhandledRejection();
    });
  });
});
