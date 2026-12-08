import { http, HttpResponse } from "msw";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import type { ReactNode } from "react";
import { describe, it, expect } from "vitest";

import { server } from "../mocks/server";
import { loadFailureDetail } from "@/lib/errors";
import {
  fetchUnreadCount,
  useNotifications,
  useNotificationPreferences,
  useUnreadCount,
} from "@/api/notifications";

function wrapper({ children }: { children: ReactNode }) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false, refetchInterval: false } },
  });
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}

describe("notifications api hooks", () => {
  it("useUnreadCount returns the count", async () => {
    server.use(
      http.get("/api/notifications/notifications/unread-count", () =>
        HttpResponse.json({ count: 7 }),
      ),
    );

    const { result } = renderHook(() => useUnreadCount(true, 0), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toBe(7);
  });

  // The service answers a SQL count: every non-negative safe integer, up to the largest.
  it.each([0, 7, Number.MAX_SAFE_INTEGER])("fetchUnreadCount answers a count of %i as that count", async (count) => {
    server.use(
      http.get("/api/notifications/notifications/unread-count", () => HttpResponse.json({ count })),
    );
    await expect(fetchUnreadCount()).resolves.toBe(count);
  });

  // Issue #1800: an answer without a usable count is a failed read, never zero.
  // Bodies are raw JSON text, so 1e999 reaches the client as written (it
  // parses to Infinity) and 2 ** 53 as the first integer past the safe range.
  it.each([
    ["an empty object", "{}"],
    ["a count that is text", '{"count": "3"}'],
    ["a null count", '{"count": null}'],
    ["a boolean count", '{"count": true}'],
    ["a negative count", '{"count": -3}'],
    ["a fractional count", '{"count": 2.5}'],
    ["a count that parses to Infinity", '{"count": 1e999}'],
    ["a count one past Number.MAX_SAFE_INTEGER", `{"count": ${String(Number.MAX_SAFE_INTEGER + 1)}}`],
    ["a list", "[3]"],
    ["null", "null"],
  ])("fetchUnreadCount rejects %s as an answer without a usable count", async (_label, body) => {
    server.use(
      http.get(
        "/api/notifications/notifications/unread-count",
        () => new HttpResponse(body, { headers: { "Content-Type": "application/json" } }),
      ),
    );
    const err = await fetchUnreadCount().then(
      () => null,
      (e: unknown) => e,
    );
    expect(err).toBeInstanceOf(TypeError);
    expect((err as Error).message).toBe(
      "an unread-count answer has no count that is a whole number of zero or more",
    );
    expect(loadFailureDetail(err)).toBe("The server's answer could not be read.");
  });

  it("useUnreadCount is disabled when not authenticated", () => {
    const { result } = renderHook(() => useUnreadCount(false, 0), { wrapper });
    expect(result.current.fetchStatus).toBe("idle");
  });

  it("useNotifications returns the items list", async () => {
    const payload = {
      items: [
        {
          id: "11111111-1111-1111-1111-111111111111",
          user_id: "22222222-2222-2222-2222-222222222222",
          event_type: "reservation.created",
          title: "Reservation confirmed",
          body: "body",
          data: {},
          read_at: null,
          created_at: "2026-04-20T00:00:00+00:00",
        },
      ],
      total: 1,
      unread: 1,
    };
    server.use(
      http.get("/api/notifications/notifications", () => HttpResponse.json(payload)),
    );

    const { result } = renderHook(() => useNotifications({ limit: 20 }), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.items).toHaveLength(1);
    expect(result.current.data?.unread).toBe(1);
  });

  it("useNotificationPreferences returns the prefs shape", async () => {
    const payload = {
      channels: { in_app: true },
      events: { "reservation.created": true, "reservation.completed": false },
    };
    server.use(
      http.get("/api/notifications/notifications/preferences", () =>
        HttpResponse.json(payload),
      ),
    );

    const { result } = renderHook(() => useNotificationPreferences(), { wrapper });
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.events["reservation.completed"]).toBe(false);
  });
});
