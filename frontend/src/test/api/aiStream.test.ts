import { http, HttpResponse } from "msw";
import { describe, it, expect, beforeEach } from "vitest";
import { server } from "../mocks/server";
import { useAuthStore } from "@/stores/authStore";
import {
  AssistantStreamError,
  streamReservationAssistant,
  type AssistantStreamEvent,
} from "@/api/ai";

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
  useAuthStore.getState().setTokens("old-access", "valid-refresh");
});

describe("streamReservationAssistant and an expired access token", () => {
  it("refreshes once on a 401 and retries the stream with the new token", async () => {
    const seen: string[] = [];
    let refreshes = 0;
    server.use(
      streamRoute("old-access", seen),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: "new-access", refresh_token: "new-refresh" });
      }),
    );

    expect(answers(await collect())).toEqual(["answered with Bearer new-access"]);
    expect(refreshes).toBe(1);
    expect(seen).toEqual(["Bearer old-access", "Bearer new-access"]);
    expect(useAuthStore.getState().accessToken).toBe("new-access");
  });

  it("shares one refresh between two streams that both got a 401", async () => {
    const seen: string[] = [];
    let refreshes = 0;
    let releaseRefresh!: () => void;
    const refreshHeld = new Promise<void>((resolve) => {
      releaseRefresh = resolve;
    });
    server.use(
      streamRoute("old-access", seen),
      http.post("/api/auth/refresh", async () => {
        refreshes += 1;
        await refreshHeld;
        return HttpResponse.json({ access_token: "new-access", refresh_token: "new-refresh" });
      }),
    );

    const both = Promise.all([collect(), collect()]);
    // Hold the refresh until both 401s have arrived, so the second one finds it
    // in flight instead of finding the new token already stored.
    while (seen.length < 2) await new Promise((resolve) => setTimeout(resolve, 5));
    releaseRefresh();
    const [first, second] = await both;

    expect(refreshes).toBe(1);
    expect(answers(first)).toEqual(["answered with Bearer new-access"]);
    expect(answers(second)).toEqual(["answered with Bearer new-access"]);
    expect(seen.sort()).toEqual([
      "Bearer new-access",
      "Bearer new-access",
      "Bearer old-access",
      "Bearer old-access",
    ]);
  });

  it("signs the session out and fails the turn with the 401 when the refresh is refused", async () => {
    const seen: string[] = [];
    server.use(
      streamRoute("old-access", seen),
      http.post("/api/auth/refresh", () =>
        HttpResponse.json({ detail: "Invalid token" }, { status: 401 }),
      ),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect(failure).toBeInstanceOf(AssistantStreamError);
    expect((failure as AssistantStreamError).status).toBe(401);
    expect(seen).toEqual(["Bearer old-access"]);
    // The same end as any apiClient call whose refresh is refused.
    expect(useAuthStore.getState().accessToken).toBeNull();
    expect(useAuthStore.getState().isAuthenticated).toBe(false);
  });

  it("keeps the tokens and fails the turn when the refresh errors without a refusal", async () => {
    const seen: string[] = [];
    server.use(
      streamRoute("old-access", seen),
      http.post("/api/auth/refresh", () => HttpResponse.json({ detail: "down" }, { status: 503 })),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect((failure as AssistantStreamError).status).toBe(401);
    expect(seen).toEqual(["Bearer old-access"]);
    expect(useAuthStore.getState().accessToken).toBe("old-access");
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
        return HttpResponse.json({ access_token: "new-access", refresh_token: "new-refresh" });
      }),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect((failure as AssistantStreamError).status).toBe(401);
    expect(refreshes).toBe(1);
    expect(seen).toEqual(["Bearer old-access", "Bearer new-access"]);
  });

  it("does not refresh on any other refusal", async () => {
    let refreshes = 0;
    server.use(
      http.post(STREAM_URL, () => HttpResponse.json({ detail: "not configured" }, { status: 503 })),
      http.post("/api/auth/refresh", () => {
        refreshes += 1;
        return HttpResponse.json({ access_token: "new-access", refresh_token: "new-refresh" });
      }),
    );

    const failure = await collect().catch((error: unknown) => error);
    expect((failure as AssistantStreamError).status).toBe(503);
    expect(refreshes).toBe(0);
  });
});
