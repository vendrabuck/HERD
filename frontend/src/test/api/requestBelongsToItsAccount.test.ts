import { http, HttpResponse } from "msw";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import apiClient, { REFRESH_SKIP_PATHS } from "@/api/client";
import { forTheAccountSignedIn, isSignedInAs, sameAccount } from "@/lib/signedInAccount";
import { useAuthStore } from "@/stores/authStore";
import { fakeJwt } from "../fixtures/jwt";
import { server } from "../mocks/server";
import {
  ACCOUNT_CHANGES,
  ALICE,
  ALICE_NEXT,
  CAROL,
  changeAccount,
  otherTabStores,
  sentBy,
  signIn,
  startSignedOut,
  tick,
} from "../fixtures/accountChange";

/*
 * The client's one rule (IAM-UI-2): a request is sent with the token of the
 * account signed in at the call, is sent again after a 401 only with a token of
 * that account, and its answer reaches its caller only while that account is
 * signed in. The space: every way a tab's account changes, by every way the
 * request can end, by when the change comes (before the request was made, while
 * it is out, after it was answered).
 */

const ANSWERS: Record<string, () => Response> = {
  "answered 200": () => HttpResponse.json({ mark: "alice" }),
  "refused 409": () => HttpResponse.json({ detail: "alice" }, { status: 409 }),
  "failed 500": () => HttpResponse.json({ detail: "alice" }, { status: 500 }),
  "answered 401": () => HttpResponse.json({ detail: "expired" }, { status: 401 }),
  "answered with a page that is not JSON": () =>
    new HttpResponse("<html></html>", { headers: { "Content-Type": "text/html" } }),
  "without an answer": () => HttpResponse.error(),
};

let seen: string[];

/** `/thing`, held until `release`; the answer goes to alice's requests, carol's get 200. */
function serveThing(answer: () => Response) {
  let release!: () => void;
  const held = new Promise<void>((resolve) => (release = resolve));
  server.use(
    http.all("/api/thing", async ({ request }) => {
      const who = sentBy(request);
      seen.push(who);
      if (who !== "alice") return HttpResponse.json({ mark: who });
      await held;
      return answer();
    }),
  );
  return release;
}

/** Waits for `/thing` as a page would: what runs when it settles, either way. */
function waitFor(call: Promise<unknown>) {
  const goesOn = vi.fn();
  call.then(
    (value) => goesOn("answered", value),
    (error: unknown) => goesOn("failed", error),
  );
  return goesOn;
}

beforeEach(() => {
  seen = [];
  startSignedOut();
  signIn(ALICE, "RA");
});

afterEach(() => localStorage.clear());

describe.each(Object.keys(ACCOUNT_CHANGES))("a request out during %s", (way) => {
  it.each(Object.entries(ANSWERS))("is dropped when it is %s", { timeout: 15000 }, async (_name, answer) => {
    const release = serveThing(answer);
    const goesOn = waitFor(apiClient.post("/thing", { a: 1 }));
    await vi.waitFor(() => expect(seen).toEqual(["alice"]));

    await changeAccount(way);
    release();
    await tick(60);

    expect(goesOn).not.toHaveBeenCalled();
    expect(seen).toEqual(["alice"]);
    expect(useAuthStore.getState().accessToken).toBe(CAROL);
  });

  it("answered before it, keeps its answer, and the next request is the new account's", { timeout: 15000 }, async () => {
    serveThing(ANSWERS["answered 200"])();
    await expect(apiClient.get("/thing")).resolves.toMatchObject({ data: { mark: "alice" } });
    await changeAccount(way);
    await expect(apiClient.get("/thing")).resolves.toMatchObject({ data: { mark: "carol" } });
    expect(seen).toEqual(["alice", "carol"]);
  });
});

describe("a request whose refresh is out when the account changes", () => {
  const REFRESHES: Record<string, () => Response> = {
    "answers that account's new tokens": () =>
      HttpResponse.json({ access_token: ALICE_NEXT, refresh_token: "RA2" }),
    "is refused": () => HttpResponse.json({ detail: "refused" }, { status: 401 }),
    "fails 503": () => HttpResponse.json({ detail: "down" }, { status: 503 }),
    "gets no answer": () => HttpResponse.error(),
  };

  describe.each(["new tokens of another account", "another tab's session adopted"])("by %s", (way) => {
    it.each(Object.entries(REFRESHES))("is dropped when the refresh %s", async (_name, answer) => {
      let refreshes = 0;
      let release!: () => void;
      const held = new Promise<void>((resolve) => (release = resolve));
      serveThing(ANSWERS["answered 401"])();
      server.use(
        http.post("/api/auth/refresh", async () => {
          refreshes += 1;
          await held;
          return answer();
        }),
        http.post("/api/auth/logout", () => new HttpResponse(null, { status: 204 })),
      );
      const goesOn = waitFor(apiClient.post("/thing", {}));
      await vi.waitFor(() => expect(refreshes).toBe(1));
      await changeAccount(way);
      release();
      await tick(100);
      expect(goesOn).not.toHaveBeenCalled();
      expect(seen).toEqual(["alice"]);
      expect(useAuthStore.getState().accessToken).toBe(CAROL);
      expect(localStorage.getItem("access_token")).toBe(CAROL);
    });
  });
});

describe("a request out while its account signs out, with nobody signed in after", () => {
  it.each(Object.entries(ANSWERS))("is dropped when it is %s", async (_name, answer) => {
    const release = serveThing(answer);
    const goesOn = waitFor(apiClient.get("/thing"));
    await vi.waitFor(() => expect(seen).toEqual(["alice"]));
    otherTabStores(null, null);
    release();
    await tick(60);
    expect(goesOn).not.toHaveBeenCalled();
    expect(seen).toEqual(["alice"]);
  });

  it("keeps its answer when the same account signs in again first", async () => {
    const release = serveThing(ANSWERS["answered 200"]);
    const goesOn = waitFor(apiClient.get("/thing"));
    await vi.waitFor(() => expect(seen).toEqual(["alice"]));
    otherTabStores(null, null);
    signIn(ALICE_NEXT, "RA2");
    release();
    await vi.waitFor(() => expect(goesOn).toHaveBeenCalledTimes(1));
    expect(goesOn.mock.calls[0]).toMatchObject(["answered", { data: { mark: "alice" } }]);
  });
});

describe("new tokens of the same account change nothing", () => {
  const RENEWALS: Record<string, () => void> = {
    "from this tab": () => signIn(ALICE_NEXT, "RA2"),
    "from another tab": () => otherTabStores(ALICE_NEXT, "RA2"),
  };

  describe.each(Object.entries(RENEWALS))("%s", (_name, renew) => {
    it.each([
      ["answered 200", "answered", { data: { mark: "alice" } }],
      ["refused 409", "failed", { response: { status: 409 } }],
      ["failed 500", "failed", { response: { status: 500 } }],
      ["answered with a page that is not JSON", "failed", { code: "ERR_UNREADABLE_ANSWER" }],
      ["without an answer", "failed", { code: "ERR_NETWORK" }],
    ])("a request that is %s reaches its caller, once", async (name, how, what) => {
      const release = serveThing(ANSWERS[name]);
      const goesOn = waitFor(apiClient.get("/thing"));
      await vi.waitFor(() => expect(seen).toEqual(["alice"]));
      renew();
      release();
      await vi.waitFor(() => expect(goesOn).toHaveBeenCalledTimes(1));
      expect(goesOn.mock.calls[0]).toMatchObject([how, what]);
      expect(seen).toEqual(["alice"]);
    });

    it("a request answered 401 is sent again with the new token, and answered", async () => {
      const tokens: (string | null)[] = [];
      let release!: () => void;
      const held = new Promise<void>((resolve) => (release = resolve));
      server.use(
        http.get("/api/thing", async ({ request }) => {
          tokens.push(request.headers.get("Authorization"));
          if (tokens.length > 1) return HttpResponse.json({ mark: "alice" });
          await held;
          return HttpResponse.json({ detail: "expired" }, { status: 401 });
        }),
      );
      const call = apiClient.get("/thing");
      await vi.waitFor(() => expect(tokens).toHaveLength(1));
      renew();
      release();
      await expect(call).resolves.toMatchObject({ data: { mark: "alice" } });
      expect(tokens).toEqual([`Bearer ${ALICE}`, `Bearer ${ALICE_NEXT}`]);
    });
  });
});

describe("the account of a request is the one signed in at the call", () => {
  it("also when the account changes in the same task", async () => {
    const release = serveThing(ANSWERS["answered 200"]);
    const goesOn = waitFor(apiClient.get("/thing"));
    signIn(CAROL, "RC");
    await vi.waitFor(() => expect(seen).toEqual(["alice"]));
    release();
    await tick(60);
    expect(goesOn).not.toHaveBeenCalled();
  });

  it("a request sent with nobody signed in is never sent again with a token, and a 401 to it is dropped after a sign-in", async () => {
    startSignedOut();
    const authorizations: (string | null)[] = [];
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.put("/api/thing", async ({ request }) => {
        authorizations.push(request.headers.get("Authorization"));
        await held;
        return HttpResponse.json({ detail: "Not authenticated" }, { status: 401 });
      }),
    );
    const goesOn = waitFor(apiClient.put("/thing", {}));
    await vi.waitFor(() => expect(authorizations).toHaveLength(1));
    signIn(CAROL, "RC");
    release();
    await tick(60);
    expect(authorizations).toEqual([null]);
    expect(goesOn).not.toHaveBeenCalled();
  });

  it("a request sent with nobody signed in gets its 401 while nobody is, with no refresh", async () => {
    startSignedOut();
    localStorage.setItem("refresh_token", "RA");
    let refreshes = 0;
    server.use(
      http.get("/api/thing", () => HttpResponse.json({ detail: "x" }, { status: 401 })),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: CAROL, refresh_token: "RC" });
      }),
    );
    await expect(apiClient.get("/thing")).rejects.toMatchObject({ response: { status: 401 } });
    expect(refreshes).toBe(0);
  });

  it("a request sent with nobody signed in keeps any other answer after a sign-in", async () => {
    startSignedOut();
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.get("/api/public", async () => {
        await held;
        return HttpResponse.json({ version: "1" });
      }),
    );
    const call = apiClient.get("/public");
    signIn(CAROL, "RC");
    release();
    await expect(call).resolves.toMatchObject({ data: { version: "1" } });
  });
});

describe("the routes that judge what a request holds, not who sent it", () => {
  it.each(REFRESH_SKIP_PATHS)("%s passes its answer on whoever is signed in by then", async (path) => {
    for (const status of [200, 401]) {
      signIn(ALICE, "RA");
      let release!: () => void;
      const held = new Promise<void>((resolve) => (release = resolve));
      let arrived = false;
      server.use(
        http.post(`/api${path}`, async () => {
          arrived = true;
          await held;
          return HttpResponse.json({}, { status });
        }),
      );
      const goesOn = waitFor(apiClient.post(path, {}));
      await vi.waitFor(() => expect(arrived).toBe(true));
      signIn(CAROL, "RC");
      release();
      await vi.waitFor(() => expect(goesOn).toHaveBeenCalledTimes(1));
      expect(goesOn.mock.calls[0][0]).toBe(status === 200 ? "answered" : "failed");
    }
  });
});

describe("a flow of several requests stops with the account that began it", () => {
  /** Sends `/step` five times, going on after a failure, as a page copying several items does. */
  async function flow() {
    for (let step = 0; step < 5; step++) {
      await apiClient.post("/step", { step }).catch(() => undefined);
    }
  }

  it.each(Object.keys(ACCOUNT_CHANGES))("on %s", { timeout: 15000 }, async (way) => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    server.use(
      http.post("/api/step", async ({ request }) => {
        seen.push(sentBy(request));
        if (seen.length === 2) await held;
        return HttpResponse.json({});
      }),
    );
    void flow();
    await vi.waitFor(() => expect(seen).toHaveLength(2));
    await changeAccount(way);
    release();
    await tick(100);
    expect(seen).toEqual(["alice", "alice"]);
  });

  it("on a 401 that finds another account's session stored: nothing more is sent with its token", async () => {
    server.use(
      http.post("/api/step", async ({ request }) => {
        seen.push(sentBy(request));
        // Later steps answer after this tab took the stored session.
        if (seen.length > 1) await new Promise((resolve) => setTimeout(resolve, 30));
        return HttpResponse.json({ detail: "expired" }, { status: 401 });
      }),
    );
    // Another tab signed carol in; this tab has seen no event yet.
    localStorage.setItem("refresh_token", "RC");
    localStorage.setItem("access_token", CAROL);
    void flow();
    await vi.waitFor(() => expect(useAuthStore.getState().accessToken).toBe(CAROL));
    await tick(150);
    expect(seen).not.toContain("carol");
  });
});

describe("the helpers (src/lib/signedInAccount.ts)", () => {
  it.each([
    ["the same token", ALICE, ALICE, true],
    ["two tokens of one account", ALICE, ALICE_NEXT, true],
    ["tokens of two accounts", ALICE, CAROL, false],
    ["the same token with no readable account", "opaque", "opaque", true],
    ["two tokens with no readable account", "opaque-1", "opaque-2", false],
    ["subjects that differ in case only", fakeJwt("alice", 1), fakeJwt("ALICE", 1), false],
    ["nobody and an account", null, ALICE, false],
    ["an account and nobody", ALICE, null, false],
    ["nobody twice", null, null, true],
  ])("sameAccount for %s", (_name, a, b, same) => {
    expect(sameAccount(a, b)).toBe(same);
  });

  it("isSignedInAs follows the tab's account", () => {
    expect(isSignedInAs(ALICE_NEXT)).toBe(true);
    expect(isSignedInAs(CAROL)).toBe(false);
    expect(isSignedInAs(null)).toBe(false);
  });

  describe.each([
    ["resolves", () => Promise.resolve("done"), ["answered", "done"]],
    ["rejects", () => Promise.reject(new Error("no")), ["failed", new Error("no")]],
  ] as const)("forTheAccountSignedIn, work that %s", (_name, outcome, passedOn) => {
    it.each([
      ["the same account", () => {}, true],
      ["new tokens of the same account", () => signIn(ALICE_NEXT, "RA2"), true],
      ["another account", () => signIn(CAROL, "RC"), false],
      ["nobody", () => otherTabStores(null, null), false],
    ])("then with %s", async (_who, change, passes) => {
      const goesOn = waitFor(
        forTheAccountSignedIn(async () => {
          await tick(5);
          return outcome();
        }),
      );
      change();
      await tick(40);
      expect(goesOn.mock.calls).toEqual(passes ? [passedOn] : []);
    });
  });
});
