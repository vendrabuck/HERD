import { useSyncExternalStore, type MouseEvent } from "react";
import {
  hashKey,
  partialMatchKey,
  useQueryClient,
  type Query,
  type QueryCacheNotifyEvent,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";

/** The slice of a TanStack Query result the rule reads. */
export interface ReadableQuery {
  dataUpdatedAt: number;
}

/**
 * A list's success whose read has not landed: when the page reported it, the
 * list's key, and the reads that end it. `reads` is either the query hashes
 * of the reads the success started that have neither landed, nor failed, nor
 * left the cache, or `NEXT_READ` when no query of the list was active when
 * the success was reported (the page was left while the action was out):
 * then the list's next read to land or fail, of any query under its key,
 * ends it.
 */
export interface PendingRead {
  succeededAt: number;
  listKey: QueryKey;
  reads: ReadonlySet<string> | typeof NEXT_READ;
}

/** See `PendingRead.reads`. */
export const NEXT_READ = "next read";

/**
 * What the query cache holds for a list when its success is reported: the
 * hashes of the queries under its key that are active and fetching (or,
 * offline, paused), which the success's own hook has just started, and
 * whether any query under its key holds data the success's hook marked
 * invalidated (one no view shows, so it was not read again).
 */
export interface ListReads {
  started: readonly string[];
  invalidatedData: boolean;
}

/** Every list's pending read under one QueryClient, by list (`listId`). */
export type PendingReads = ReadonlyMap<string, PendingRead>;

/**
 * THE rule for a view that acts on a list it reads (issues #1782, #1799): it
 * is waiting for the read after its own action, so its controls must not act
 * on what it shows, exactly when the list has a pending read (`PendingRead`:
 * a success whose read has not ended) AND the data the view shows was stored
 * no later than that success (`dataUpdatedAt <= succeededAt`; the same
 * millisecond counts as before).
 *
 * The pending read lives outside the page (`PendingReads`, one per
 * QueryClient), so it outlives the page: a page left and entered again while
 * the read is out shows the old rows held, and so does a page left while the
 * action was out, whose list is read when it is shown again (`NEXT_READ`).
 * It is the list's, not one query's: every query under the list's key (any
 * page, sort, or filter) shows its rows held while it shows data from before
 * the success, so a page or filter change before the read ends holds the
 * rows it shows (the previous page's, kept while the next one loads, or a
 * cached page from before the success) until that data is replaced or the
 * read ends. The read ends when every read the success started has landed,
 * failed, or left the cache (or, for `NEXT_READ`, when the list's next read
 * lands or fails); then there is no pending read, and nothing waits: not a
 * later page or filter change, not a window-focus or reconnect refetch, not
 * another component's invalidation, and not the read after a failed one (the
 * page shows its load error, its rows stay as they were and act; a later
 * read that lands replaces them).
 */
export function isWaitingForRead(query: ReadableQuery, pending: PendingRead | undefined): boolean {
  return pending !== undefined && query.dataUpdatedAt <= pending.succeededAt;
}

/**
 * The list's success, reported at `succeededAt`: pending until the reads it
 * started settle (`reads.started`); with none started but data under the
 * list's key left invalidated, pending until the list's next read settles
 * (`NEXT_READ`); with neither (the hook waited for its read, so the data is
 * already new) nothing is pending. A later success replaces an earlier one's
 * pending read.
 */
export function afterSuccess(
  state: PendingReads,
  listId: string,
  listKey: QueryKey,
  succeededAt: number,
  reads: ListReads,
): PendingReads {
  const next = new Map(state);
  if (reads.started.length > 0) next.set(listId, { succeededAt, listKey, reads: new Set(reads.started) });
  else if (reads.invalidatedData) next.set(listId, { succeededAt, listKey, reads: NEXT_READ });
  else next.delete(listId);
  return next;
}

/** How a query's read settled: it stored data or an error, or the query left the cache. */
export type ReadOutcome = "landed" | "failed" | "removed";

/**
 * A read settled (`ReadOutcome`) on the query `queryHash` keyed `queryKey`.
 * A list's pending read with started reads ends when every one of them has
 * settled; one waiting for the `NEXT_READ` ends when any query under its key
 * lands or fails (a query that merely leaves the cache was not read).
 */
export function afterRead(
  state: PendingReads,
  queryHash: string,
  queryKey: QueryKey,
  outcome: ReadOutcome,
): PendingReads {
  let next: Map<string, PendingRead> | null = null;
  for (const [listId, pending] of state) {
    if (pending.reads === NEXT_READ) {
      if (outcome === "removed" || !partialMatchKey(queryKey, pending.listKey)) continue;
      next ??= new Map(state);
      next.delete(listId);
      continue;
    }
    if (!pending.reads.has(queryHash)) continue;
    next ??= new Map(state);
    const reads = new Set(pending.reads);
    reads.delete(queryHash);
    if (reads.size === 0) next.delete(listId);
    else next.set(listId, { ...pending, reads });
  }
  return next ?? state;
}

/** How a query cache event settles the query's read, or null when it does not (see `afterRead`). */
export function readOutcome(event: QueryCacheNotifyEvent): ReadOutcome | null {
  if (event.type === "removed") return "removed";
  if (event.type !== "updated") return null;
  if (event.action.type === "success") return "landed";
  if (event.action.type === "error") return "failed";
  return null;
}

/** The pending reads of one QueryClient, kept in step with its query cache. */
class PendingReadStore {
  private state: PendingReads = new Map();
  private readonly listeners = new Set<() => void>();
  private stopWatching: (() => void) | null = null;

  constructor(private readonly queryClient: QueryClient) {}

  subscribe = (listener: () => void) => {
    this.listeners.add(listener);
    return () => {
      this.listeners.delete(listener);
    };
  };

  snapshot = () => this.state;

  succeeded(listId: string, listKey: QueryKey) {
    const queries = this.queryClient.getQueryCache().findAll({ queryKey: listKey });
    const reads: ListReads = {
      started: queries
        .filter((query: Query) => query.isActive() && query.state.fetchStatus !== "idle")
        .map((query: Query) => query.queryHash),
      invalidatedData: queries.some((query: Query) => query.state.data !== undefined && query.state.isInvalidated),
    };
    this.set(afterSuccess(this.state, listId, listKey, Date.now(), reads));
  }

  private set(next: PendingReads) {
    if (next === this.state) return;
    this.state = next;
    if (next.size > 0 && this.stopWatching === null) {
      this.stopWatching = this.queryClient.getQueryCache().subscribe((event) => {
        const outcome = readOutcome(event);
        if (outcome !== null) {
          this.set(afterRead(this.state, event.query.queryHash, event.query.queryKey, outcome));
        }
      });
    } else if (next.size === 0 && this.stopWatching !== null) {
      this.stopWatching();
      this.stopWatching = null;
    }
    this.listeners.forEach((listener) => listener());
  }
}

// One store per QueryClient: the app has one, and each test makes its own,
// so a test never sees another test's pending reads.
const stores = new WeakMap<QueryClient, PendingReadStore>();

function storeFor(queryClient: QueryClient): PendingReadStore {
  let store = stores.get(queryClient);
  if (!store) {
    store = new PendingReadStore(queryClient);
    stores.set(queryClient, store);
  }
  return store;
}

/**
 * The classes a held control adds so it looks unavailable while it waits.
 * `aria-disabled` makes assistive technology announce it as unavailable.
 */
export const HELD_CONTROL_CLASS = "aria-disabled:opacity-50 aria-disabled:cursor-not-allowed";

/** A control's held props: see `ReadAfterAction.hold`. */
export interface HeldControlProps<E> {
  "aria-disabled": true | undefined;
  onClick: (event: E) => void;
}

/**
 * The props for a control that must not act while `held`: `aria-disabled`,
 * never `disabled`, so a control that holds focus keeps it (the precedent is
 * LoadError's Retry and the notification bell's Delete), and a click, which
 * Enter and Space also send, that does nothing while held: the handler is not
 * called, and the click neither reaches an ancestor's handler (a row that
 * opens on a click) nor does a default action, as a `disabled` control's
 * click would not. The control adds `HELD_CONTROL_CLASS` to look unavailable.
 */
export function holdControl<E extends MouseEvent<HTMLElement>>(
  held: boolean,
  onClick: (event: E) => void,
): HeldControlProps<E> {
  return {
    "aria-disabled": held || undefined,
    onClick: (event) => {
      if (!held) {
        onClick(event);
        return;
      }
      event.preventDefault();
      event.stopPropagation();
    },
  };
}

export interface ReadAfterAction {
  /** `isWaitingForRead` for the query the page shows and its list's pending read. */
  waiting: boolean;
  /** Report that an action on the list succeeded: call it when the mutation has resolved. */
  succeeded: () => void;
  /** `holdControl(waiting, onClick)`: the props for a control that acts on the list. */
  hold: <E extends MouseEvent<HTMLElement>>(onClick: (event: E) => void) => HeldControlProps<E>;
}

/**
 * The ONE helper a list page uses to keep its controls from acting on the
 * rows it showed before its own action succeeded (see `isWaitingForRead`).
 * The page passes the query it shows and `listKey`, the key its actions'
 * hooks read again on a success (the key prefix they invalidate, under which
 * every page, sort, and filter of the list is kept); it calls `succeeded()`
 * after each action that changes rows it shows, and spreads `hold(onClick)`
 * on each control that acts on a row (or passes `waiting` where a control is
 * replaced rather than held, as a transfer list shows Loading). Two lists on
 * one page that share a key but whose actions are separate (a group's
 * devices and its user groups) pass different `part` names, so one list's
 * success does not hold the other.
 */
export function useReadAfterAction(query: ReadableQuery, listKey: QueryKey, part = ""): ReadAfterAction {
  const queryClient = useQueryClient();
  const store = storeFor(queryClient);
  const pendingReads = useSyncExternalStore(store.subscribe, store.snapshot, store.snapshot);
  const listId = `${hashKey(listKey)}#${part}`;
  const waiting = isWaitingForRead(query, pendingReads.get(listId));
  return {
    waiting,
    succeeded: () => store.succeeded(listId, listKey),
    hold: (onClick) => holdControl(waiting, onClick),
  };
}
