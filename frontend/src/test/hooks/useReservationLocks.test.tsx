import { act, cleanup, render, renderHook } from "@testing-library/react";
import {
  QueryClientProvider,
  onlineManager,
  useQuery,
  type QueryCacheNotifyEvent,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  afterCacheEvent,
  readsCaughtUp,
  showsReservation,
  useReservationLocks,
  type ReservationLocks,
} from "@/hooks/useReservationLocks";
import { createQueryClient } from "@/lib/createQueryClient";

// The lock on a reservation's Cancel and Release (issue #1799). Per
// reservation it is Free, Sent (the action is out), or Waiting (the action
// succeeded; the reads after it have not caught up). The whole rule:
//
// | state   | event                                                       | next    |
// |---------|-------------------------------------------------------------|---------|
// | Free    | send                                                        | Sent, the action is sent |
// | Sent    | send again (any control)                                    | Sent, nothing is sent |
// | Sent    | a reservations read lands (the poll)                        | Sent    |
// | Sent    | the action fails (refused, or no usable answer)             | Free    |
// | Sent    | the action succeeds                                         | Waiting, or Free when no cached read shows the reservation from before the success |
// | Waiting | a read started after the success lands or fails             | Free once every cached read that shows the reservation has |
// | Waiting | a read started before the success lands                     | Waiting |
// | Waiting | data set by hand (setQueryData)                             | counts as a read after the success |
// | Waiting | a cached read showing it leaves the cache                   | Free once no other cached read shows it from before the success |
// | Waiting | no view open when the answer came, the list shown later     | Waiting until that read lands |
// | Waiting | the read is paused offline                                  | Waiting |
// | any     | unmount, remount (the lock is kept per QueryClient)         | unchanged |
//
// A cached read whose data does not show the reservation (another
// reservation, the purpose categories) never counts. The first block pins
// the pure parts; the second drives the table through a real QueryClient.

const A = "res-a";
const B = "res-b";

describe("showsReservation", () => {
  it.each([
    ["a by-id read of it", { id: A, status: "ACTIVE" }, true],
    ["a by-id read of another reservation", { id: B }, false],
    ["a calendar list holding it", [{ id: B }, { id: A }], true],
    ["a calendar list without it", [{ id: B }], false],
    ["a page whose items hold it", { items: [{ id: A }], total: 1 }, true],
    ["a page whose items do not", { items: [{ id: B }], total: 1 }, false],
    ["the purpose categories", { categories: ["lab"] }, false],
    ["no data", undefined, false],
    ["null", null, false],
    ["a list of non-objects", [A], false],
  ] as const)("%s: %s", (_what, data, shows) => {
    expect(showsReservation(data, A)).toBe(shows);
  });
});

describe("readsCaughtUp", () => {
  it.each([
    ["no cached read", [], [], true],
    ["one read showing it, not fresh", [{ queryHash: "list", data: { items: [{ id: A }] } }], [], false],
    ["one read showing it, fresh", [{ queryHash: "list", data: { items: [{ id: A }] } }], ["list"], true],
    [
      "two reads showing it, one fresh",
      [
        { queryHash: "list", data: { items: [{ id: A }] } },
        { queryHash: "cal", data: [{ id: A }] },
      ],
      ["list"],
      false,
    ],
    ["a read not showing it, not fresh", [{ queryHash: "cats", data: { categories: [] } }], [], true],
  ] as const)("%s", (_what, cached, fresh, caughtUp) => {
    expect(readsCaughtUp(cached, A, new Set(fresh))).toBe(caughtUp);
  });
});

describe("afterCacheEvent", () => {
  const event = (hash: string, action: Record<string, unknown>) =>
    ({ type: "updated", query: { queryHash: hash }, action }) as unknown as QueryCacheNotifyEvent;
  it.each([
    ["a read starts: started", "q", { type: "fetch" }, [], [], ["q"], []],
    ["a started read lands: fresh", "q", { type: "success" }, ["q"], [], ["q"], ["q"]],
    ["a started read fails: fresh", "q", { type: "error" }, ["q"], [], ["q"], ["q"]],
    ["a read from before the success lands: nothing", "q", { type: "success" }, [], [], [], []],
    ["a read from before the success fails: nothing", "q", { type: "error" }, [], [], [], []],
    ["data set by hand: fresh", "q", { type: "success", manual: true }, [], [], [], ["q"]],
    ["an invalidation: nothing", "q", { type: "invalidate" }, [], [], [], []],
  ] as const)("%s", (_what, hash, action, started, fresh, startedAfter, freshAfter) => {
    const reads = { started: new Set<string>(started), fresh: new Set<string>(fresh) };
    afterCacheEvent(reads, event(hash, action));
    expect([...reads.started]).toEqual(startedAfter);
    expect([...reads.fresh]).toEqual(freshAfter);
  });
});

// Through a real QueryClient: views are components reading a reservations
// query whose reads the test settles; the action's success is the hook's
// invalidation of ["reservations"] followed by `holdUntilRead`, as the
// cancel and release hooks and `send` do.

interface Gate {
  key: string;
  resolve: (value: unknown) => void;
  reject: (reason: Error) => void;
}

let gates: Gate[] = [];
let client: QueryClient;

function makeClient() {
  gates = [];
  client = createQueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0, gcTime: Infinity } } });
}

function Shell({ children }: { children: ReactNode }) {
  const [own] = useState(client);
  return <QueryClientProvider client={own}>{children}</QueryClientProvider>;
}

function View({ queryKey }: { queryKey: QueryKey }) {
  useQuery({
    queryKey,
    queryFn: () => new Promise((resolve, reject) => gates.push({ key: JSON.stringify(queryKey), resolve, reject })),
  });
  return null;
}

const LIST: QueryKey = ["reservations", "paginated", 0];
const CALENDAR: QueryKey = ["reservations", "calendar", "week"];
const BY_ID: QueryKey = ["reservations", A];
const page = (status: string) => ({ items: [{ id: A, status }, { id: B, status: "ACTIVE" }], total: 2 });

async function settle(queryKey: QueryKey, value: unknown) {
  const at = gates.findIndex((gate) => gate.key === JSON.stringify(queryKey));
  if (at < 0) throw new Error(`no read out for ${JSON.stringify(queryKey)}`);
  const [gate] = gates.splice(at, 1);
  await act(async () => gate.resolve(value));
}

async function failRead(queryKey: QueryKey) {
  const at = gates.findIndex((gate) => gate.key === JSON.stringify(queryKey));
  if (at < 0) throw new Error("no read out");
  const [gate] = gates.splice(at, 1);
  await act(async () => gate.reject(new Error("read failed")));
}

function locksHook() {
  return renderHook(() => useReservationLocks(), { wrapper: Shell });
}

/** The action under the lock, answered by `answer`; resolves to `send`'s result. */
function sendVia(locks: () => ReservationLocks, id: string) {
  let answer: (ok: boolean) => void = () => {};
  let sent = 0;
  let result: Promise<boolean> = Promise.resolve(false);
  act(() => {
    result = locks().send(id, () => {
      sent += 1;
      return new Promise((resolve, reject) => {
        answer = (ok) => {
          if (!ok) {
            reject(new Error("refused"));
            return;
          }
          // The success's own hook reads the reservations again first.
          void client.invalidateQueries({ queryKey: ["reservations"] });
          resolve(undefined);
        };
      });
    });
  });
  return {
    sent: () => sent,
    answer: async (ok: boolean) => {
      await act(async () => {
        answer(ok);
        await result;
      });
    },
    result: () => result,
  };
}

async function tick() {
  await act(() => new Promise((resolve) => setTimeout(resolve, 2)));
}

afterEach(() => {
  cleanup();
  onlineManager.setOnline(true);
});

describe("useReservationLocks through a real QueryClient", () => {
  async function listShown() {
    makeClient();
    const view = render(<View queryKey={LIST} />, { wrapper: Shell });
    await settle(LIST, page("ACTIVE"));
    await tick();
    return view;
  }

  it("Free to Sent: the action is sent once; a second send, from any control, sends nothing", async () => {
    await listShown();
    const hook = locksHook();
    const first = sendVia(() => hook.result.current, A);
    const second = sendVia(() => hook.result.current, A);
    expect(first.sent()).toBe(1);
    expect(second.sent()).toBe(0);
    await expect(second.result()).resolves.toBe(false);
    expect(hook.result.current.isLocked(A)).toBe(true);
    expect(hook.result.current.isLocked(B)).toBe(false);
    await first.answer(false);
  });

  it("Sent: a read that lands while the action is out does not unlock it; a failure unlocks at once", async () => {
    await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    act(() => {
      void client.invalidateQueries({ queryKey: LIST });
    });
    await settle(LIST, page("ACTIVE"));
    expect(hook.result.current.isLocked(A)).toBe(true);
    await sent.answer(false);
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("Waiting until the read started after the success lands, then Free", async () => {
    await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    await expect(sent.result()).resolves.toBe(true);
    expect(hook.result.current.isLocked(A)).toBe(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("Waiting until the read started after the success fails, then Free", async () => {
    await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    expect(hook.result.current.isLocked(A)).toBe(true);
    await failRead(LIST);
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("the answer arrives with no view open: Waiting until the list, shown again, lands a read", async () => {
    const view = await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    view.unmount();
    await sent.answer(true);
    // No query was active, so nothing was read again: still locked.
    expect(gates).toHaveLength(0);
    expect(hook.result.current.isLocked(A)).toBe(true);
    render(<View queryKey={LIST} />, { wrapper: Shell });
    await vi.waitFor(() => expect(gates).toHaveLength(1));
    expect(hook.result.current.isLocked(A)).toBe(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("an unmount and remount of every control keeps the lock (it is kept per QueryClient)", async () => {
    await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    hook.unmount();
    const again = locksHook();
    expect(again.result.current.isLocked(A)).toBe(true);
    await settle(LIST, page("COMPLETED"));
    expect(again.result.current.isLocked(A)).toBe(false);
  });

  it("a cached read that shows the reservation and no view reads again keeps it locked until it is read again", async () => {
    await listShown();
    const calendar = render(<View queryKey={CALENDAR} />, { wrapper: Shell });
    await settle(CALENDAR, [{ id: A, status: "ACTIVE" }]);
    calendar.unmount();
    await tick();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(true);
    render(<View queryKey={CALENDAR} />, { wrapper: Shell });
    await vi.waitFor(() => expect(gates).toHaveLength(1));
    expect(hook.result.current.isLocked(A)).toBe(true);
    await settle(CALENDAR, [{ id: A, status: "COMPLETED" }]);
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("a cached read that shows the reservation keeps it locked until it leaves the cache", async () => {
    await listShown();
    const calendar = render(<View queryKey={CALENDAR} />, { wrapper: Shell });
    await settle(CALENDAR, [{ id: A }]);
    calendar.unmount();
    await tick();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(true);
    act(() => client.removeQueries({ queryKey: CALENDAR }));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("a cached read that does not show the reservation never holds it", async () => {
    await listShown();
    const other = render(<View queryKey={["reservations", B]} />, { wrapper: Shell });
    await settle(["reservations", B], { id: B, status: "ACTIVE" });
    other.unmount();
    await tick();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("a read that started before the success and lands after it does not count", async () => {
    await listShown();
    const byId = render(<View queryKey={BY_ID} />, { wrapper: Shell });
    await settle(BY_ID, { id: A, status: "ACTIVE" });
    await tick();
    // The by-id read starts, then its view closes with it still out.
    act(() => {
      void client.refetchQueries({ queryKey: BY_ID });
    });
    byId.unmount();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(true);
    // It answers with what the server held before the action.
    await settle(BY_ID, { id: A, status: "ACTIVE" });
    expect(hook.result.current.isLocked(A)).toBe(true);
  });

  it("data set by hand after the success counts as read after it", async () => {
    await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    await sent.answer(true);
    expect(hook.result.current.isLocked(A)).toBe(true);
    act(() => client.setQueryData(LIST, page("COMPLETED")));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("a read paused offline keeps the lock until it lands once back online", async () => {
    await listShown();
    const hook = locksHook();
    const sent = sendVia(() => hook.result.current, A);
    onlineManager.setOnline(false);
    await sent.answer(true);
    expect(client.getQueryState(LIST)?.fetchStatus).toBe("paused");
    expect(hook.result.current.isLocked(A)).toBe(true);
    act(() => onlineManager.setOnline(true));
    await vi.waitFor(() => expect(gates).toHaveLength(1));
    expect(hook.result.current.isLocked(A)).toBe(true);
    await settle(LIST, page("COMPLETED"));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });

  it("a success whose read has already landed when it is reported unlocks at once", async () => {
    await listShown();
    const hook = locksHook();
    act(() => {
      hook.result.current.lock([A]);
      void client.invalidateQueries({ queryKey: ["reservations"] });
    });
    await settle(LIST, page("COMPLETED"));
    act(() => hook.result.current.holdUntilRead([A]));
    expect(hook.result.current.isLocked(A)).toBe(false);
  });
});
