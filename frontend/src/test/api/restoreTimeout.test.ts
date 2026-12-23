import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { isCancel } from "axios";

import { server } from "../mocks/server";
import { FORK_RESTORE_TIMEOUT_MS, restoreForkVersion } from "@/api/reservations";
import { useAuthStore } from "@/stores/authStore";

const realSetTimeout = globalThis.setTimeout;

async function drain(done: () => boolean = () => false, rounds = 40) {
  for (let i = 0; i < rounds && !done(); i++) {
    await vi.advanceTimersByTimeAsync(0);
    await new Promise((resolve) => realSetTimeout(resolve, 1));
  }
}

describe("a fork restore's own bound (issue #2241)", () => {
  afterEach(() => {
    vi.useRealTimers();
    useAuthStore.setState({ isAuthenticated: false, user: null });
  });

  it("a restore whose 401 waits on a token refresh fails at the bound, and is not sent again when the refresh answers", async () => {
    let restores = 0;
    let refreshes = 0;
    let refresh!: () => void;
    const answered = new Promise<void>((resolve) => (refresh = resolve));
    let answer401!: () => void;
    const until401 = new Promise<void>((resolve) => (answer401 = resolve));
    server.use(
      http.post("/api/reservations/r/fork/versions/v/restore", async () => {
        restores += 1;
        await until401;
        return HttpResponse.json({ detail: "Token expired" }, { status: 401 });
      }),
      http.post("/api/auth/refresh", async () => {
        refreshes += 1;
        await answered;
        return HttpResponse.json({ access_token: "a2", refresh_token: "r2", token_type: "bearer" });
      }),
    );
    useAuthStore.getState().setTokens("access-1", "refresh-1");
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    let failure: unknown;
    restoreForkVersion("r", "v").catch((err: unknown) => (failure = err));
    await drain(() => restores === 1, 300);
    await vi.advanceTimersByTimeAsync(5000);
    answer401();
    await drain(() => refreshes === 1, 300);
    expect(refreshes).toBe(1);
    await vi.advanceTimersByTimeAsync(FORK_RESTORE_TIMEOUT_MS - 5001);
    await drain();
    expect(failure).toBeUndefined();
    await vi.advanceTimersByTimeAsync(1);
    await drain(() => failure !== undefined);
    expect(isCancel(failure)).toBe(true);
    refresh();
    await drain();
    expect(restores).toBe(1);
  });
});
