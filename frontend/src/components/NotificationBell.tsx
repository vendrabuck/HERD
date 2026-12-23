import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useAuthStore } from "@/stores/authStore";
import {
  useDeleteNotification,
  useMarkAllNotificationsRead,
  useMarkNotificationRead,
  useNotifications,
  useUnreadCount,
  type Notification,
} from "@/api/notifications";
import { removalFailureText } from "@/lib/removalOutcome";
import { isPlainObject, loadState, noItems } from "@/lib/loadState";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";

const DELETE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the notification may have been deleted. Check the list before trying again.";
const MARK_READ_ANSWER_LOST_TEXT =
  "No usable answer came back, so the notification may have been marked read. Check the list before trying again.";
const MARK_ALL_READ_ANSWER_LOST_TEXT =
  "No usable answer came back, so the notifications may have been marked read. Check the list before trying again.";

/**
 * `isValid` for the list read: every row is a JSON object. An answer holding a
 * row that is not (a null, a string, a number, a list) is a failed read, like
 * one with no items list, so neither the panel nor `listShowsUnread` reaches a
 * row it cannot read; the bell sits outside every route's error boundary.
 */
function rowsAreObjects(page: { items: unknown[] }): boolean {
  return Array.isArray(page?.items) && page.items.every(isPlainObject);
}

function formatRelative(iso: string): string {
  const then = new Date(iso).getTime();
  const now = Date.now();
  const secs = Math.max(1, Math.floor((now - then) / 1000));
  if (secs < 60) return `${secs}s ago`;
  const mins = Math.floor(secs / 60);
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.floor(mins / 60);
  if (hours < 24) return `${hours}h ago`;
  const days = Math.floor(hours / 24);
  return `${days}d ago`;
}

export function NotificationBell() {
  const navigate = useNavigate();
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  const [open, setOpen] = useState(false);
  // The failure of the latest bell action, shown in the open panel. An action
  // clears it when it starts and sets it when it fails, so it always belongs
  // to the newest failure; closing the panel clears it. A failure that lands
  // after the panel closed is shown when it opens again.
  const [actionError, setActionError] = useState<string | null>(null);
  const panelRef = useRef<HTMLDivElement | null>(null);
  // The count goes through the same decision as the list (INTEG-UI-1): until
  // a read succeeds there is no count, and a read that failed before any
  // succeeded shows the unavailable marker, never what zero shows. A read
  // that fails after one succeeded keeps the last count.
  const countQuery = useUnreadCount(isAuthenticated);
  const countState = loadState(countQuery);
  const unreadCount = countQuery.data ?? 0;
  const countUnavailable = countState === "error";
  const listQuery = useNotifications({ limit: 20 }, isAuthenticated);
  const { data: list, refetch: refetchList } = listQuery;
  const listState = loadState(listQuery, noItems, rowsAreObjects);
  // Mark all read is offered when either read shows something unread: a
  // count above zero, or an unread row in the list shown (INTEG-UI-4). Only
  // a "loaded" list is read here, so every row is an object (rowsAreObjects).
  const listShowsUnread = listState === "loaded" && !!list && list.items.some((n) => !n.read_at);
  const somethingUnread = unreadCount > 0 || listShowsUnread;
  // The notifications whose Delete is out, or was taken by the server: a
  // repeat click is ignored and the row's Delete reads as disabled. A taken
  // delete keeps its id, since its row leaves only with the next list read; a
  // failed one releases it so it can be tried again.
  const deletingRef = useRef(new Set<string>());
  const [deletingIds, setDeletingIds] = useState<ReadonlySet<string>>(() => new Set());
  const markRead = useMarkNotificationRead();
  const markAll = useMarkAllNotificationsRead();
  const del = useDeleteNotification();

  useEffect(() => {
    if (!open) return;
    const onClick = (e: MouseEvent) => {
      if (panelRef.current && !panelRef.current.contains(e.target as Node)) {
        setOpen(false);
        setActionError(null);
      }
    };
    document.addEventListener("mousedown", onClick);
    return () => document.removeEventListener("mousedown", onClick);
  }, [open]);

  useEffect(() => {
    if (open) refetchList();
  }, [open, refetchList]);

  // Every action is awaited through mutateAsync, so each call's own failure
  // is caught (a mutate callback fires only for the latest call on a hook).
  // The hooks read the list and the unread count again whatever the outcome.
  // It resolves true when the server took the action.
  const runAction = async (request: () => Promise<unknown>, lostText: string, fallback: string) => {
    setActionError(null);
    try {
      await request();
      return true;
    } catch (err: unknown) {
      setActionError(removalFailureText(err, lostText, fallback));
      return false;
    }
  };

  const handleItemClick = (n: Notification) => {
    if (!n.read_at) {
      void runAction(
        () => markRead.mutateAsync(n.id),
        MARK_READ_ANSWER_LOST_TEXT,
        "Failed to mark the notification read",
      );
    }
  };

  const handleDelete = async (id: string) => {
    if (deletingRef.current.has(id)) return;
    deletingRef.current.add(id);
    setDeletingIds(new Set(deletingRef.current));
    const taken = await runAction(
      () => del.mutateAsync(id),
      DELETE_ANSWER_LOST_TEXT,
      "Failed to delete notification",
    );
    if (!taken) {
      deletingRef.current.delete(id);
      setDeletingIds(new Set(deletingRef.current));
    }
  };

  const handleMarkAllRead = () => {
    void runAction(
      () => markAll.mutateAsync(),
      MARK_ALL_READ_ANSWER_LOST_TEXT,
      "Failed to mark all notifications read",
    );
  };

  const togglePanel = () => {
    if (open) setActionError(null);
    setOpen(!open);
  };

  if (!isAuthenticated) return null;

  return (
    <div className="relative" ref={panelRef}>
      <button
        type="button"
        aria-label={countUnavailable ? "Notifications, unread count unavailable" : "Notifications"}
        onClick={togglePanel}
        className="relative text-sm text-gray-400 hover:text-white px-2 py-1 rounded hover:bg-gray-700 transition-colors"
      >
        <span aria-hidden className="inline-block w-5 h-5 align-middle">
          <svg viewBox="0 0 20 20" fill="currentColor" className="w-5 h-5">
            <path d="M10 2a6 6 0 00-6 6v3.586l-.707.707A1 1 0 004 14h12a1 1 0 00.707-1.707L16 11.586V8a6 6 0 00-6-6zm0 16a2 2 0 01-2-2h4a2 2 0 01-2 2z" />
          </svg>
        </span>
        {unreadCount > 0 && (
          <span className="absolute -top-0.5 -right-0.5 text-[10px] font-bold bg-red-500 text-white rounded-full px-1.5 min-w-[18px] text-center leading-4">
            {unreadCount > 99 ? "99+" : unreadCount}
          </span>
        )}
        {countUnavailable && (
          // Neutral, not the red count badge: nothing is known to be unread.
          // The button's name carries the meaning; the title is for the pointer.
          <span
            aria-hidden
            title="Unread count unavailable"
            className="absolute -top-0.5 -right-0.5 text-[10px] font-bold bg-gray-100 text-gray-700 rounded-full px-1.5 min-w-[18px] text-center leading-4"
          >
            ?
          </span>
        )}
      </button>

      {open && (
        <div className="absolute right-0 top-full mt-2 w-96 bg-white rounded shadow-lg z-50 text-gray-900 border border-gray-200">
          <div className="flex items-center justify-between px-4 py-2 border-b border-gray-200">
            <span className="font-semibold text-sm">Notifications</span>
            <div className="flex items-center gap-2">
              <button
                type="button"
                disabled={!somethingUnread || markAll.isPending}
                onClick={handleMarkAllRead}
                className="text-xs text-gray-600 hover:text-gray-900 disabled:opacity-40"
              >
                Mark all read
              </button>
              <button
                type="button"
                onClick={() => {
                  setOpen(false);
                  setActionError(null);
                  navigate("/settings");
                }}
                className="text-xs text-gray-600 hover:text-gray-900"
              >
                Settings
              </button>
            </div>
          </div>
          {actionError && (
            <p
              role="alert"
              className="px-4 py-2 text-xs text-red-700 bg-red-50 border-b border-red-100 break-words"
            >
              {actionError}
            </p>
          )}
          <div className="max-h-96 overflow-y-auto">
            <LoadErrorNotice
              what="notifications"
              query={listQuery}
              isEmpty={noItems}
              isValid={rowsAreObjects}
              className="m-2"
            />
            {listState === "loading" && (
              <p role="status" className="p-6 text-center text-sm text-gray-500">
                Loading notifications...
              </p>
            )}
            {listState === "error" && (
              <LoadError
                what="notifications"
                error={listQuery.error}
                onRetry={() => void listQuery.refetch()}
                retrying={listQuery.isFetching}
                className="m-2"
              />
            )}
            {listState === "empty" && (
              <div className="p-6 text-center text-sm text-gray-500">
                No notifications yet.
              </div>
            )}
            {listState === "loaded" && list && (
              // Each row holds two sibling buttons, never one inside the other
              // (issue #1076): the notification itself (marks it read) and its
              // Delete, so both are separate keyboard stops with their own names.
              <ul>
                {list.items.map((n) => (
                  <li
                    key={n.id}
                    className={`flex items-start gap-3 px-4 py-3 border-b border-gray-100 hover:bg-gray-50 transition-colors ${
                      n.read_at ? "bg-white" : "bg-blue-50"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => handleItemClick(n)}
                      className="flex-1 min-w-0 text-left"
                    >
                      {/* Spans, not divs: a button holds phrasing content only. */}
                      <span className="block text-sm font-medium text-gray-900">{n.title}</span>
                      {/* A body may hold a purpose, which is any text (issue #2153). */}
                      <span className={`block text-xs text-gray-600 mt-0.5 ${BREAK_ANYWHERE_CLASS}`}>{n.body}</span>
                      <span className="block text-[11px] text-gray-400 mt-1">
                        {formatRelative(n.created_at)}
                      </span>
                    </button>
                    <button
                      type="button"
                      aria-label="Delete notification"
                      aria-disabled={deletingIds.has(n.id) || undefined}
                      onClick={() => void handleDelete(n.id)}
                      className="text-gray-400 hover:text-red-500 text-sm aria-disabled:opacity-40 aria-disabled:hover:text-gray-400"
                    >
                      x
                    </button>
                  </li>
                ))}
              </ul>
            )}
          </div>
        </div>
      )}
    </div>
  );
}
