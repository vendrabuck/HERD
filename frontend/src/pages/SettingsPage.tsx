import { useEffect } from "react";
import toast from "react-hot-toast";
import { useCurrentUser, useUpdateMyProfile } from "@/api/auth";
import { ProfileForm } from "@/components/profile/ProfileForm";
import { PROFILE_ANSWER_LOST_TEXT, profileRefusalText } from "@/lib/profileEdit";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { isPlainObject, loadState } from "@/lib/loadState";
import { REFUSES_WITH_4XX_ONLY, toastWriteFailure } from "@/lib/removalOutcome";
import type { ProfileUpdate } from "@/types/auth.types";
import {
  useNotificationPreferences,
  useUpdateNotificationPreferences,
} from "@/api/notifications";
import { useUnsavedSwitches } from "@/hooks/useUnsavedSwitches";
import type { NotificationChanges } from "@/lib/notificationChanges";

const SAVE_ANSWER_LOST_TOAST_ID = "notification-settings-save-answer-lost";

// Removed, not dismissed: a dismissed toast fades out for a second, and the next failure
// would reuse its element with the same text, which a screen reader does not read again.
const takeDownSaveFailure = () => toast.remove(SAVE_ANSWER_LOST_TOAST_ID);

/**
 * Says that a save of the notification settings failed. Notifications answers 503 also when
 * user-profile stored the save and its answer was lost (INTEG-PREFS-3), so only a 4xx says
 * that nothing was stored.
 */
const toastSaveFailure = (err: unknown) =>
  toastWriteFailure(
    err,
    "No usable answer came back, so your changes may or may not have been saved. Check your choices in Settings, then save again.",
    "Failed to save preferences",
    REFUSES_WITH_4XX_ONLY,
    undefined,
    SAVE_ANSWER_LOST_TOAST_ID,
  );

const EVENT_LABELS: Array<{ key: string; label: string }> = [
  { key: "reservation.created", label: "Reservation confirmed" },
  { key: "reservation.updated", label: "Reservation updated" },
  { key: "reservation.cancelled", label: "Reservation cancelled" },
  { key: "reservation.completed", label: "Reservation completed" },
  { key: "reservation.expiring_soon", label: "Reservation expiring soon" },
  { key: "reservation.failed", label: "Reservation failed" },
  { key: "reservation.wiring_refused", label: "Wiring not set up" },
  { key: "device.health_transition", label: "Device health changes" },
];

const OUTBOUND_CHANNELS: Array<{
  key: "email" | "chat" | "webhook";
  label: string;
  hint: string;
}> = [
  {
    key: "email",
    label: "Email",
    hint: "Send notifications to your contact email, or to your sign-in email when none is set.",
  },
  { key: "chat", label: "Chat", hint: "Post notifications to the configured chat channel." },
  { key: "webhook", label: "Webhook", hint: "POST notifications to the configured webhook." },
];

/**
 * The caller's own profile (issue #1252): name, contact email, phone. A save
 * replaces the cached current user (useUpdateMyProfile), which remounts the
 * form through its key with the saved values as the new baseline.
 */
function ProfileSection() {
  const userQuery = useCurrentUser();
  const { data: user } = userQuery;
  const update = useUpdateMyProfile();

  const handleSave = async (profile: ProfileUpdate) => {
    try {
      await update.mutateAsync(profile);
      toast.success("Profile saved");
    } catch (err) {
      toastWriteFailure(err, PROFILE_ANSWER_LOST_TEXT, profileRefusalText);
    }
  };

  return (
    <section
      aria-labelledby="settings-profile-heading"
      className="bg-white rounded border border-gray-200 p-4 mb-4"
    >
      <h2 id="settings-profile-heading" className="text-base font-semibold mb-3">
        Profile
      </h2>
      <LoadErrorNotice
        what="your profile"
        query={userQuery}
        isValid={isPlainObject}
        className="mb-3"
      />
      {user && loadState(userQuery, undefined, isPlainObject) === "loaded" ? (
        <ProfileForm
          key={`${user.id}:${user.updated_at ?? ""}:${user.full_name}:${user.contact_email ?? ""}:${user.phone ?? ""}`}
          user={user}
          idPrefix="settings-profile"
          isPending={update.isPending}
          onSave={handleSave}
        />
      ) : loadState(userQuery, undefined, isPlainObject) === "error" ? (
        <LoadError
          what="your profile"
          error={userQuery.error}
          onRetry={() => void userQuery.refetch()}
          retrying={userQuery.isFetching}
        />
      ) : (
        <p className="text-sm text-gray-600">Loading profile...</p>
      )}
    </section>
  );
}

/**
 * Save on the Notifications card: sends `changes`, says how it went, and calls `saved`. The
 * message of a failure that stays goes with the next save, or when the page is left; a save
 * that fails after the page was left says so on the page shown then.
 */
function useSaveSwitches(changes: NotificationChanges, saved: () => void) {
  const update = useUpdateNotificationPreferences();
  useEffect(() => takeDownSaveFailure, []);

  const handleSave = async () => {
    takeDownSaveFailure();
    try {
      await update.mutateAsync(changes);
      saved();
      toast.success("Preferences saved");
    } catch (err) {
      toastSaveFailure(err);
    }
  };

  return { handleSave, isSaving: update.isPending };
}

export function SettingsPage() {
  const prefsQuery = useNotificationPreferences();
  const { data: prefs } = prefsQuery;
  const prefsState = loadState(prefsQuery, undefined, isPlainObject);
  const { changes, shown, set, saved } = useUnsavedSwitches(prefs);
  const { handleSave, isSaving } = useSaveSwitches(changes, saved);

  // The whole page waits for the preferences, as it did before the Profile
  // section existed: the Settings heading appearing means the Notifications
  // section is there too, which the Selenium settings tests rely on.
  if (prefsState === "loading") {
    return <div className="p-6 text-sm text-gray-600">Loading preferences...</div>;
  }

  return (
    // The app shell clips the Outlet (AppLayout: flex-1 overflow-hidden), so the
    // page owns its scroll container like every other content page (#1260).
    <div className="h-full overflow-y-auto">
      <div className="p-6 max-w-2xl">
        <h1 className="text-xl font-semibold mb-4">Settings</h1>

        <ProfileSection />

        <section className="bg-white rounded border border-gray-200 p-4">
          <h2 className="text-base font-semibold mb-3">Notifications</h2>

          {/* Issue #1320: preferences that never loaded show no checkboxes and
              no Save, so a save cannot replace the stored choices with the
              defaults. */}
          <LoadErrorNotice
            what="your notification preferences"
            query={prefsQuery}
            isValid={isPlainObject}
            className="mb-3"
          />
          {prefsState === "error" ? (
            <LoadError
              what="your notification preferences"
              error={prefsQuery.error}
              onRetry={() => void prefsQuery.refetch()}
              retrying={prefsQuery.isFetching}
            />
          ) : (
            <>
              <div className="mb-4">
                <label className="flex items-center gap-2 text-sm">
                  <input
                    type="checkbox"
                    checked={shown("channels", "in_app")}
                    disabled={isSaving}
                    onChange={(e) => set("channels", "in_app", e.target.checked)}
                  />
                  <span>Show in-app notifications</span>
                </label>
                <p className="text-xs text-gray-500 mt-1">
                  Disable to stop the bell from showing new items. Existing notifications remain visible
                  until you clear them.
                </p>
              </div>

              <div className="mb-4">
                <div className="text-sm font-medium mb-2">Outbound channels</div>
                <p className="text-xs text-gray-500 mb-2">
                  Off by default. Enable to also receive notifications outside the app. Transport is
                  configured by your administrator; a channel does nothing until both you opt in and the
                  transport is set up.
                </p>
                <div className="space-y-2">
                  {OUTBOUND_CHANNELS.map(({ key, label, hint }) => (
                    <div key={key}>
                      <label className="flex items-center gap-2 text-sm">
                        <input
                          type="checkbox"
                          checked={shown("channels", key)}
                          disabled={isSaving}
                          onChange={(e) => set("channels", key, e.target.checked)}
                        />
                        <span>{label}</span>
                      </label>
                      <p className="text-xs text-gray-500 ml-6">{hint}</p>
                    </div>
                  ))}
                </div>
              </div>

              <div className="mb-4">
                <div className="text-sm font-medium mb-2">Notify me about</div>
                <div className="space-y-1">
                  {EVENT_LABELS.map(({ key, label }) => (
                    <label key={key} className="flex items-center gap-2 text-sm">
                      <input
                        type="checkbox"
                        checked={shown("events", key)}
                        disabled={isSaving}
                        onChange={(e) => set("events", key, e.target.checked)}
                      />
                      <span>{label}</span>
                    </label>
                  ))}
                </div>
              </div>

              <button
                type="button"
                onClick={handleSave}
                disabled={isSaving}
                className="text-sm px-3 py-1.5 rounded bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50"
              >
                {isSaving ? "Saving..." : "Save"}
              </button>
            </>
          )}
        </section>
      </div>
    </div>
  );
}
