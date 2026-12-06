import { act, cleanup, fireEvent, render, renderHook, screen } from "@testing-library/react";
import {
  QueryClientProvider,
  onlineManager,
  useQuery,
  useQueryClient,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

import {
  NEXT_READ,
  afterRead,
  afterSuccess,
  holdControl,
  isWaitingForRead,
  useReadAfterAction,
  type PendingRead,
  type PendingReads,
  type ReadOutcome,
} from "@/hooks/useReadAfterAction";
import { createQueryClient } from "@/lib/createQueryClient";

// The rule behind every list page's guard after its own action (issues #1782,
// #1799). A list is Idle (no pending read) or Pending(S, reads): a success
// reported at S whose reads have not settled. A view showing data stored at
// `dataUpdatedAt` is held exactly when the list is Pending(S, .) and
// `dataUpdatedAt <= S`. The table below is the whole rule; the first block
// enumerates it on the pure transitions, the second drives each event
// through a real QueryClient. The pages are driven in src/test/removal/.

const LIST: QueryKey = ["things"];
const LIST_ID = "list";
const S = 1_000;
const OLD = 900; // data stored before the success
const NEW = 1_100; // data stored after the success
const OTHER_KEY: QueryKey = ["other"];
const PAGE_1 = "h-page-1";
const PAGE_2 = "h-page-2";

const IDLE: PendingReads = new Map();
const pending = (reads: ReadonlySet<string> | typeof NEXT_READ, at = S): PendingReads =>
  new Map<string, PendingRead>([[LIST_ID, { succeededAt: at, listKey: LIST, reads }]]);

type Event =
  | { success: { at: number; started: string[]; invalidatedData: boolean } }
  | { read: { hash: string; key: QueryKey; outcome: ReadOutcome } }
  | "no transition";

function step(state: PendingReads, event: Event): PendingReads {
  if (event === "no transition") return state;
  if ("success" in event) {
    const { at, started, invalidatedData } = event.success;
    return afterSuccess(state, LIST_ID, LIST, at, { started, invalidatedData });
  }
  return afterRead(state, event.read.hash, event.read.key, event.read.outcome);
}

const held = (state: PendingReads, dataUpdatedAt: number) => isWaitingForRead({ dataUpdatedAt }, state.get(LIST_ID));

// [row, state before, event, state after, held for a view showing OLD data, held for one showing NEW data]
const TABLE: [string, PendingReads, Event, PendingReads, boolean, boolean][] = [
  [
    "Idle; a read starts with no success before it (focus, reconnect, poll, mount, page or filter change, another component's invalidation)",
    IDLE,
    "no transition",
    IDLE,
    false,
    false,
  ],
  ["Idle; a read lands", IDLE, { read: { hash: PAGE_1, key: [...LIST, 1], outcome: "landed" } }, IDLE, false, false],
  ["Idle; a read fails", IDLE, { read: { hash: PAGE_1, key: [...LIST, 1], outcome: "failed" } }, IDLE, false, false],
  [
    "Idle; success with the view's read started",
    IDLE,
    { success: { at: S, started: [PAGE_1], invalidatedData: true } },
    pending(new Set([PAGE_1])),
    true,
    false,
  ],
  [
    "Idle; success with no read started and data left invalidated (the page was left while the action was out)",
    IDLE,
    { success: { at: S, started: [], invalidatedData: true } },
    pending(NEXT_READ),
    true,
    false,
  ],
  [
    "Idle; success with no read started and no invalidated data (the hook waited, its read has landed)",
    IDLE,
    { success: { at: S, started: [], invalidatedData: false } },
    IDLE,
    false,
    false,
  ],
  [
    "Pending; a read starts (focus, page or filter change, another invalidation): no transition, held by data age",
    pending(new Set([PAGE_1])),
    "no transition",
    pending(new Set([PAGE_1])),
    true,
    false,
  ],
  [
    "Pending; the read it started lands",
    pending(new Set([PAGE_1])),
    { read: { hash: PAGE_1, key: [...LIST, 1], outcome: "landed" } },
    IDLE,
    false,
    false,
  ],
  [
    "Pending; the read it started fails (the page shows its load error)",
    pending(new Set([PAGE_1])),
    { read: { hash: PAGE_1, key: [...LIST, 1], outcome: "failed" } },
    IDLE,
    false,
    false,
  ],
  [
    "Pending; the query it started a read on leaves the cache",
    pending(new Set([PAGE_1])),
    { read: { hash: PAGE_1, key: [...LIST, 1], outcome: "removed" } },
    IDLE,
    false,
    false,
  ],
  [
    "Pending on two reads; one lands, the other is still out",
    pending(new Set([PAGE_1, PAGE_2])),
    { read: { hash: PAGE_1, key: [...LIST, 1], outcome: "landed" } },
    pending(new Set([PAGE_2])),
    true,
    false,
  ],
  [
    "Pending; a read it did not start lands (another page): no transition",
    pending(new Set([PAGE_1])),
    { read: { hash: PAGE_2, key: [...LIST, 2], outcome: "landed" } },
    pending(new Set([PAGE_1])),
    true,
    false,
  ],
  [
    "Pending on the next read; a read of the list lands",
    pending(NEXT_READ),
    { read: { hash: PAGE_2, key: [...LIST, 2], outcome: "landed" } },
    IDLE,
    false,
    false,
  ],
  [
    "Pending on the next read; a read of the list fails",
    pending(NEXT_READ),
    { read: { hash: PAGE_2, key: [...LIST, 2], outcome: "failed" } },
    IDLE,
    false,
    false,
  ],
  [
    "Pending on the next read; a query of the list leaves the cache (not a read)",
    pending(NEXT_READ),
    { read: { hash: PAGE_2, key: [...LIST, 2], outcome: "removed" } },
    pending(NEXT_READ),
    true,
    false,
  ],
  [
    "Pending on the next read; a read of another list lands",
    pending(NEXT_READ),
    { read: { hash: "h-other", key: OTHER_KEY, outcome: "landed" } },
    pending(NEXT_READ),
    true,
    false,
  ],
  [
    "Pending; unmount, remount, or a key change: no transition (the pending read is kept per QueryClient)",
    pending(new Set([PAGE_1])),
    "no transition",
    pending(new Set([PAGE_1])),
    true,
    false,
  ],
  [
    "Pending; a second success replaces the first, with its own reads and time",
    pending(new Set([PAGE_1]), 500),
    { success: { at: S, started: [PAGE_2], invalidatedData: true } },
    pending(new Set([PAGE_2])),
    true,
    false,
  ],
];

describe("the read-after-action state table", () => {
  it.each(TABLE)("%s", (_row, before, event, after, heldOld, heldNew) => {
    const next = step(before, event);
    expect(next).toEqual(after);
    expect(held(next, OLD)).toBe(heldOld);
    expect(held(next, NEW)).toBe(heldNew);
  });

  it("holds data stored in the same millisecond as the success (it counts as before), and nothing stored after", () => {
    const state = pending(new Set([PAGE_1]));
    expect(held(state, S)).toBe(true);
    expect(held(state, S + 1)).toBe(false);
    expect(held(state, 0)).toBe(true); // a new key, no data of its own yet
  });

  it("a read settling leaves another list's pending read as it was", () => {
    const state: PendingReads = new Map([
      [LIST_ID, { succeededAt: S, listKey: LIST, reads: new Set([PAGE_1]) }],
      ["other", { succeededAt: S, listKey: OTHER_KEY, reads: new Set(["h-other"]) }],
    ]);
    const next = afterRead(state, PAGE_1, [...LIST, 1], "landed");
    expect([...next.keys()]).toEqual(["other"]);
  });
});

// The same events through a real QueryClient: each read is a promise the
// test settles, the action is the hook's invalidation followed by
// `succeeded()`, as the pages do.

interface Gate {
  resolve: (value: string) => void;
  reject: (reason: Error) => void;
}

let gates: Gate[] = [];
let client: QueryClient;

function makeClient() {
  gates = [];
  client = createQueryClient({ defaultOptions: { queries: { retry: false, staleTime: 0, gcTime: Infinity } } });
  return client;
}

function List({ page, part = "" }: { page: number; part?: string }) {
  const query = useQuery({
    queryKey: ["things", page],
    queryFn: () => new Promise<string>((resolve, reject) => gates.push({ resolve, reject })),
  });
  const read = useReadAfterAction(query, LIST, part);
  const queryClient = useQueryClient();
  return (
    <div>
      <span>{query.data ?? "no data"}</span>
      <button type="button" {...read.hold(() => {})}>
        Act {page}
      </button>
      <button
        type="button"
        onClick={() => {
          void queryClient.invalidateQueries({ queryKey: LIST });
          read.succeeded();
        }}
      >
        Succeed {page}
      </button>
    </div>
  );
}

function Shell({ children }: { children: ReactNode }) {
  // The client of the test that rendered it: `makeClient` sets it first.
  const [own] = useState(client);
  return <QueryClientProvider client={own}>{children}</QueryClientProvider>;
}

const action = (page: number) => screen.getByRole("button", { name: `Act ${page}` });
const heldNow = (page: number) => action(page).getAttribute("aria-disabled") === "true";

/** Settle the oldest read the test has not settled yet. */
async function land(value: string) {
  const gate = gates.shift();
  if (!gate) throw new Error("no read out");
  await act(async () => gate.resolve(value));
}

async function fail() {
  const gate = gates.shift();
  if (!gate) throw new Error("no read out");
  await act(async () => gate.reject(new Error("read failed")));
}

async function shown(page: number, value: string) {
  const ui = render(<List page={page} />, { wrapper: Shell });
  await land(value);
  await screen.findByText(value);
  return ui;
}

/** A tick of the clock, so a success is later than the data before it. */
async function tick() {
  await act(() => new Promise((resolve) => setTimeout(resolve, 2)));
}

afterEach(() => {
  cleanup();
  onlineManager.setOnline(true);
});

describe("useReadAfterAction through a real QueryClient", () => {
  it("before any success, a read (a refetch, another component's invalidation) holds nothing", async () => {
    makeClient();
    await shown(1, "v1");
    act(() => {
      void client.invalidateQueries({ queryKey: LIST });
    });
    expect(client.isFetching()).toBe(1);
    expect(heldNow(1)).toBe(false);
    await land("v2");
    expect(heldNow(1)).toBe(false);
  });

  it("from a success until the read it started lands, and not after: a later refetch holds nothing", async () => {
    makeClient();
    await shown(1, "v1");
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(heldNow(1)).toBe(true);
    await land("v2");
    await screen.findByText("v2");
    expect(heldNow(1)).toBe(false);
    act(() => {
      void client.refetchQueries({ queryKey: LIST });
    });
    expect(client.isFetching()).toBe(1);
    expect(heldNow(1)).toBe(false);
    await land("v3");
  });

  it("the read after a success fails: nothing is held, and a later read that lands replaces the rows, holding nothing", async () => {
    makeClient();
    await shown(1, "v1");
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(heldNow(1)).toBe(true);
    await fail();
    expect(client.getQueryState(["things", 1])?.status).toBe("error");
    expect(heldNow(1)).toBe(false);
    act(() => {
      void client.refetchQueries({ queryKey: LIST });
    });
    expect(heldNow(1)).toBe(false);
    await land("v2");
    await screen.findByText("v2");
    expect(heldNow(1)).toBe(false);
  });

  it("an unmount and remount while the read is out still holds the old rows, until the read lands", async () => {
    makeClient();
    const ui = await shown(1, "v1");
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    ui.unmount();
    render(<List page={1} />, { wrapper: Shell });
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(heldNow(1)).toBe(true);
    await land("v2");
    await screen.findByText("v2");
    expect(heldNow(1)).toBe(false);
  });

  it("the page left while the action was out (no query active at the success): the old rows are held when shown again, until the next read lands", async () => {
    makeClient();
    const ui = await shown(1, "v1");
    ui.unmount();
    await tick();
    const hook = renderHook(() => useReadAfterAction({ dataUpdatedAt: 0 }, LIST), { wrapper: Shell });
    act(() => {
      void client.invalidateQueries({ queryKey: LIST });
      hook.result.current.succeeded();
    });
    hook.unmount();
    render(<List page={1} />, { wrapper: Shell });
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(heldNow(1)).toBe(true);
    await land("v2");
    await screen.findByText("v2");
    expect(heldNow(1)).toBe(false);
  });

  it("a key change before the read lands holds the new key until its data is newer; after the read lands a key change holds nothing", async () => {
    makeClient();
    const ui = await shown(1, "v1");
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    ui.rerender(<List page={2} />);
    expect(heldNow(2)).toBe(true); // no data of its own yet
    await land("page 1 again"); // the read the success started
    expect(heldNow(2)).toBe(false);
    await land("page 2");
    // Back to page 1 and on to page 3 after the read landed: nothing held.
    ui.rerender(<List page={3} />);
    expect(heldNow(3)).toBe(false);
    await land("page 3");
  });

  it("a second success while the first read is out holds until the read the second one started lands", async () => {
    makeClient();
    await shown(1, "v1");
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(heldNow(1)).toBe(true);
    // The first read was cancelled by the second invalidation: its answer is
    // dropped, and the second read is still out.
    await land("v2");
    expect(screen.getByText("v1")).toBeInTheDocument();
    expect(heldNow(1)).toBe(true);
    await land("v3");
    await screen.findByText("v3");
    expect(heldNow(1)).toBe(false);
  });

  it("offline, the read the success started is paused: held until it lands once back online", async () => {
    makeClient();
    await shown(1, "v1");
    await tick();
    onlineManager.setOnline(false);
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(client.getQueryState(["things", 1])?.fetchStatus).toBe("paused");
    expect(heldNow(1)).toBe(true);
    expect(gates).toHaveLength(0); // the read has not been sent
    act(() => onlineManager.setOnline(true));
    await vi.waitFor(() => expect(gates).toHaveLength(1));
    expect(heldNow(1)).toBe(true);
    await land("v2");
    await screen.findByText("v2");
    expect(heldNow(1)).toBe(false);
  });

  it("a read of the list that was out before the success, on a query no view shows, does not hold it", async () => {
    makeClient();
    const ui = await shown(1, "v1");
    act(() => {
      void client.prefetchQuery({
        queryKey: ["things", 9],
        queryFn: () => new Promise<string>((resolve, reject) => gates.push({ resolve, reject })),
      });
    });
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(heldNow(1)).toBe(true);
    // gates[0] is the prefetch, out since before the success; gates[1] the read the success started.
    const [prefetch, read] = gates;
    gates = [];
    await act(async () => read.resolve("v2"));
    await screen.findByText("v2");
    expect(heldNow(1)).toBe(false);
    // The pending read has ended: page 9, whose read is still the one from
    // before the success and which has no data yet, holds nothing.
    ui.rerender(<List page={9} />);
    expect(heldNow(9)).toBe(false);
    await act(async () => prefetch.resolve("page 9"));
  });

  it("two lists on one key with different parts: one list's success holds only that list", async () => {
    makeClient();
    render(
      <>
        <List page={1} part="a" />
      </>,
      { wrapper: Shell },
    );
    await land("v1");
    await screen.findByText("v1");
    const other = renderHook(() => useReadAfterAction({ dataUpdatedAt: 1 }, LIST, "b"), { wrapper: Shell });
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(heldNow(1)).toBe(true);
    expect(other.result.current.waiting).toBe(false);
    await land("v2");
  });

  it("each QueryClient keeps its own pending reads", async () => {
    makeClient();
    await shown(1, "v1");
    await tick();
    fireEvent.click(screen.getByRole("button", { name: "Succeed 1" }));
    expect(heldNow(1)).toBe(true);
    makeClient();
    const elsewhere = renderHook(() => useReadAfterAction({ dataUpdatedAt: 1 }, LIST), { wrapper: Shell });
    expect(elsewhere.result.current.waiting).toBe(false);
    expect(heldNow(1)).toBe(true);
  });

  it("a success whose hook waited for its read (it has landed) holds nothing", async () => {
    makeClient();
    await shown(1, "v1");
    const hook = renderHook(() => useReadAfterAction({ dataUpdatedAt: Date.now() }, LIST), { wrapper: Shell });
    let refetched: Promise<void> = Promise.resolve();
    act(() => {
      refetched = client.invalidateQueries({ queryKey: LIST });
    });
    await land("v2");
    await act(() => refetched);
    act(() => hook.result.current.succeeded());
    expect(heldNow(1)).toBe(false);
  });
});

describe("holdControl", () => {
  function Row({ held, onAct, onRow }: { held: boolean; onAct: () => void; onRow: () => void }) {
    return (
      <div onClick={onRow}>
        <form onSubmit={(e) => e.preventDefault()}>
          <button type="submit" {...holdControl(held, onAct)}>
            Act
          </button>
        </form>
      </div>
    );
  }

  it("held: aria-disabled, never disabled, and a click reaches neither the handler, nor an ancestor, nor a default action", () => {
    const onAct = vi.fn();
    const onRow = vi.fn();
    render(<Row held onAct={onAct} onRow={onRow} />);
    const button = screen.getByRole("button", { name: "Act" });
    expect(button).toHaveAttribute("aria-disabled", "true");
    expect(button).toBeEnabled();
    const click = new MouseEvent("click", { bubbles: true, cancelable: true });
    fireEvent(button, click);
    expect(onAct).not.toHaveBeenCalled();
    expect(onRow).not.toHaveBeenCalled();
    expect(click.defaultPrevented).toBe(true);
  });

  it("free: no aria-disabled, and a click reaches the handler and bubbles as usual", () => {
    const onAct = vi.fn();
    const onRow = vi.fn();
    render(<Row held={false} onAct={onAct} onRow={onRow} />);
    const button = screen.getByRole("button", { name: "Act" });
    expect(button).not.toHaveAttribute("aria-disabled");
    fireEvent.click(button);
    expect(onAct).toHaveBeenCalledTimes(1);
    expect(onRow).toHaveBeenCalledTimes(1);
  });
});
