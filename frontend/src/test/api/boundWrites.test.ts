import { http, HttpResponse } from "msw";
import axios, { isCancel } from "axios";
import { renderHook } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createElement, type ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { boundWrites, LONG_WRITE_LIMIT_MS, MODEL_LIMIT_MS, SETTINGS_SAVE_LIMIT_MS, WRITE_LIMIT_MS } from "@/api/boundWrites";
import { updateUserProfile } from "@/api/admin";
import { updateMyProfile } from "@/api/auth";
import apiClient, { REFRESH_LOCK_NAME } from "@/api/client";
import { updateNotificationPreferences } from "@/api/notifications";
import { useCancelReservation, useCreateReservation, useReleaseReservation, useUpdateReservation } from "@/api/reservations";
import { getPreferences, patchPreferences } from "@/api/userProfile";
import { createQueryClient } from "@/lib/createQueryClient";
import { ALICE, ALICE_NEXT, signIn, startSignedOut } from "../fixtures/accountChange";
import { server } from "../mocks/server";

/*
 * Every write has ended within its limit after it was sent, whatever it waits on: the
 * answer, the token refresh after a 401, or the lock on that refresh (issues #2467 and
 * #2487). A write that was given up is not sent again by a token that comes later.
 */

const never = () => new Promise<never>(() => {});
/** Lets requests, and the promises behind them, go as far as they can without the clock. */
const settle = async () => {
  for (let i = 0; i < 20; i++) await new Promise((resolve) => setImmediate(resolve));
};
const watch = (call: Promise<unknown>) => {
  const end = { state: "out" as "out" | "answered" | "failed", error: undefined as unknown };
  call.then(
    () => (end.state = "answered"),
    (error: unknown) => Object.assign(end, { state: "failed", error }),
  );
  return end;
};

beforeEach(() => {
  startSignedOut();
  signIn(ALICE, "RA");
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
});
afterEach(() => {
  vi.useRealTimers();
  localStorage.clear();
  delete (navigator as unknown as { locks?: unknown }).locks;
});

describe("boundWrites", () => {
  const SENDS = {
    post: (config?: object) => apiClient.post("/thing", { a: 1 }, config),
    put: (config?: object) => apiClient.put("/thing", { a: 1 }, config),
    patch: (config?: object) => apiClient.patch("/thing", { a: 1 }, config),
    delete: (config?: object) => apiClient.delete("/thing", config),
  };
  const METHODS = Object.keys(SENDS) as (keyof typeof SENDS)[];

  it.each(
    METHODS.flatMap((method) => [
      [method, "its own limit", { limitMs: 7_000 }, 7_000] as const,
      [method, "the common limit", undefined, WRITE_LIMIT_MS] as const,
    ]),
  )("a %s with no answer fails at %s and not before, as one that got no answer", async (method, _which, config, ms) => {
    server.use(http.all("/api/thing", never));
    const end = watch(SENDS[method](config));
    await vi.advanceTimersByTimeAsync(ms - 1);
    await settle();
    expect(end.state).toBe("out");
    await vi.advanceTimersByTimeAsync(1);
    await settle();
    expect(end.state).toBe("failed");
    expect(isCancel(end.error)).toBe(true);
    expect((end.error as { response?: unknown }).response).toBeUndefined();
  });

  it.each(METHODS)("a %s answered in time keeps its answer, and leaves no timer", async (method) => {
    server.use(http.all("/api/thing", () => HttpResponse.json({ ok: 1 })));
    const end = watch(SENDS[method]());
    await vi.waitFor(() => expect(end.state).toBe("answered"));
    expect(vi.getTimerCount()).toBe(0);
  });

  it("sends the body and the rest of the config as they were given, and never the limit", async () => {
    const seen: unknown[] = [];
    server.use(
      http.post("/api/thing", async ({ request }) => {
        seen.push([new URL(request.url).search, request.headers.get("X-Kind"), await request.json()]);
        return HttpResponse.json({});
      }),
    );
    await apiClient.post("/thing", { a: 1 }, { params: { dry: true }, headers: { "X-Kind": "k" }, limitMs: 5_000 });
    expect(seen).toEqual([["?dry=true", "k", { a: 1 }]]);
  });

  it("a write sent with no limit waits on", async () => {
    server.use(http.all("/api/thing", never));
    const end = watch(apiClient.put("/thing", {}, { limitMs: null }));
    await vi.advanceTimersByTimeAsync(MODEL_LIMIT_MS * 2);
    expect(end.state).toBe("out");
  });

  it("the caller's own signal still ends it at once", async () => {
    server.use(http.all("/api/thing", never));
    const own = new AbortController();
    const end = watch(apiClient.post("/thing", {}, { signal: own.signal }));
    await settle();
    own.abort();
    await settle();
    expect(end.state).toBe("failed");
  });

  it("bounds the writes of the client it is given and no read", async () => {
    const client = axios.create({ adapter: never });
    boundWrites(client);
    const read = watch(client.get("/x"));
    const write = watch(client.post("/x"));
    await vi.advanceTimersByTimeAsync(WRITE_LIMIT_MS);
    await settle();
    expect([read.state, write.state]).toEqual(["out", "failed"]);
  });
});

// Reservations answers after its own requests to inventory and cabling, each with its own
// time and tries; the sum for a create is 133 s (AI-COMMIT-12).
describe("a change of a reservation is given the time reservations may take", () => {
  type Send = { mutateAsync: (variables: never) => Promise<unknown> };
  const CHANGES: [string, () => Send, unknown][] = [
    ["create", useCreateReservation, {}],
    ["edit", useUpdateReservation, { id: "r", data: {} }],
    ["cancel", useCancelReservation, "r"],
    ["release", useReleaseReservation, "r"],
  ];
  it.each(CHANGES)("a %s", async (_what, useHook, variables) => {
    server.use(http.all("/api/reservations/*", never));
    const client = createQueryClient();
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children);
    const { result } = renderHook(useHook, { wrapper });
    const end = watch(result.current.mutateAsync(variables as never));
    await vi.advanceTimersByTimeAsync(133_000);
    await settle();
    expect(end.state).toBe("out");
    await vi.advanceTimersByTimeAsync(LONG_WRITE_LIMIT_MS - 133_000);
    await settle();
    expect(end.state).toBe("failed");
  });
});

describe("a wait on a token refresh counts too (issue #2467)", () => {
  /** Another tab that holds the refresh lock and never lets go; the request waits in line. */
  const lockHeldElsewhere = () =>
    Object.defineProperty(navigator, "locks", {
      configurable: true,
      value: {
        request: (name: string, options: { signal?: AbortSignal }) => {
          expect(name).toBe(REFRESH_LOCK_NAME);
          return new Promise((_, reject) =>
            options.signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError"))),
          );
        },
      },
    });

  const SAVES = [
    ["the read of the list settings", "get", "/api/user-profile/preferences", () => getPreferences()],
    ["a save of the list settings", "patch", "/api/user-profile/preferences", () => patchPreferences({ page_sizes: { a: 1 } })],
    ["a save of the notification settings", "put", "/api/notifications/notifications/preferences", () => updateNotificationPreferences({ in_app: false } as never)],
    ["a save of one's own profile", "patch", "/api/auth/me/profile", () => updateMyProfile({ full_name: "A" })],
    ["an admin's save of a profile", "patch", "/api/auth/users/u-1/profile", () => updateUserProfile({ userId: "u-1", profile: { full_name: "A" } })],
  ] as const;

  it.each(SAVES)("%s ends at 15 seconds while the refresh is never answered, and later tokens send nothing", async (_what, method, path, send) => {
    let sent = 0;
    let answerRefresh!: () => void;
    const held = new Promise<void>((resolve) => (answerRefresh = resolve));
    server.use(
      http[method](path, async () => {
        sent += 1;
        // The 401 comes late, so the refresh's own limit cannot end the wait in time.
        await new Promise((resolve) => setTimeout(resolve, 10_000));
        return HttpResponse.json({ detail: "expired" }, { status: 401 });
      }),
      http.post("/api/auth/refresh", async () => {
        await held;
        return HttpResponse.json({ access_token: ALICE_NEXT, refresh_token: "RA2" });
      }),
    );
    const end = watch(send());
    await settle();
    await vi.advanceTimersByTimeAsync(10_000);
    await settle();
    await vi.advanceTimersByTimeAsync(4_999);
    await settle();
    expect(end.state).toBe("out");
    await vi.advanceTimersByTimeAsync(1);
    await settle();
    expect(end.state).toBe("failed");
    expect(sent).toBe(1);

    answerRefresh();
    await settle();
    await vi.advanceTimersByTimeAsync(1_000);
    await settle();
    expect(sent).toBe(1);
  });

  it.each(SAVES)("%s ends at 15 seconds while another tab holds the refresh lock", async (_what, method, path, send) => {
    lockHeldElsewhere();
    server.use(http[method](path, () => HttpResponse.json({ detail: "expired" }, { status: 401 })));
    const end = watch(send());
    await settle();
    await vi.advanceTimersByTimeAsync(SETTINGS_SAVE_LIMIT_MS - 1);
    await settle();
    expect(end.state).toBe("out");
    await vi.advanceTimersByTimeAsync(1);
    await settle();
    expect(end.state).toBe("failed");
  });
});
