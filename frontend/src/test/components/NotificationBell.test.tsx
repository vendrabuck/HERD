import { http, HttpResponse } from "msw";
import { act, render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { MemoryRouter } from "react-router-dom";
import type { ReactNode } from "react";
import { describe, it, expect, beforeEach, afterEach } from "vitest";

import { server } from "../mocks/server";
import { NotificationBell } from "@/components/NotificationBell";
import { useAuthStore } from "@/stores/authStore";
import { queryClient as appQueryClient } from "@/queryClient";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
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

  describe("actions and list reads (issue #1781)", () => {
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
    const UNAVAILABLE = "Notifications, unread count unavailable";

    type Answer = () => Response | Promise<Response>;
    let stored: (typeof FIRST)[] = [];
    let listReads = 0;
    let countReads = 0;
    let requests: string[] = [];
    // What the next request of each action gets; the stored list is changed
    // first when `applied` is true.
    let answer: { response: Answer; applied: boolean };
    // When set, the list or the count read gets this answer instead; a set
    // gate holds every list or count read until it opens.
    let listFailure: Answer | null = null;
    let countAnswer: Answer | null = null;
    let listGate: Promise<void> | null = null;
    let countGate: Promise<void> | null = null;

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
      listFailure = null;
      countAnswer = null;
      listGate = null;
      countGate = null;
      unhandled = [];
      process.on("unhandledRejection", onUnhandled);
      server.use(
        http.get(`${LIST_URL}/unread-count`, async () => {
          countReads += 1;
          if (countGate) await countGate;
          if (countAnswer) return countAnswer();
          return HttpResponse.json({ count: stored.filter((n) => !n.read_at).length });
        }),
        http.get(LIST_URL, async () => {
          listReads += 1;
          if (listGate) await listGate;
          if (listFailure) return listFailure();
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

    /** A gate that holds the list reads from now until the returned open is called. */
    function holdListReads(): () => void {
      let open: () => void = () => {};
      listGate = new Promise<void>((resolve) => {
        open = () => {
          listGate = null;
          resolve();
        };
      });
      return open;
    }

    const listReadFailures: Array<[string, Answer, string]> = [
      ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 }), "The server answered with HTTP 500."],
      ["a network error", () => HttpResponse.error(), "The server did not answer."],
    ];
    const listLoadCases = listReadFailures.flatMap(([label, response, reason]) =>
      [true, false].map((countAnswers) => [label, countAnswers ? "answered" : "failed", response, reason, countAnswers] as const),
    );

    it.each(listLoadCases)(
      "a list read that fails on open (%s, the count read %s) shows the load error with Retry, never the empty text",
      async (_label, _count, response, reason, countAnswers) => {
        listFailure = response;
        if (!countAnswers) countAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
        render(<NotificationBell />, { wrapper });
        fireEvent.click(await screen.findByRole("button", { name: /^Notifications/ }));
        const alert = await screen.findByRole("alert");
        expect(alert).toHaveTextContent(`Could not load notifications. ${reason}`);
        expect(within(alert).getByRole("button", { name: "Retry loading notifications" })).toBeInTheDocument();
        expect(screen.queryByText(/No notifications yet/)).not.toBeInTheDocument();
        expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
        // With no list shown, the count read alone says whether anything is unread.
        await waitFor(() => expect(countReads).toBeGreaterThan(0));
        if (countAnswers) {
          const bell = await screen.findByRole("button", { name: "Notifications" });
          await waitFor(() => expect(bell.textContent).toBe("2"));
          expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled();
        } else {
          // Not read as zero: the bell says the count is unavailable.
          const bell = await screen.findByRole("button", { name: UNAVAILABLE });
          expect(bell.textContent).toBe("?");
          expect(screen.getByRole("button", { name: "Mark all read" })).toBeDisabled();
        }
        await noUnhandledRejection();
      },
    );

    // The unread-count read (issue #1800). The bell's text is the badge or
    // the marker alone (the icon is an SVG with no text), so its textContent
    // is "" with neither, the count with the badge, and "?" with the marker.
    const countReadFailures: Array<[string, Answer]> = [
      ["a 500", () => new HttpResponse("Internal Server Error", { status: 500 })],
      ["a gateway 502", () => new HttpResponse("Bad Gateway", { status: 502 })],
      ["a network error", () => HttpResponse.error()],
      [
        "an unreadable 2xx",
        () => new HttpResponse("<!doctype html><title>x</title>", { status: 200, headers: { "Content-Type": "text/html" } }),
      ],
      ["a body with no count", () => HttpResponse.json({})],
      ["a count that is text", () => HttpResponse.json({ count: "2" })],
      ["a null count", () => HttpResponse.json({ count: null })],
      ["a body that is a list", () => HttpResponse.json([2])],
      ["a body that is null", () => HttpResponse.json(null)],
      // A usable count is a non-negative safe integer (the service answers a SQL count).
      ["a negative count", () => HttpResponse.json({ count: -3 })],
      ["a fractional count", () => HttpResponse.json({ count: 2.5 })],
      [
        "a count that parses to Infinity",
        () => new HttpResponse('{"count": 1e999}', { headers: { "Content-Type": "application/json" } }),
      ],
      ["a count one past Number.MAX_SAFE_INTEGER", () => HttpResponse.json({ count: Number.MAX_SAFE_INTEGER + 1 })],
    ];
    // What the list read on open shows; true when it shows an unread row.
    const listReadShapes: Array<[string, () => void, boolean]> = [
      ["lists an unread row", () => {}, true],
      ["lists only read rows", () => stored.forEach((n) => markRead(n.id)), false],
      // Mixed lists, so "some row" is told apart from "every row", the first, and the last.
      ["lists an unread row then a read row", () => markRead(SECOND.id), true],
      ["lists a read row then an unread row", () => markRead(FIRST.id), true],
      ["fails", () => (listFailure = () => new HttpResponse("Internal Server Error", { status: 500 })), false],
      [
        "answers with no items list",
        () => (listFailure = () => HttpResponse.json({ items: "x", total: 1, unread: 1 })),
        false,
      ],
    ];

    /** Opens the bell and waits until the list read on open has settled. */
    async function openAndSettleList(listShowsRows: boolean) {
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByRole("button", { name: /^Notifications/ }));
      if (listShowsRows) await screen.findByText("Reservation confirmed");
      else await screen.findByText("Could not load notifications.", { exact: false });
    }

    const countFailureCases = countReadFailures.flatMap(([countLabel, response]) =>
      listReadShapes.map(([listLabel, setup, unreadRow]) => [countLabel, listLabel, response, setup, unreadRow] as const),
    );

    it.each(countFailureCases)(
      "a count read that fails before any succeeded (%s), while the list read %s, shows the unavailable marker, never what zero shows",
      async (_countLabel, _listLabel, response, setup, unreadRow) => {
        countAnswer = response;
        setup();
        await openAndSettleList(!listFailure);
        const bell = await screen.findByRole("button", { name: UNAVAILABLE });
        expect(bell.textContent).toBe("?");
        expect(within(bell).getByText("?")).toHaveAttribute("title", "Unread count unavailable");
        expect(within(bell).getByText("?")).toHaveAttribute("aria-hidden", "true");
        expect(screen.queryByRole("button", { name: "Notifications" })).not.toBeInTheDocument();
        // Mark all read is offered only when the list shows an unread row.
        const markAll = screen.getByRole("button", { name: "Mark all read" });
        if (unreadRow) expect(markAll).toBeEnabled();
        else expect(markAll).toBeDisabled();
        await noUnhandledRejection();
      },
    );

    const countAnswerCases = [0, 2].flatMap((count) =>
      listReadShapes.map(([listLabel, setup, unreadRow]) => [count, listLabel, setup, unreadRow] as const),
    );

    it.each(countAnswerCases)(
      "a count read that answers %i, while the list read %s, shows no marker, and Mark all read follows either read",
      async (count, _listLabel, setup, unreadRow) => {
        countAnswer = () => HttpResponse.json({ count });
        setup();
        await openAndSettleList(!listFailure);
        await waitFor(() => expect(countReads).toBeGreaterThan(0));
        const bell = await screen.findByRole("button", { name: "Notifications" });
        await waitFor(() => expect(bell.textContent).toBe(count > 0 ? String(count) : ""));
        expect(screen.queryByRole("button", { name: UNAVAILABLE })).not.toBeInTheDocument();
        const markAll = screen.getByRole("button", { name: "Mark all read" });
        if (count > 0 || unreadRow) expect(markAll).toBeEnabled();
        else expect(markAll).toBeDisabled();
        await noUnhandledRejection();
      },
    );

    it("while the first count read is out, the bell shows no marker and no badge, and Mark all read follows the list", async () => {
      let open: () => void = () => {};
      countGate = new Promise<void>((resolve) => {
        open = () => {
          countGate = null;
          resolve();
        };
      });
      await openAndSettleList(true);
      expect(countReads).toBe(1);
      const bell = screen.getByRole("button", { name: "Notifications" });
      expect(bell.textContent).toBe("");
      expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled();
      await act(async () => {
        open();
      });
      await waitFor(() => expect(bell.textContent).toBe("2"));
      await noUnhandledRejection();
    });

    it.each(countReadFailures)(
      "a count read that fails (%s) after one succeeded keeps the last count and shows no marker",
      async (_label, response) => {
        // A refused mark read changes nothing and reads the count again.
        answer = { response: () => new HttpResponse(null, { status: 403 }), applied: false };
        await openBell();
        const bell = screen.getByRole("button", { name: "Notifications" });
        const counts = countReads;
        countAnswer = response;
        actions["mark read"].click();
        await screen.findByRole("alert");
        await waitFor(() => expect(countReads).toBe(counts + 1));
        // Let the failed read land before reading the bell.
        await noUnhandledRejection();
        expect(bell).toHaveAccessibleName("Notifications");
        expect(bell.textContent).toBe("2");
        expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled();
      },
    );

    it("the marker goes once a count read succeeds, and the bell shows that count", async () => {
      countAnswer = () => HttpResponse.json({});
      await openAndSettleList(true);
      const bell = await screen.findByRole("button", { name: UNAVAILABLE });
      expect(bell.textContent).toBe("?");
      // A mark read the server takes reads the count again, which now answers.
      countAnswer = null;
      actions["mark read"].click();
      await waitFor(() => expect(bell).toHaveAccessibleName("Notifications"));
      expect(bell.textContent).toBe("1");
      await noUnhandledRejection();
    });

    /** Renders the bell on a client this test holds, so it can tell when every read has settled. */
    function renderOnClient(retry: number | boolean = false) {
      const client = createQueryClient({ defaultOptions: { queries: { retry, refetchInterval: false } } });
      const view = render(
        <QueryClientProvider client={client}>
          <MemoryRouter>
            <NotificationBell />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      return { client, view };
    }

    // A list answer whose items hold a row that is not a JSON object is a
    // failed list read (INTEG-UI-2): the bell sits outside every route's error
    // boundary, so a row it cannot read must never reach the panel or the
    // check behind Mark all read, panel closed or open.
    const unusableRows: Array<[string, unknown]> = [
      ["null", null],
      ["a string", "x"],
      ["a number", 7],
      ["a list", []],
    ];
    // The count read beside it: [label, answer, the bell's name, its text, Mark all read enabled].
    const countBeside: Array<[string, Answer, string, string, boolean]> = [
      ["fails", () => new HttpResponse("Internal Server Error", { status: 500 }), UNAVAILABLE, "?", false],
      ["answers 0", () => HttpResponse.json({ count: 0 }), "Notifications", "", false],
      ["answers 2", () => HttpResponse.json({ count: 2 }), "Notifications", "2", true],
    ];
    const unusableRowCases = unusableRows.flatMap(([rowLabel, row]) =>
      countBeside.map(([countLabel, count, name, text, enabled]) => [rowLabel, countLabel, row, count, name, text, enabled] as const),
    );

    it.each(unusableRowCases)(
      "a list answer holding a row that is %s, while the count read %s, is a failed list read: the bell renders with the panel closed, the panel shows the load error, and a later good answer recovers",
      async (_rowLabel, _countLabel, row, count, name, text, markAllEnabled) => {
        countAnswer = count;
        listFailure = () => HttpResponse.json({ items: [row], total: 1, unread: 1 });
        const { client, view } = renderOnClient();
        // Panel closed: both reads on mount land, and the bell is still drawn.
        await waitFor(() => expect(listReads).toBe(1));
        await waitFor(() => expect(countReads).toBe(1));
        await waitFor(() => expect(client.isFetching()).toBe(0));
        await noUnhandledRejection();
        const bell = screen.getByRole("button", { name });
        expect(bell.textContent).toBe(text);
        expect(view.container).toContainElement(bell);
        // Panel open: its own list read gets the same answer, so the load error shows, no rows.
        fireEvent.click(bell);
        const alert = await screen.findByRole("alert");
        expect(alert).toHaveTextContent("Could not load notifications. The server's answer could not be read.");
        expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
        expect(screen.queryByText(/No notifications yet/)).not.toBeInTheDocument();
        await waitFor(() => expect(client.isFetching()).toBe(0));
        const markAll = screen.getByRole("button", { name: "Mark all read" });
        if (markAllEnabled) expect(markAll).toBeEnabled();
        else expect(markAll).toBeDisabled();
        // A Retry that fails outright still shows the full load error, not the
        // refresh notice: rows that could not be read were never shown.
        listFailure = () => new HttpResponse("Internal Server Error", { status: 500 });
        fireEvent.click(within(alert).getByRole("button", { name: "Retry loading notifications" }));
        await waitFor(() =>
          expect(screen.getByRole("alert")).toHaveTextContent(
            "Could not load notifications. The server answered with HTTP 500.",
          ),
        );
        await waitFor(() => expect(client.isFetching()).toBe(0));
        expect(screen.queryByText(/Could not refresh notifications/)).not.toBeInTheDocument();
        expect(screen.queryByRole("listitem")).not.toBeInTheDocument();
        // A later good answer recovers: Retry lists the stored notifications.
        listFailure = null;
        fireEvent.click(screen.getByRole("button", { name: "Retry loading notifications" }));
        await screen.findByText("Reservation confirmed");
        expect(screen.getByText("Reservation ended")).toBeInTheDocument();
        expect(screen.queryByRole("alert")).not.toBeInTheDocument();
        expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled();
        await noUnhandledRejection();
      },
    );

    it("with the app's own retry setting, the marker shows only once the retry of the first count read has also failed", async () => {
      // The production client retries a failed read once (src/queryClient.ts).
      const retry = appQueryClient.getDefaultOptions().queries?.retry;
      expect(retry).toBe(1);
      countAnswer = () => new HttpResponse("Internal Server Error", { status: 500 });
      renderOnClient(retry as number);
      const bell = await screen.findByRole("button", { name: "Notifications" });
      await waitFor(() => expect(countReads).toBe(1));
      // Hold the retry when it comes (TanStack Query waits about a second first).
      let release: () => void = () => {};
      countGate = new Promise<void>((resolve) => {
        release = () => {
          countGate = null;
          resolve();
        };
      });
      // The first read has failed and its retry is pending: no marker, the plain name.
      await waitFor(() => expect(countReads).toBe(2), { timeout: 5000 });
      expect(bell).toHaveAccessibleName("Notifications");
      expect(bell.textContent).toBe("");
      // The retry fails too: now the marker shows.
      await act(async () => {
        release();
      });
      await waitFor(() => expect(bell).toHaveAccessibleName(UNAVAILABLE));
      expect(bell.textContent).toBe("?");
      expect(countReads).toBe(2);
      await noUnhandledRejection();
    });

    it("Retry after a failed list read lists the stored notifications", async () => {
      listFailure = () => new HttpResponse("Internal Server Error", { status: 500 });
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByLabelText("Notifications"));
      const alert = await screen.findByRole("alert");
      const reads = listReads;
      listFailure = null;
      fireEvent.click(within(alert).getByRole("button", { name: "Retry loading notifications" }));
      expect(await screen.findByText("Reservation confirmed")).toBeInTheDocument();
      expect(screen.getByText("Reservation ended")).toBeInTheDocument();
      expect(listReads).toBe(reads + 1);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("an empty list read on open still says No notifications yet., with no load error", async () => {
      stored = [];
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByLabelText("Notifications"));
      expect(await screen.findByText("No notifications yet.")).toBeInTheDocument();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(screen.queryByText(/Could not/)).not.toBeInTheDocument();
    });

    it("shows Loading notifications... while the first list read is out, not the empty text", async () => {
      const open = holdListReads();
      render(<NotificationBell />, { wrapper });
      fireEvent.click(await screen.findByLabelText("Notifications"));
      expect(screen.getByRole("status")).toHaveTextContent("Loading notifications...");
      expect(screen.queryByText(/No notifications yet/)).not.toBeInTheDocument();
      await act(async () => {
        open();
      });
      expect(await screen.findByText("Reservation confirmed")).toBeInTheDocument();
      expect(screen.queryByText("Loading notifications...")).not.toBeInTheDocument();
    });

    it.each(ACTION_NAMES)(
      "%s that fails, followed by a list read that fails, shows both the action's failure and that the list could not be refreshed",
      async (name) => {
        const action = actions[name];
        answer = { response: () => new HttpResponse(null, { status: 500 }), applied: false };
        await openBell();
        listFailure = () => new HttpResponse("Internal Server Error", { status: 500 });
        const lists = listReads;
        action.click();
        expect((await screen.findByRole("alert")).textContent).toBe(action.lost);
        await waitFor(() => expect(listReads).toBe(lists + 1));
        // The rows from the last good read stay, marked as possibly out of date.
        expect(await screen.findByRole("status")).toHaveTextContent(
          "Could not refresh notifications. The server answered with HTTP 500.",
        );
        expect(screen.getByText("Reservation confirmed")).toBeInTheDocument();
        expect(screen.getByRole("alert").textContent).toBe(action.lost);
        await noUnhandledRejection();
      },
    );

    it.each(ACTION_NAMES)(
      "%s that fails shows its failure while the list read after it is still out",
      async (name) => {
        const action = actions[name];
        answer = { response: () => new HttpResponse("Bad Gateway", { status: 502 }), applied: false };
        await openBell();
        const [lists, counts] = [listReads, countReads];
        const open = holdListReads();
        action.click();
        expect((await screen.findByRole("alert")).textContent).toBe(action.lost);
        await waitFor(() => expect(listReads).toBe(lists + 1));
        // The read is still held: the failure is shown and nothing waits on it.
        expect(screen.getByRole("button", { name: "Mark all read" })).toBeEnabled();
        await act(async () => {
          open();
        });
        await waitFor(() => expect(countReads).toBe(counts + 1));
        expect(listReads).toBe(lists + 1);
        expect(screen.getByRole("alert").textContent).toBe(action.lost);
        await noUnhandledRejection();
      },
    );

    /** Answers as the service does: 204 for a stored notification, else a 404 with its text. */
    function serveDeletesAsStored() {
      server.use(
        http.delete(`${LIST_URL}/:id`, async ({ params }) => {
          const id = String(params.id);
          requests.push(`delete ${id}`);
          const held = answer;
          if (held.applied === false) return held.response();
          if (!stored.some((n) => n.id === id)) {
            return HttpResponse.json({ detail: NOT_FOUND }, { status: 404 });
          }
          await held.response();
          stored = stored.filter((n) => n.id !== id);
          return ok();
        }),
      );
    }

    it("a double click on one Delete sends one delete, shows no error, and leaves the other rows usable", async () => {
      serveDeletesAsStored();
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      answer = {
        response: async () => {
          await held;
          return ok();
        },
        applied: true,
      };
      await openBell();
      const remove = within(rowOf("Reservation confirmed")).getByRole("button", { name: "Delete notification" });
      fireEvent.click(remove);
      fireEvent.click(remove);
      await waitFor(() => expect(requests).toEqual([actions.delete.request]));
      expect(remove).toHaveAttribute("aria-disabled", "true");
      const other = within(rowOf("Reservation ended")).getByRole("button", { name: "Delete notification" });
      expect(other).not.toHaveAttribute("aria-disabled");

      // The other row's Delete still works while the first is out.
      answer = { response: ok, applied: true };
      fireEvent.click(other);
      await waitFor(() => expect(screen.queryByText("Reservation ended")).not.toBeInTheDocument());
      // The first, released: its row leaves, and the bell shows no error.
      await act(async () => {
        release();
      });
      await waitFor(() => expect(screen.queryByText("Reservation confirmed")).not.toBeInTheDocument());
      expect(requests).toEqual([actions.delete.request, `delete ${SECOND.id}`]);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("a second click on a Delete the server took, while its row is still drawn, sends nothing and shows no 404", async () => {
      serveDeletesAsStored();
      await openBell();
      const open = holdListReads();
      const remove = within(rowOf("Reservation confirmed")).getByRole("button", { name: "Delete notification" });
      fireEvent.click(remove);
      await waitFor(() => expect(stored.map((n) => n.id)).toEqual([SECOND.id]));
      // The list read after it is held, so the deleted row is still drawn.
      await waitFor(() => expect(listReads).toBe(3));
      expect(screen.getByText("Reservation confirmed")).toBeInTheDocument();
      expect(remove).toHaveAttribute("aria-disabled", "true");
      fireEvent.click(remove);
      await act(async () => {
        open();
      });
      await waitFor(() => expect(screen.queryByText("Reservation confirmed")).not.toBeInTheDocument());
      expect(requests).toEqual([actions.delete.request]);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("a Delete that failed can be clicked again, and the retry is sent", async () => {
      serveDeletesAsStored();
      answer = { response: () => new HttpResponse(null, { status: 500 }), applied: false };
      await openBell();
      const remove = () =>
        within(rowOf("Reservation confirmed")).getByRole("button", { name: "Delete notification" });
      fireEvent.click(remove());
      expect((await screen.findByRole("alert")).textContent).toBe(actions.delete.lost);
      await waitFor(() => expect(remove()).not.toHaveAttribute("aria-disabled"));
      answer = { response: ok, applied: true };
      fireEvent.click(remove());
      await waitFor(() => expect(screen.queryByText("Reservation confirmed")).not.toBeInTheDocument());
      expect(requests).toEqual([actions.delete.request, actions.delete.request]);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("a double click on an unread notification is safe: marking a read one again answers 200", async () => {
      // As the service does: a mark read of a stored notification answers 200
      // with it, read or not; only a missing one is a 404.
      server.use(
        http.patch(`${LIST_URL}/:id/read`, ({ params }) => {
          const id = String(params.id);
          requests.push(`read ${id}`);
          if (!stored.some((n) => n.id === id)) {
            return HttpResponse.json({ detail: NOT_FOUND }, { status: 404 });
          }
          markRead(id);
          return HttpResponse.json(stored.find((n) => n.id === id));
        }),
      );
      await openBell();
      const item = within(rowOf("Reservation confirmed")).getByRole("button", { name: /Reservation confirmed/ });
      fireEvent.click(item);
      fireEvent.click(item);
      await actions["mark read"].applied();
      expect(requests.length).toBeGreaterThanOrEqual(1);
      expect(new Set(requests)).toEqual(new Set([actions["mark read"].request]));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });

    it("a double click on Mark all read sends one request: the button is disabled while it is out", async () => {
      let release: () => void = () => {};
      const held = new Promise<void>((resolve) => {
        release = resolve;
      });
      server.use(
        http.post(`${LIST_URL}/read-all`, async () => {
          requests.push("read-all");
          await held;
          const updated = stored.filter((n) => !n.read_at).length;
          stored.forEach((n) => markRead(n.id));
          return HttpResponse.json({ updated });
        }),
      );
      await openBell();
      const button = screen.getByRole("button", { name: "Mark all read" });
      fireEvent.click(button);
      fireEvent.click(button);
      await waitFor(() => expect(requests).toEqual(["read-all"]));
      expect(button).toBeDisabled();
      fireEvent.click(button);
      await act(async () => {
        release();
      });
      await actions["mark all read"].applied();
      expect(requests).toEqual(["read-all"]);
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      await noUnhandledRejection();
    });
  });
});
