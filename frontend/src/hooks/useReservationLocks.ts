import { useSyncExternalStore } from "react";
import {
  useQueryClient,
  type Query,
  type QueryCacheNotifyEvent,
  type QueryClient,
} from "@tanstack/react-query";

const RESERVATIONS_KEY = ["reservations"] as const;
const NONE: ReadonlySet<string> = new Set();

/**
 * Whether a reservations query's data shows the reservation `id`: the data is
 * that reservation (a by-id read), a list of reservations holding it (the
 * calendar), or a page whose `items` hold it (the list).
 */
export function showsReservation(data: unknown, id: string): boolean {
  const isIt = (value: unknown) =>
    typeof value === "object" && value !== null && (value as { id?: unknown }).id === id;
  if (Array.isArray(data)) return data.some(isIt);
  if (isIt(data)) return true;
  const items = typeof data === "object" && data !== null ? (data as { items?: unknown }).items : undefined;
  return Array.isArray(items) && items.some(isIt);
}

/** A cached reservations query, as the release check reads it. */
export interface CachedRead {
  queryHash: string;
  data: unknown;
}

/**
 * After a success, the reservation's lock is released exactly when every
 * cached reservations query whose data shows it is `fresh` (it has stored
 * data, or failed, from a read started after the success): no view can show
 * the reservation from data older than the success. A query that does not
 * show it, or has no data, or has left the cache, does not count.
 */
export function readsCaughtUp(cached: readonly CachedRead[], id: string, fresh: ReadonlySet<string>): boolean {
  return cached.every((query) => !showsReservation(query.data, id) || fresh.has(query.queryHash));
}

/** The reads after one reservation's success: those started after it, and those settled since. */
interface ReadsSince {
  started: Set<string>;
  fresh: Set<string>;
}

/**
 * The query cache event's effect on the reads after a success: a read that
 * starts is `started`; a read that started after the success and lands or
 * fails, or data set by hand (`setQueryData`), makes the query `fresh`.
 */
export function afterCacheEvent(reads: ReadsSince, event: QueryCacheNotifyEvent): void {
  if (event.type !== "updated") return;
  const hash = event.query.queryHash;
  const action = event.action;
  if (action.type === "fetch") reads.started.add(hash);
  else if (action.type === "success" && (action.manual || reads.started.has(hash))) reads.fresh.add(hash);
  else if (action.type === "error" && reads.started.has(hash)) reads.fresh.add(hash);
}

/** The locked reservation ids of one QueryClient, with the listeners that render them. */
class ReservationLockStore {
  private locked: ReadonlySet<string> = NONE;
  private readonly listeners = new Set<() => void>();
  /** The locked ids whose action succeeded, waiting for the reads after it. */
  private readonly waiting = new Map<string, ReadsSince>();
  private stopWatching: (() => void) | null = null;

  constructor(private readonly queryClient: QueryClient) {}

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  snapshot = () => this.locked;

  private set(next: ReadonlySet<string>) {
    this.locked = next;
    this.listeners.forEach((listener) => listener());
  }

  lock(ids: readonly string[]): string[] {
    const fresh = [...new Set(ids)].filter((id) => !this.locked.has(id));
    if (fresh.length > 0) this.set(new Set([...this.locked, ...fresh]));
    return fresh;
  }

  unlock(ids: readonly string[]) {
    ids.forEach((id) => this.waiting.delete(id));
    this.watch();
    if (!ids.some((id) => this.locked.has(id))) return;
    const next = new Set(this.locked);
    ids.forEach((id) => next.delete(id));
    this.set(next);
  }

  releaseAll() {
    this.unlock([...this.locked]);
  }

  private cachedReads(): CachedRead[] {
    return this.queryClient
      .getQueryCache()
      .findAll({ queryKey: RESERVATIONS_KEY })
      .map((query: Query) => ({ queryHash: query.queryHash, data: query.state.data }));
  }

  holdUntilRead(ids: readonly string[]) {
    // The success's own hook has just invalidated the reservations reads.
    // Each active one that holds data had its fetch cancelled and started
    // again, so the fetch it has now started after the server's answer; one
    // that holds data no longer marked invalidated has already landed a read
    // started after that invalidation.
    const queries = this.queryClient.getQueryCache().findAll({ queryKey: RESERVATIONS_KEY });
    const hashes = (keep: (query: Query) => boolean) => queries.filter(keep).map((query: Query) => query.queryHash);
    const started = hashes(
      (query) => query.isActive() && query.state.fetchStatus !== "idle" && query.state.data !== undefined,
    );
    const landed = hashes((query) => query.state.data !== undefined && !query.state.isInvalidated);
    ids
      .filter((id) => this.locked.has(id))
      .forEach((id) => this.waiting.set(id, { started: new Set(started), fresh: new Set(landed) }));
    this.watch();
    this.releaseCaughtUp();
  }

  private releaseCaughtUp() {
    if (this.waiting.size === 0) return;
    const cached = this.cachedReads();
    const done = [...this.waiting].filter(([id, reads]) => readsCaughtUp(cached, id, reads.fresh)).map(([id]) => id);
    if (done.length > 0) this.unlock(done);
  }

  /** Watch the query cache while any success waits for its reads, and only then. */
  private watch() {
    if (this.waiting.size > 0 && this.stopWatching === null) {
      this.stopWatching = this.queryClient.getQueryCache().subscribe((event) => {
        if (event.type === "updated") this.waiting.forEach((reads) => afterCacheEvent(reads, event));
        if (event.type === "updated" || event.type === "removed") this.releaseCaughtUp();
      });
    } else if (this.waiting.size === 0 && this.stopWatching !== null) {
      this.stopWatching();
      this.stopWatching = null;
    }
  }
}

// One store per QueryClient: the app has one, and each test makes its own,
// so a test never sees another test's locks.
const stores = new WeakMap<QueryClient, ReservationLockStore>();

function storeFor(queryClient: QueryClient): ReservationLockStore {
  let store = stores.get(queryClient);
  if (!store) {
    store = new ReservationLockStore(queryClient);
    stores.set(queryClient, store);
  }
  return store;
}

/**
 * Unlock every reservation: the signed-in account changed (`resetOnSignOut`), so
 * the answers that would unlock them are dropped (IAM-UI-2).
 */
export function releaseReservationLocks(queryClient: QueryClient): void {
  stores.get(queryClient)?.releaseAll();
}

export interface ReservationLocks {
  /** The reservation's Cancel or Release (from any control) was sent and the views have not caught up. */
  isLocked: (id: string) => boolean;
  /** Lock the ids that are not locked yet and return them: the ones an action may be sent for. */
  lock: (ids: readonly string[]) => string[];
  /** The action was not done, or may not have been (refused, or no usable answer): it can be tried again. */
  unlock: (ids: readonly string[]) => void;
  /**
   * The action succeeded: keep the ids locked until no cached reservations
   * read can show them from data older than the success (`readsCaughtUp`),
   * then unlock them. Call it after the success's own hook has invalidated
   * the reservations reads (when its mutation has resolved).
   */
  holdUntilRead: (ids: readonly string[]) => void;
  /**
   * Send one reservation's action under the lock: nothing is sent when it is
   * already locked (false); on a success it stays locked until the reads
   * catch up (`holdUntilRead`, true); on a failure it is unlocked at once
   * (false). The action's own hook shows the outcome.
   */
  send: (id: string, action: () => Promise<unknown>) => Promise<boolean>;
}

/**
 * THE lock on a reservation's Cancel and Release (issue #1799), shared by
 * every control that can send one under the same QueryClient: the
 * Reservations page's row buttons and bulk actions, and the detail modal,
 * which the Reservations page and the calendar both open. The lock belongs to
 * the reservation, not to the control that sent the action, and lives as long
 * as the QueryClient, not the component: a Release sent from the modal holds
 * the row's Release and the other way round, and a page left and entered
 * again while it is locked shows it held.
 *
 * A reservation is locked from the moment its action is sent until either the
 * action fails (refused, or no usable answer: unlocked at once, so it can be
 * tried again; the user was told to check the list), or it succeeded and every
 * cached reservations read whose data shows it (the list's pages, the
 * calendar, the by-id read) has landed, or failed, a read started after the
 * success, or has left the cache. A read that lands while the action is still
 * out (the list's poll) does not unlock it; neither does the answer arriving
 * while no view is open (the cached list is read again when it is shown, and
 * the lock holds until then), nor a read paused offline. A cached read that
 * shows the reservation and that no view reads again keeps it locked until it
 * leaves the cache (its gcTime after its last view closed).
 */
export function useReservationLocks(): ReservationLocks {
  const queryClient = useQueryClient();
  const store = storeFor(queryClient);
  const locked = useSyncExternalStore(store.subscribe, store.snapshot, store.snapshot);
  return {
    isLocked: (id) => locked.has(id),
    lock: (ids) => store.lock(ids),
    unlock: (ids) => store.unlock(ids),
    holdUntilRead: (ids) => store.holdUntilRead(ids),
    send: async (id, action) => {
      if (store.lock([id]).length === 0) return false;
      try {
        await action();
      } catch {
        store.unlock([id]);
        return false;
      }
      store.holdUntilRead([id]);
      return true;
    },
  };
}
