import { useSyncExternalStore } from "react";
import { useQueryClient, type QueryClient } from "@tanstack/react-query";

const RESERVATIONS_KEY = ["reservations"] as const;
const NONE: ReadonlySet<string> = new Set();

/** The locked reservation ids of one QueryClient, with the listeners that render them. */
class ReservationLockStore {
  private locked: ReadonlySet<string> = NONE;
  private readonly listeners = new Set<() => void>();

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
    if (!ids.some((id) => this.locked.has(id))) return;
    const next = new Set(this.locked);
    ids.forEach((id) => next.delete(id));
    this.set(next);
  }
}

// One store per QueryClient: the app has one, and each test makes its own,
// so a test never sees another test's locks.
const stores = new WeakMap<QueryClient, ReservationLockStore>();

function storeFor(queryClient: QueryClient): ReservationLockStore {
  let store = stores.get(queryClient);
  if (!store) {
    store = new ReservationLockStore();
    stores.set(queryClient, store);
  }
  return store;
}

export interface ReservationLocks {
  /** The reservation's Cancel or Release (from any control) was sent and the views have not caught up. */
  isLocked: (id: string) => boolean;
  /** Lock the ids that are not locked yet and return them: the ones an action may be sent for. */
  lock: (ids: readonly string[]) => string[];
  /** The action was not done, or may not have been (refused, or no usable answer): it can be tried again. */
  unlock: (ids: readonly string[]) => void;
  /**
   * The action succeeded: keep the ids locked until every active reservation
   * read has landed (or failed), then unlock them. The success's own hook has
   * already started those reads when this is called, so the reads waited for
   * started after the server's answer arrived.
   */
  holdUntilRead: (ids: readonly string[]) => void;
  /**
   * Send one reservation's action under the lock: nothing is sent when it is
   * already locked (false); on a success it stays locked until the reads land
   * (`holdUntilRead`, true); on a failure it is unlocked at once (false). The
   * action's own hook shows the outcome.
   */
  send: (id: string, action: () => Promise<unknown>) => Promise<boolean>;
}

/**
 * THE lock on a reservation's Cancel and Release (issue #1799), shared by
 * every control that can send one under the same QueryClient: the
 * Reservations page's row buttons and bulk actions, and the detail modal,
 * which the Reservations page and the calendar both open. The lock belongs to
 * the reservation, not to the control that sent the action, so a Release sent
 * from the modal holds the row's Release and the other way round.
 *
 * A reservation is locked from the moment its action is sent until either the
 * action fails (refused, or no usable answer: unlocked at once, so it can be
 * tried again; the user was told to check the list), or it succeeded and the
 * reservation reads active at that moment (the list, the calendar, the by-id
 * read) have landed or failed. A read that lands while the action is still out
 * (the list's poll) does not unlock it.
 */
export function useReservationLocks(): ReservationLocks {
  const queryClient = useQueryClient();
  const store = storeFor(queryClient);
  const locked = useSyncExternalStore(store.subscribe, store.snapshot, store.snapshot);
  const holdUntilRead = (ids: readonly string[]) => {
    void queryClient
      .refetchQueries({ queryKey: RESERVATIONS_KEY, type: "active" }, { cancelRefetch: false })
      .then(() => store.unlock(ids));
  };
  return {
    isLocked: (id) => locked.has(id),
    lock: (ids) => store.lock(ids),
    unlock: (ids) => store.unlock(ids),
    holdUntilRead,
    send: async (id, action) => {
      if (store.lock([id]).length === 0) return false;
      try {
        await action();
      } catch {
        store.unlock([id]);
        return false;
      }
      holdUntilRead([id]);
      return true;
    },
  };
}
