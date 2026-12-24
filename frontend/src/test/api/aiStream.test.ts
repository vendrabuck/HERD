import { http, HttpResponse } from "msw";
import { afterEach, describe, it, expect, beforeEach, vi } from "vitest";
import { server } from "../mocks/server";
import { fakeJwt } from "../fixtures/jwt";
import { useAuthStore } from "@/stores/authStore";
import {
  AssistantStreamError,
  streamReservationAssistant,
  type AssistantStreamEvent,
} from "@/api/ai";

// Two access tokens of one account: a refresh keeps the account (IAM-UI-2).
const OLD_ACCESS = fakeJwt("user-1", "old");
const NEW_ACCESS = fakeJwt("user-1", "new");

// The assistant's stream is a raw fetch (axios buffers), so it cannot ride
// apiClient's 401 interceptor. A 401 before the stream opens runs the client's
// own single-flight refresh and retries ONCE (#1338); these tests pin that it
// behaves as apiClient's calls do (src/test/api/client.test.ts).

const STREAM_URL = "/api/ai/reservations/res-1/assistant/stream";

function doneStream(answer: string): Response {
  const data = {
    answer,
    model: "m",
    input_tokens: 1,
    output_tokens: 1,
    stop_reason: "end_turn",
    tool_calls: [],
    tool_iterations: 0,
    conversation_id: "conv-1",
    pending_apply: null,
  };
  return new HttpResponse(`event: done\ndata: ${JSON.stringify(data)}\n\n`, {
    headers: { "Content-Type": "text/event-stream" },
  });
}

/** Stream answers: 401 for `expired`, the answer for any other bearer token. */
function streamRoute(expired: string, seen: string[]) {
  return http.post(STREAM_URL, ({ request }) => {
    const auth = request.headers.get("Authorization") ?? "";
    seen.push(auth);
    if (auth === `Bearer ${expired}`) {
      return HttpResponse.json({ detail: "Could not validate credentials" }, { status: 401 });
    }
    return doneStream(`answered with ${auth}`);
  });
}

async function collect(): Promise<AssistantStreamEvent[]> {
  const events: AssistantStreamEvent[] = [];
  await streamReservationAssistant("res-1", "q", null, (ev) => events.push(ev));
  return events;
}

function answers(events: AssistantStreamEvent[]): string[] {
  return events.flatMap((ev) => (ev.type === "done" ? [ev.result.answer] : []));
}

beforeEach(() => {
  localStorage.clear();
  useAuthStore.setState({
    accessToken: null,
    refreshToken: null,
    user: null,
    isAuthenticated: false,
  });
  useAuthStore.getState().setTokens(OLD_ACCESS, "valid-refresh");
});

describe("streamReservationAssistant and an expired access token", () => {
  it("refreshes once on a 401 and retries the stream with the new token", async () => {
    const seen: string[] = [];
    let refreshes = 0;
    server.use(
      streamRoute(OLD_ACCESS, seen),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "new-refresh" });
      }),
    );

    expect(answers(await collect())).toEqual([`answered with Bearer ${NEW_ACCESS}`]);
    expect(refreshes).toBe(1);
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`, `Bearer ${NEW_ACCESS}`]);
    expect(useAuthStore.getState().accessToken).toBe(NEW_ACCESS);
  });

  it("shares one refresh between two streams that both got a 401", async () => {
    const seen: string[] = [];
    let refreshes = 0;
    let releaseRefresh!: () => void;
    const refreshHeld = new Promise<void>((resolve) => {
      releaseRefresh = resolve;
    });
    server.use(
      streamRoute(OLD_ACCESS, seen),
      http.post("/api/auth/refresh", async () => {
        refreshes += 1;
        await refreshHeld;
        return HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "new-refresh" });
      }),
    );

    const both = Promise.all([collect(), collect()]);
    // Hold the refresh until both 401s have arrived, so the second one finds it
    // in flight instead of finding the new token already stored.
    while (seen.length < 2) await new Promise((resolve) => setTimeout(resolve, 5));
    releaseRefresh();
    const [first, second] = await both;

    expect(refreshes).toBe(1);
    expect(answers(first)).toEqual([`answered with Bearer ${NEW_ACCESS}`]);
    expect(answers(second)).toEqual([`answered with Bearer ${NEW_ACCESS}`]);
    expect(seen).toEqual([
      `Bearer ${OLD_ACCESS}`,
      `Bearer ${OLD_ACCESS}`,
      `Bearer ${NEW_ACCESS}`,
      `Bearer ${NEW_ACCESS}`,
    ]);
  });

  it("signs the session out and fails the turn with the 401 when the refresh is refused", async () => {
    const seen: string[] = [];
    server.use(
      streamRoute(OLD_ACCESS, seen),
      http.post("/api/auth/refresh", () =>
        HttpResponse.json({ detail: "Invalid token" }, { status: 401 }),
      ),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(AssistantStreamError);
    expect((failure as AssistantStreamError).status).toBe(401);
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`]);
    // The same end as any apiClient call whose refresh is refused.
    expect(useAuthStore.getState().accessToken).toBeNull();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it("keeps the tokens and fails the turn when the refresh errors without a refusal", async () => {
    const seen: string[] = [];
    server.use(
      streamRoute(OLD_ACCESS, seen),
      http.post("/api/auth/refresh", () => HttpResponse.json({ detail: "down" }, { status: 503 })),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect((failure as AssistantStreamError).status).toBe(401);
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`]);
    expect(useAuthStore.getState().accessToken).toBe(OLD_ACCESS);
  });

  it("retries at most once: a second 401 fails the turn with no second refresh", async () => {
    const seen: string[] = [];
    let refreshes = 0;
    server.use(
      http.post(STREAM_URL, ({ request }) => {
        seen.push(request.headers.get("Authorization") ?? "");
        return HttpResponse.json({ detail: "Could not validate credentials" }, { status: 401 });
      }),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "new-refresh" });
      }),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect((failure as AssistantStreamError).status).toBe(401);
    expect(refreshes).toBe(1);
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`, `Bearer ${NEW_ACCESS}`]);
  });

  it("does not refresh on any other refusal", async () => {
    let refreshes = 0;
    server.use(
      http.post(STREAM_URL, () => HttpResponse.json({ detail: "not configured" }, { status: 503 })),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "new-refresh" });
      }),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect((failure as AssistantStreamError).status).toBe(503);
    expect(refreshes).toBe(0);
  });
});

// The turn belongs to the account that asked (IAM-UI-2), by apiClient's rule.
describe("streamReservationAssistant when the signed-in account changes", () => {
  const OTHER_ACCESS = fakeJwt("user-2", "1");
  const encoder = new TextEncoder();
  const token = (text: string) => encoder.encode(`event: token\ndata: ${JSON.stringify({ text })}\n\n`);

  /** A turn whose stream the test feeds; `texts` is what was passed on. */
  function openTurn() {
    const texts: string[] = [];
    const goesOn = vi.fn();
    const seen: string[] = [];
    let feed!: ReadableStreamDefaultController<Uint8Array>;
    let closed = false;
    const body = new ReadableStream<Uint8Array>({
      start: (controller) => {
        feed = controller;
      },
      cancel: () => {
        closed = true;
      },
    });
    vi.spyOn(globalThis, "fetch").mockImplementation(async (_url, init) => {
      seen.push(new Headers(init?.headers).get("Authorization") ?? "");
      return new Response(body, { status: 200 });
    });
    streamReservationAssistant("res-1", "q", null, (ev) => {
      if (ev.type === "token") texts.push(ev.text);
    }).then(goesOn, goesOn);
    return { texts, goesOn, seen, feed: () => feed, closed: () => closed };
  }

  afterEach(() => vi.restoreAllMocks());

  it.each([
    ["another account", () => useAuthStore.getState().setTokens(OTHER_ACCESS, "R")],
    ["nobody", () => useAuthStore.getState().clearAuth()],
  ])("to %s, the stream is closed and nothing more is passed on", async (_who, change) => {
    const turn = openTurn();
    await vi.waitFor(() => expect(turn.seen).toHaveLength(1));
    turn.feed().enqueue(token("one"));
    await vi.waitFor(() => expect(turn.texts).toEqual(["one"]));
    turn.feed().enqueue(token("two"));
    change();
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(turn.closed()).toBe(true);
    expect(turn.texts).toEqual(["one"]);
    expect(turn.goesOn).not.toHaveBeenCalled();
  });

  it("by new tokens of the same account, the turn goes on to its end", async () => {
    const turn = openTurn();
    await vi.waitFor(() => expect(turn.seen).toHaveLength(1));
    turn.feed().enqueue(token("one"));
    await vi.waitFor(() => expect(turn.texts).toEqual(["one"]));
    useAuthStore.getState().setTokens(NEW_ACCESS, "R");
    turn.feed().enqueue(token("two"));
    turn.feed().close();
    await vi.waitFor(() => expect(turn.goesOn).toHaveBeenCalledTimes(1));
    expect(turn.goesOn).toHaveBeenCalledWith(undefined);
    expect(turn.texts).toEqual(["one", "two"]);
    expect(turn.closed()).toBe(false);
  });

  it("a stream that breaks off after it says nothing; before it, the turn fails", async () => {
    const own = openTurn();
    await vi.waitFor(() => expect(own.seen).toHaveLength(1));
    own.feed().error(new TypeError("network"));
    await vi.waitFor(() => expect(own.goesOn).toHaveBeenCalledTimes(1));
    expect(own.goesOn.mock.calls[0][0]).toBeInstanceOf(TypeError);

    vi.restoreAllMocks();
    const turn = openTurn();
    await vi.waitFor(() => expect(turn.seen).toHaveLength(1));
    turn.feed().error(new TypeError("network"));
    useAuthStore.getState().setTokens(OTHER_ACCESS, "R");
    await new Promise((resolve) => setTimeout(resolve, 30));
    expect(turn.goesOn).not.toHaveBeenCalled();
  });

  it("a 401 whose refresh returns another account is not sent again, and the turn is dropped", async () => {
    const seen: string[] = [];
    server.use(
      streamRoute(OLD_ACCESS, seen),
      http.post("/api/auth/refresh", () =>
        HttpResponse.json({ access_token: OTHER_ACCESS, refresh_token: "R" }),
      ),
    );
    const goesOn = vi.fn();
    collect().then(goesOn, goesOn);
    await vi.waitFor(() => expect(useAuthStore.getState().accessToken).toBe(OTHER_ACCESS));
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`]);
    expect(goesOn).not.toHaveBeenCalled();
  });

  it.each([200, 401, 503])("an answer %i that arrives after it is dropped, with no refresh", async (status) => {
    let refreshes = 0;
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    const seen: string[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        seen.push(request.headers.get("Authorization") ?? "");
        await held;
        return status === 200 ? doneStream("late") : HttpResponse.json({ detail: "x" }, { status });
      }),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "R" });
      }),
    );
    const goesOn = vi.fn();
    const passedOn = vi.fn();
    streamReservationAssistant("res-1", "q", null, passedOn).then(goesOn, goesOn);
    await vi.waitFor(() => expect(seen).toHaveLength(1));
    useAuthStore.getState().setTokens(OTHER_ACCESS, "R");
    release();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(goesOn).not.toHaveBeenCalled();
    expect(passedOn).not.toHaveBeenCalled();
    expect(refreshes).toBe(0);
    expect(seen).toEqual([`Bearer ${OLD_ACCESS}`]);
  });

  it("the answer to the one retry is dropped too when the account changes while it is out", async () => {
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    const seen: string[] = [];
    server.use(
      http.post(STREAM_URL, async ({ request }) => {
        seen.push(request.headers.get("Authorization") ?? "");
        if (seen.length === 1) return HttpResponse.json({ detail: "expired" }, { status: 401 });
        await held;
        return HttpResponse.json({ detail: "x" }, { status: 503 });
      }),
      http.post("/api/auth/refresh", () =>
        HttpResponse.json({ access_token: NEW_ACCESS, refresh_token: "R" }),
      ),
    );
    const goesOn = vi.fn();
    collect().then(goesOn, goesOn);
    await vi.waitFor(() => expect(seen).toHaveLength(2));
    useAuthStore.getState().setTokens(OTHER_ACCESS, "R");
    release();
    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(goesOn).not.toHaveBeenCalled();
  });

  it("a finished turn no longer watches the signed-in account", async () => {
    const stop = vi.fn();
    vi.spyOn(useAuthStore, "subscribe").mockReturnValue(stop);
    const turn = openTurn();
    await vi.waitFor(() => expect(turn.seen).toHaveLength(1));
    turn.feed().close();
    await vi.waitFor(() => expect(turn.goesOn).toHaveBeenCalledTimes(1));
    expect(stop).toHaveBeenCalledTimes(1);
  });

  it("a turn asked with nobody signed in fails with its 401 and asks for no refresh", async () => {
    useAuthStore.getState().clearAuth();
    let refreshes = 0;
    server.use(
      http.post(STREAM_URL, () => HttpResponse.json({ detail: "x" }, { status: 401 })),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: OTHER_ACCESS, refresh_token: "R" });
      }),
    );
    localStorage.setItem("refresh_token", "R");
    await expect(collect()).rejects.toMatchObject({ status: 401 });
    expect(refreshes).toBe(0);
  });
});
