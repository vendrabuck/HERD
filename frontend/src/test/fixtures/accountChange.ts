import { http, HttpResponse } from "msw";
import { act } from "@testing-library/react";
import apiClient from "@/api/client";
import { server } from "../mocks/server";
import { tokenSubject, useAuthStore } from "@/stores/authStore";
import { fakeJwt } from "./jwt";

/**
 * Two accounts and every way the account of one browser tab changes, for the
 * tests of "a request belongs to the account it was sent for" (IAM-UI-2).
 */
export const ALICE = fakeJwt("alice", 1);
export const ALICE_NEXT = fakeJwt("alice", 2);
export const CAROL = fakeJwt("carol", 1);

/** The account whose access token `request` carries, or "nobody". */
export function sentBy(request: Request): string {
  return tokenSubject((request.headers.get("Authorization") ?? "").replace("Bearer ", "")) ?? "nobody";
}

export function signIn(access: string, refresh: string): void {
  act(() => useAuthStore.getState().setTokens(access, refresh));
}

export function startSignedOut(): void {
  localStorage.clear();
  useAuthStore.setState({
    accessToken: null,
    refreshToken: null,
    user: null,
    isAuthenticated: false,
    lastSubject: null,
  });
}

/** Another tab's sign-in or sign-out: it writes the shared storage, this tab gets the event. */
export function otherTabStores(access: string | null, refresh: string | null): void {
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

export const tick = (ms = 0) =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, ms));
  });

/** Sends one request that answers 401 while the refresh route answers `refresh`. */
async function expireWith(refresh: () => Response): Promise<void> {
  server.use(
    http.get("/api/expiring", () => HttpResponse.json({ detail: "expired" }, { status: 401 })),
    http.post("/api/auth/refresh", refresh),
  );
  apiClient.get("/expiring").catch(() => undefined);
}

/** From alice signed in to carol signed in, in each way it can happen in one tab. */
export const ACCOUNT_CHANGES: Record<string, () => Promise<void>> = {
  "a sign-out, then a sign-in": async () => {
    act(() => useAuthStore.getState().clearAuth());
    await tick();
    signIn(CAROL, "RC");
  },
  "new tokens of another account": async () => signIn(CAROL, "RC"),
  "a refresh that returns another account": async () => {
    await expireWith(() => HttpResponse.json({ access_token: CAROL, refresh_token: "RC" }));
  },
  "another tab's session adopted": async () => {
    otherTabStores(CAROL, "RC");
    await tick();
  },
  "storage cleared by another tab, then a sign-in": async () => {
    otherTabStores(null, null);
    signIn(CAROL, "RC");
  },
  "a refused refresh, then a sign-in": async () => {
    await expireWith(() => HttpResponse.json({ detail: "refused" }, { status: 401 }));
    // The refusal is final after its grace (REFUSAL_GRACE_MS).
    for (let i = 0; i < 300 && useAuthStore.getState().isAuthenticated; i++) await tick(20);
    signIn(CAROL, "RC");
  },
  "a single sign-on return": async () => {
    act(() => useAuthStore.getState().clearAuth());
    await tick();
    const { adoptSignInTokens } = await import("@/api/auth");
    const { createQueryClient } = await import("@/lib/createQueryClient");
    act(() =>
      adoptSignInTokens(createQueryClient(), { access_token: CAROL, refresh_token: "RC" }),
    );
  },
};

/** Runs one of ACCOUNT_CHANGES and waits until carol is the tab's account. */
export async function changeAccount(way: keyof typeof ACCOUNT_CHANGES): Promise<void> {
  await ACCOUNT_CHANGES[way]();
  for (let i = 0; i < 300 && tokenSubject(useAuthStore.getState().accessToken) !== "carol"; i++) {
    await tick(10);
  }
  expect(tokenSubject(useAuthStore.getState().accessToken)).toBe("carol");
}
