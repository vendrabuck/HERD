import { http, HttpResponse } from "msw";
import { afterEach, describe, expect, it, vi } from "vitest";
import { server } from "../mocks/server";
import { lostTopologyAnswers } from "../lostTopologyAnswers";
import apiClient from "@/api/client";
import { LOST_WRITE_READ_TIMEOUT_MS, judgeLostTopologyWrite } from "@/api/topologies";

// Issue #1865: THE judgment of a Save (TOPO-UI-42) or a Restore (TOPO-UI-11) whose
// answer was lost, over every state the second read can find.
const SENT = { nodes: [{ id: "sent" }], edges: [] };
const OTHER = { nodes: [{ id: "other" }], edges: [] };
const topology = (revision: number, canvas_data: unknown) => ({ id: "t1", name: "t", revision, canvas_data });
const answer = (body: unknown, status = 200) => () =>
  server.use(http.get("/api/cabling/topologies/t1", () => HttpResponse.json(body as object, { status })));

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

describe("judgeLostTopologyWrite", () => {
  const READS: Array<[string, unknown, unknown, number | undefined, string]> = [
    ["a Save: moved by one, the sent canvas", topology(4, SENT), SENT, 3, "stored"],
    // The canvas in the page's memory can hold a key with no value; its JSON text has none.
    ["a Save: the sent canvas has a key with no value", topology(4, SENT), { ...SENT, viewport: undefined }, 3, "stored"],
    ["a Save: moved further, the sent canvas", topology(9, SENT), SENT, 3, "stored"],
    ["a Save: the sent canvas at the revision it named", topology(3, SENT), SENT, 3, "not stored"],
    ["a Save: the sent canvas at an older revision", topology(2, SENT), SENT, 3, "not stored"],
    ["a Save: moved, another canvas", topology(4, OTHER), SENT, 3, "not stored"],
    ["a Save: moved, no canvas", topology(4, null), SENT, 3, "not stored"],
    ["a Save: not moved, another canvas", topology(3, OTHER), SENT, 3, "not stored"],
    ["a first Save onto revision 0", topology(1, SENT), SENT, 0, "stored"],
    ["a first Save onto revision 0 that was not stored", topology(0, null), SENT, 0, "not stored"],
    ["a Restore: the version's canvas, whatever the revision", topology(3, SENT), SENT, undefined, "stored"],
    ["a Restore: another canvas", topology(4, OTHER), SENT, undefined, "not stored"],
    ["a Restore: both without a canvas", topology(4, null), null, undefined, "stored"],
    ["a Restore: a version without a canvas over a stored one", topology(4, OTHER), null, undefined, "not stored"],
  ];
  it.each(READS)("%s", async (_name, stored, sent, overRevision, kind) => {
    answer(stored)();
    expect(await judgeLostTopologyWrite("t1", () => sent, overRevision)).toEqual({ kind, topology: stored });
  });

  // A read that answers no usable topology says nothing of the write.
  const NO_TOPOLOGY: Array<[string, () => Response]> = [
    ...lostTopologyAnswers(topology(4, SENT)),
    ["a 404", () => HttpResponse.json({ detail: "Topology not found" }, { status: 404 })],
    ["the 409 of a stored canvas that cannot be read", () => HttpResponse.json({ detail: "x", current_revision: 4 }, { status: 409 })],
  ];
  it.each(NO_TOPOLOGY)("is unread when the read gets %s", async (_name, respond) => {
    server.use(http.get("/api/cabling/topologies/t1", () => respond()));
    expect(await judgeLostTopologyWrite("t1", () => SENT, 3)).toEqual({ kind: "unread" });
  });

  it("is unread when the sent canvas cannot be read", async () => {
    answer(topology(4, SENT))();
    expect(await judgeLostTopologyWrite("t1", () => Promise.reject(new Error("no version")))).toEqual({ kind: "unread" });
    expect(
      await judgeLostTopologyWrite("t1", () => {
        throw new Error("no version");
      }),
    ).toEqual({ kind: "unread" });
  });

  it.each(["the topology", "the sent canvas"])("is unread once %s has not answered for the bound, not before", async (silent) => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    const never = new Promise<never>(() => {});
    const get = vi
      .spyOn(apiClient, "get")
      .mockImplementation(() => (silent === "the topology" ? never : Promise.resolve({ data: topology(4, SENT) })) as never);
    let judged: unknown = null;
    void judgeLostTopologyWrite("t1", () => (silent === "the topology" ? SENT : never), 3).then((j) => {
      judged = j;
    });
    await vi.advanceTimersByTimeAsync(LOST_WRITE_READ_TIMEOUT_MS - 1);
    expect(judged).toBeNull();
    await vi.advanceTimersByTimeAsync(1);
    expect(judged).toEqual({ kind: "unread" });
    expect(LOST_WRITE_READ_TIMEOUT_MS).toBe(15_000);
    // The read is given up, not left out.
    expect((get.mock.calls[0][1] as { signal: AbortSignal }).signal.aborted).toBe(true);
  });
});
