import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import apiClient, { rejectOnAbort, withClientTimeout } from "./client";
import { PREFERENCES_TIMEOUT_MS } from "./userProfile";

export interface Notification {
  id: string;
  user_id: string;
  event_type: string;
  title: string;
  body: string;
  data: Record<string, unknown>;
  read_at: string | null;
  created_at: string;
}

export interface NotificationList {
  items: Notification[];
  total: number;
  unread: number;
}

export interface NotificationChannels {
  in_app: boolean;
  email: boolean;
  chat: boolean;
  webhook: boolean;
}

export interface NotificationPreferences {
  channels: NotificationChannels;
  events: Record<string, boolean>;
}

/** A save changes the channels and events it names and no others (INTEG-PREFS-5). */
export interface NotificationPreferencesUpdate {
  channels?: Partial<NotificationChannels>;
  events?: Record<string, boolean>;
}

export interface UnreadCount {
  count: number;
}

export interface MarkAllReadResponse {
  updated: number;
}

export async function fetchNotifications(params?: {
  limit?: number;
  offset?: number;
  unread_only?: boolean;
}): Promise<NotificationList> {
  const resp = await apiClient.get<NotificationList>("/notifications/notifications", {
    params,
  });
  return resp.data;
}

/**
 * The unread count. The service answers a SQL count, so a usable `count` is a
 * non-negative safe integer; any other answer (no body, a missing field, a
 * string, a null, a negative, a fraction, a number past
 * `Number.MAX_SAFE_INTEGER` or one that parsed to Infinity) rejects like a
 * failed request, so the bell reads it as a count it could not read, never as
 * zero (INTEG-UI-1).
 */
export async function fetchUnreadCount(): Promise<number> {
  const resp = await apiClient.get<unknown>("/notifications/notifications/unread-count");
  const count = (resp.data as Partial<UnreadCount> | null | undefined)?.count;
  if (!Number.isSafeInteger(count) || (count as number) < 0) {
    throw new TypeError("an unread-count answer has no count that is a whole number of zero or more");
  }
  return count as number;
}

export async function markNotificationRead(id: string): Promise<Notification> {
  const resp = await apiClient.patch<Notification>(`/notifications/notifications/${id}/read`);
  return resp.data;
}

export async function markAllNotificationsRead(): Promise<number> {
  const resp = await apiClient.post<MarkAllReadResponse>(
    "/notifications/notifications/read-all",
  );
  return resp.data.updated;
}

export async function deleteNotification(id: string): Promise<void> {
  await apiClient.delete(`/notifications/notifications/${id}`);
}

export async function fetchNotificationPreferences(): Promise<NotificationPreferences> {
  const resp = await apiClient.get<NotificationPreferences>(
    "/notifications/notifications/preferences",
  );
  return resp.data;
}

export async function updateNotificationPreferences(
  body: NotificationPreferencesUpdate,
): Promise<NotificationPreferences> {
  // Bounded like the list settings save, which writes the same row: the Settings page holds
  // its switches until this ends. The signal does not reach the wait on a token refresh
  // after a 401, so that wait is raced against the bound.
  const resp = await withClientTimeout(PREFERENCES_TIMEOUT_MS, (signal) =>
    Promise.race([
      apiClient.put<NotificationPreferences>("/notifications/notifications/preferences", body, {
        signal,
      }),
      rejectOnAbort(signal),
    ]),
  );
  return resp.data;
}

// --- React Query hooks ---

export function useUnreadCount(enabled: boolean = true, intervalMs: number = 30_000) {
  return useQuery({
    queryKey: ["notifications", "unread-count"],
    queryFn: fetchUnreadCount,
    enabled,
    refetchInterval: enabled ? intervalMs : false,
    staleTime: 5_000,
  });
}

export function useNotifications(
  params?: { limit?: number; unread_only?: boolean },
  enabled: boolean = true,
) {
  return useQuery({
    queryKey: ["notifications", "list", params ?? {}],
    queryFn: () => fetchNotifications(params),
    enabled,
  });
}

export function useMarkNotificationRead() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: markNotificationRead,
    // Whatever the outcome, the list and the unread count are read again: a
    // refusal leaves them as stored, and a failure with no usable answer may
    // have changed them (INTEG-UI-10). Not awaited, so the caller hears the
    // outcome without waiting for those reads.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["notifications"] });
    },
  });
}

export function useMarkAllNotificationsRead() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: markAllNotificationsRead,
    // Whatever the outcome, the list and the unread count are read again: a
    // refusal leaves them as stored, and a failure with no usable answer may
    // have changed them (INTEG-UI-10). Not awaited, so the caller hears the
    // outcome without waiting for those reads.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["notifications"] });
    },
  });
}

export function useDeleteNotification() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: deleteNotification,
    // Whatever the outcome, the list and the unread count are read again: a
    // refusal leaves them as stored, and a failure with no usable answer may
    // have changed them (INTEG-UI-10). Not awaited, so the caller hears the
    // outcome without waiting for those reads.
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ["notifications"] });
    },
  });
}

const PREFERENCES_KEY = ["notifications", "preferences"];

export function useNotificationPreferences() {
  return useQuery({
    queryKey: PREFERENCES_KEY,
    queryFn: fetchNotificationPreferences,
  });
}

export function useUpdateNotificationPreferences() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: updateNotificationPreferences,
    // Never paused for the network: a paused save would hold the page without end and go
    // out later, unasked, over what another tab stored meanwhile.
    networkMode: "always",
    onSuccess: async (data) => {
      // A read still out may have been answered before the save: it must not replace
      // what the save says is stored.
      await queryClient.cancelQueries({ queryKey: PREFERENCES_KEY });
      queryClient.setQueryData(PREFERENCES_KEY, data);
    },
    // A failure with no usable answer may follow a save that was stored: the page reads
    // what is stored again, without making the message wait.
    onError: () => {
      void queryClient.invalidateQueries({ queryKey: PREFERENCES_KEY });
    },
  });
}
