import { useState, useEffect, useMemo, useRef } from "react";
import { Link } from "react-router-dom";
import toast from "react-hot-toast";
import { TOAST_CLEARANCE_CLASS } from "@/lib/toastClearance";
import {
  CONFIG_SAVE_REFUSED_TOAST,
  configChangeFirst,
  configChangePasswordErrorText,
  configSessionEnded,
  configSaveRefusalText,
  errorDetail,
  loginRetryAfterSeconds,
  loginRetryAfterText,
} from "@/lib/errors";
import { ArrowLeft, Eye, EyeOff, ChevronDown, ChevronRight } from "lucide-react";
import { AuthorCredit } from "@/components/layout/AuthorCredit";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { isPlainObject, loadState } from "@/lib/loadState";
import { useConfigStore } from "@/stores/configStore";
import { configPasswordLengthOk } from "@/lib/configPassword";
import {
  answerWasLost,
  lastRestartHeading,
  readOnOpen,
  readWithin,
  waitForRestart,
  RESTART_FOLLOW_LOST_TEXT,
  RESTART_RESULT_HEADING,
  RESTART_NOT_STARTED_TEXT,
  RESTART_TIMED_OUT_TEXT,
  RESTART_UNREADABLE_TEXT,
  type RestartOutcome,
} from "@/lib/configRestart";
import {
  fetchLastRestart,
  useConfigLogin,
  useChangeConfigPassword,
  useConfigSchema,
  useConfigSettings,
  useConfigStatus,
  useSaveConfigSettings,
  useApplyConfig,
  type ConfigField,
  type ConfigStatus,
  type RestartResult,
} from "@/api/config";
import { answerLostText, toastWriteFailure } from "@/lib/removalOutcome";

const SIGN_IN_ANSWER_LOST_TEXT = "No usable answer came back from the config service. Try again.";
const PASSWORD_ANSWER_LOST_TEXT = answerLostText(
  "the config password may have been changed",
  "which password signs you in",
);
const SAVE_ANSWER_LOST_TEXT = answerLostText(
  "the configuration may have been saved; nothing was restarted",
  "the settings",
);
const RESTART_ANSWER_LOST_TEXT = answerLostText("the services may be restarting", "service health");

// -- Config Login --

// setTimeout takes a signed 32-bit delay; a longer one fires at once.
const MAX_TIMER_MS = 2_147_483_647;

function ConfigLogin() {
  const [password, setPassword] = useState("");
  const login = useConfigLogin();
  // Issue #1126: a 429 from the attempt limit (OPS-CONFIG-22) holds Sign in
  // for the Retry-After wait, since an attempt inside it is refused before
  // the password is even checked. A fresh object per refusal re-arms the
  // timer below.
  const [lockout, setLockout] = useState<{ seconds: number } | null>(null);

  useEffect(() => {
    if (!lockout) return;
    const handle = setTimeout(
      () => setLockout(null),
      Math.min(lockout.seconds * 1000, MAX_TIMER_MS),
    );
    return () => clearTimeout(handle);
  }, [lockout]);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (lockout) return;
    try {
      await login.mutateAsync(password);
    } catch (err) {
      const lockedText = loginRetryAfterText(err);
      if (lockedText === null) {
        toastWriteFailure(err, SIGN_IN_ANSWER_LOST_TEXT, () => "Invalid config password");
        return;
      }
      toast.error(lockedText);
      const seconds = loginRetryAfterSeconds(err);
      if (seconds !== null) setLockout({ seconds });
    }
  };

  return (
    <div className="w-full max-w-sm bg-white rounded-xl shadow-sm border border-gray-200 p-8">
      <div className="mb-6 text-center">
        <h1 className="text-2xl font-bold text-gray-900">HERD Configuration</h1>
        <p className="text-sm text-gray-500 mt-1">
          Enter the config password to continue
        </p>
      </div>
      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label
            htmlFor="config-password"
            className="block text-sm font-medium text-gray-700 mb-1"
          >
            Config Password
          </label>
          <input
            id="config-password"
            type="password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            placeholder="password"
          />
        </div>
        <button
          type="submit"
          disabled={login.isPending || lockout !== null}
          className="w-full bg-blue-600 text-white py-2 rounded-lg text-sm font-medium hover:bg-blue-700 disabled:opacity-50 transition-colors"
        >
          {login.isPending ? "Authenticating..." : "Sign in"}
        </button>
      </form>
      <p className="text-center text-sm text-gray-500 mt-4">
        <Link to="/login" className="text-blue-600 hover:underline font-medium">
          Back to login
        </Link>
      </p>
    </div>
  );
}

// -- Password Change --

function PasswordChange() {
  const [newPassword, setNewPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const changePassword = useChangeConfigPassword();
  const clearConfigToken = useConfigStore((s) => s.clearConfigToken);

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (newPassword !== confirmPassword) {
      toast.error("Passwords do not match");
      return;
    }
    // Characters are code points, as the server counts them (issue #1452).
    if (!configPasswordLengthOk(newPassword)) {
      toast.error("Password must be 8 to 32 characters");
      return;
    }
    try {
      await changePassword.mutateAsync(newPassword);
      toast.success("Config password changed");
    } catch (err) {
      if (configSessionEnded(err)) {
        toast.error(errorDetail(err, "Sign in again to change the password"));
        clearConfigToken();
        return;
      }
      // The server's own sentence for a refused password, else the generic text.
      toastWriteFailure(err, PASSWORD_ANSWER_LOST_TEXT, configChangePasswordErrorText);
    }
  };

  return (
    <div className="w-full max-w-sm bg-white rounded-xl shadow-sm border border-gray-200 p-8">
      <div className="mb-6 text-center">
        <h1 className="text-2xl font-bold text-gray-900">Change Config Password</h1>
        <p className="text-sm text-gray-500 mt-1">
          Choose a password of your own before configuring HERD
        </p>
      </div>
      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label
            htmlFor="new-password"
            className="block text-sm font-medium text-gray-700 mb-1"
          >
            New Password (8-32 characters)
          </label>
          {/* No minLength or maxLength on either input: they count UTF-16 units, and
              maxLength cuts a pasted value, so the bound is configPasswordLengthOk's
              code point count alone (issue #1452). */}
          <input
            id="new-password"
            type="password"
            required
            value={newPassword}
            onChange={(e) => setNewPassword(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            placeholder="password"
          />
        </div>
        <div>
          <label
            htmlFor="confirm-password"
            className="block text-sm font-medium text-gray-700 mb-1"
          >
            Confirm Password
          </label>
          <input
            id="confirm-password"
            type="password"
            required
            value={confirmPassword}
            onChange={(e) => setConfirmPassword(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            placeholder="password"
          />
        </div>
        <button
          type="submit"
          disabled={changePassword.isPending}
          className="w-full bg-blue-600 text-white py-2 rounded-lg text-sm font-medium hover:bg-blue-700 disabled:opacity-50 transition-colors"
        >
          {changePassword.isPending ? "Changing..." : "Change Password"}
        </button>
      </form>
      <p className="text-center text-sm mt-4">
        <button
          type="button"
          onClick={() => clearConfigToken()}
          className="text-gray-500 hover:text-gray-700"
        >
          Sign out
        </button>
      </p>
    </div>
  );
}

// -- Field Input --

function FieldInput({
  field,
  value,
  onChange,
}: {
  field: ConfigField;
  value: string | number | boolean;
  onChange: (val: string | number | boolean) => void;
}) {
  const [showSecret, setShowSecret] = useState(false);

  if (field.type === "dropdown" && field.options) {
    const selected = String(value ?? field.default ?? "");
    // A stored value the options do not list (LOG_LEVEL `debug` or `WARN`, which
    // the services accept, or one from before OPS-CONFIG-36) is shown as itself, so
    // the page shows what the services use. Only the field's current value gets an
    // option of its own, and every other pick is a listed option, so the only
    // unlisted value the page can send is the one it read.
    const unlisted = selected !== "" && !field.options.includes(selected);
    return (
      <select
        value={selected}
        onChange={(e) => onChange(e.target.value)}
        className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
      >
        <option value="">-- Select --</option>
        {unlisted && <option value={selected}>{selected}</option>}
        {field.options.map((opt) => (
          <option key={opt} value={opt}>
            {opt}
          </option>
        ))}
      </select>
    );
  }

  if (field.type === "boolean") {
    return (
      <label className="flex items-center gap-2 cursor-pointer">
        <input
          type="checkbox"
          checked={Boolean(value)}
          onChange={(e) => onChange(e.target.checked)}
          className="rounded border-gray-300"
        />
        <span className="text-sm text-gray-700">Enabled</span>
      </label>
    );
  }

  if (field.type === "number") {
    return (
      <input
        type="number"
        min={field.min}
        max={field.max}
        step={1}
        value={value === undefined || value === "" ? "" : Number(value)}
        onChange={(e) => onChange(e.target.value === "" ? "" : Number(e.target.value))}
        className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
      />
    );
  }

  if (field.type === "password") {
    return (
      <div className="relative">
        <input
          type={showSecret ? "text" : "password"}
          value={String(value ?? "")}
          onChange={(e) => onChange(e.target.value)}
          className="w-full border border-gray-300 rounded-lg px-3 py-2 pr-10 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          placeholder="password"
        />
        <button
          type="button"
          onClick={() => setShowSecret(!showSecret)}
          className="absolute right-2 top-1/2 -translate-y-1/2 text-gray-400 hover:text-gray-600"
        >
          {showSecret ? <EyeOff className="w-4 h-4" /> : <Eye className="w-4 h-4" />}
        </button>
      </div>
    );
  }

  return (
    <input
      type="text"
      value={String(value ?? "")}
      onChange={(e) => onChange(e.target.value)}
      className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
    />
  );
}

// -- Config Editor --

function ConfigEditor() {
  const schemaQuery = useConfigSchema();
  const { data: schema } = schemaQuery;
  const settingsQuery = useConfigSettings();
  const { data: settings } = settingsQuery;
  const schemaState = loadState(schemaQuery, undefined, Array.isArray);
  const settingsState = loadState(settingsQuery, undefined, isPlainObject);
  const saveSettings = useSaveConfigSettings();
  const applyConfig = useApplyConfig();
  const clearConfigToken = useConfigStore((s) => s.clearConfigToken);
  const requirePasswordChange = useConfigStore((s) => s.requirePasswordChange);

  const [values, setValues] = useState<Record<string, string | number | boolean>>({});
  // The config service's refusal of the last save (OPS-CONFIG-35): every refused
  // setting's message, joined. Shown above the Save buttons until the next save or
  // edit; a toast's few seconds are too short for a refusal that names several.
  const [saveRefusal, setSaveRefusal] = useState<string | null>(null);
  const [collapsedGroups, setCollapsedGroups] = useState<Set<string>>(new Set());
  // The Restart Result panel: this click's own run under RESTART_RESULT_HEADING, or a
  // run the page did not start under a "Last restart, finished ..." heading.
  const [restartPanel, setRestartPanel] = useState<{
    result: RestartResult;
    heading: string;
  } | null>(null);
  // True while the page waits on a restart: its own Save and Restart, or one the
  // config service reports as running when the editor opens (issue #1433).
  const [awaitingRestart, setAwaitingRestart] = useState(false);
  // Aborted when the editor goes away, which ends any wait for a restart result.
  const pageLife = useRef<AbortController | null>(null);
  // Set by the first Save and Restart click: the read made on open then neither shows
  // nor follows anything, so one run is never reported twice.
  const clickStarted = useRef(false);

  const showRestartResult = (result: RestartResult, heading: string) => {
    setRestartPanel({ result, heading });
    if (result.errors.length === 0) {
      toast.success(`Restarted ${result.restarted.length} services`);
    } else {
      toast.error(`Some services failed to restart`);
    }
  };

  // Issue #1433: the last restart the config service started, read when the editor
  // opens, so a reload during or after a restart shows its true outcome. A finished
  // one is shown as is, labelled with its finish time; a running one is waited for,
  // as a lost answer is.
  useEffect(() => {
    const life = new AbortController();
    pageLife.current = life;
    const follow = async () => {
      const last = await readOnOpen(fetchLastRestart, life.signal);
      if (!last || clickStarted.current) return;
      if (last.state === "done" && last.result) {
        setRestartPanel({ result: last.result, heading: lastRestartHeading(last.finished_at) });
        return;
      }
      if (last.state !== "running") return;
      setAwaitingRestart(true);
      const outcome = await waitForRestart(fetchLastRestart, null, { signal: life.signal });
      if (outcome.kind === "cancelled") return;
      setAwaitingRestart(false);
      if (outcome.kind === "done") {
        showRestartResult(outcome.result, lastRestartHeading(outcome.finishedAt));
      } else {
        toast.error(RESTART_FOLLOW_LOST_TEXT);
      }
    };
    void follow();
    return () => life.abort();
  }, []);

  // Populate form from settings when loaded
  const [settingsLoaded, setSettingsLoaded] = useState(false);
  if (settings && !settingsLoaded) {
    setValues(settings);
    setSettingsLoaded(true);
  }

  // Apply defaults from schema for fields not in settings
  useEffect(() => {
    if (!schema || !settingsLoaded) return;
    const updated = { ...values };
    let changed = false;
    for (const field of schema) {
      if (
        field.default !== undefined &&
        (updated[field.key] === undefined || updated[field.key] === "")
      ) {
        updated[field.key] = field.default;
        changed = true;
      }
    }
    // Intentional state sync: apply schema defaults once after settings load.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    if (changed) setValues(updated);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [schema, settingsLoaded]);

  const groups = useMemo(() => {
    if (!schema) return [];
    const seen = new Set<string>();
    return schema
      .map((f) => f.group)
      .filter((g) => {
        if (seen.has(g)) return false;
        seen.add(g);
        return true;
      });
  }, [schema]);

  const toggleGroup = (group: string) => {
    setCollapsedGroups((prev) => {
      const next = new Set(prev);
      if (next.has(group)) {
        next.delete(group);
      } else {
        next.add(group);
      }
      return next;
    });
  };

  // True, after showing it, when the save failed with the config service's refusal
  // list (422 {errors: [string]}).
  const showSaveRefusal = (err: unknown): boolean => {
    const refusal = configSaveRefusalText(err);
    if (refusal === null) return false;
    setSaveRefusal(refusal);
    toast.error(CONFIG_SAVE_REFUSED_TOAST);
    return true;
  };

  // Every other refusal of a save or an apply: the server's sentence, and for the one
  // that asks for a new password first (OPS-CONFIG-9), the step that sets it.
  const showRefusal = (err: unknown, lostText: string, fallback: string) => {
    toastWriteFailure(err, lostText, fallback);
    if (configChangeFirst(err)) requirePasswordChange();
  };

  const handleSave = async () => {
    setSaveRefusal(null);
    try {
      await saveSettings.mutateAsync(values);
      toast.success("Configuration saved");
    } catch (err: unknown) {
      if (!showSaveRefusal(err)) showRefusal(err, SAVE_ANSWER_LOST_TEXT, "Failed to save configuration");
    }
  };

  const reportLostAnswer = (outcome: Exclude<RestartOutcome, { kind: "done" }>) => {
    if (outcome.kind === "not_started") toast.error(RESTART_NOT_STARTED_TEXT);
    else if (outcome.kind === "timed_out") toast.error(RESTART_TIMED_OUT_TEXT);
    else if (outcome.kind === "unreadable") toast.error(RESTART_UNREADABLE_TEXT);
  };

  const handleSaveAndRestart = async () => {
    clickStarted.current = true;
    setSaveRefusal(null);
    try {
      await saveSettings.mutateAsync(values);
    } catch (err: unknown) {
      // A refused save names the settings, as Save does; nothing is restarted.
      if (!showSaveRefusal(err)) showRefusal(err, SAVE_ANSWER_LOST_TEXT, "Failed to save or restart");
      return;
    }
    // From here on any panel would read as this click's result: an earlier run's
    // result must not stay up when this one fails or has no known outcome.
    setRestartPanel(null);
    toast.success("Configuration saved, restarting services...");
    setAwaitingRestart(true);
    try {
      // The record's id before this apply, so an older run is never taken for this one.
      let priorId: string | null;
      try {
        priorId = (await readWithin(fetchLastRestart)).id;
      } catch {
        toast.error(RESTART_NOT_STARTED_TEXT);
        return;
      }
      let result: RestartResult;
      try {
        result = await applyConfig.mutateAsync();
      } catch (err) {
        // A refusal from the config service is a failure. A lost answer is not: the
        // restart itself can cut the request off (issue #1433), so the verdict comes
        // from the config service's record of the run.
        if (!answerWasLost(err)) {
          showRefusal(err, RESTART_ANSWER_LOST_TEXT, "Failed to save or restart");
          return;
        }
        const outcome = await waitForRestart(fetchLastRestart, priorId, {
          signal: pageLife.current?.signal,
        });
        if (outcome.kind !== "done") {
          reportLostAnswer(outcome);
          return;
        }
        result = outcome.result;
      }
      showRestartResult(result, RESTART_RESULT_HEADING);
    } finally {
      setAwaitingRestart(false);
    }
  };

  // Issue #1320: the form is built from the schema and filled from the saved
  // settings; when either failed to load there is no form, so a save can
  // never write a blank form over settings the page never read.
  const failedQuery =
    schemaState === "error"
      ? { what: "the configuration schema", query: schemaQuery }
      : settingsState === "error"
        ? { what: "the saved configuration", query: settingsQuery }
        : null;
  if (failedQuery) {
    return (
      <div className="w-full max-w-2xl">
        <div className="flex items-center justify-between mb-6">
          <h1 className="text-2xl font-bold text-gray-900">HERD Configuration</h1>
          <button
            onClick={() => clearConfigToken()}
            className="text-sm text-gray-500 hover:text-gray-700"
          >
            Sign out
          </button>
        </div>
        <LoadError
          what={failedQuery.what}
          error={failedQuery.query.error}
          onRetry={() => void failedQuery.query.refetch()}
          retrying={failedQuery.query.isFetching}
        />
      </div>
    );
  }

  if (schemaState === "loading" || settingsState === "loading" || !schema) {
    return (
      <div className="text-center py-12 text-gray-500">Loading configuration...</div>
    );
  }

  return (
    <div className="w-full max-w-2xl">
      <div className="flex items-center justify-between mb-6">
        <div>
          <h1 className="text-2xl font-bold text-gray-900">HERD Configuration</h1>
          <p className="text-sm text-gray-500 mt-1">
            Configure all HERD service settings
          </p>
        </div>
        <button
          onClick={() => clearConfigToken()}
          className="text-sm text-gray-500 hover:text-gray-700"
        >
          Sign out
        </button>
      </div>

      <LoadErrorNotice
        what="the configuration schema"
        query={schemaQuery}
        isValid={Array.isArray}
        className="mb-4"
      />
      <LoadErrorNotice
        what="the saved configuration"
        query={settingsQuery}
        isValid={isPlainObject}
        className="mb-4"
      />
      <div className="space-y-4">
        {groups.map((group) => {
          const groupFields = schema.filter((f) => f.group === group);
          const isCollapsed = collapsedGroups.has(group);
          return (
            <div
              key={group}
              className="bg-white rounded-xl shadow-sm border border-gray-200"
            >
              <button
                type="button"
                onClick={() => toggleGroup(group)}
                className="w-full flex items-center justify-between px-6 py-4 text-left"
              >
                <h2 className="text-sm font-semibold text-gray-900">{group}</h2>
                {isCollapsed ? (
                  <ChevronRight className="w-4 h-4 text-gray-400" />
                ) : (
                  <ChevronDown className="w-4 h-4 text-gray-400" />
                )}
              </button>
              {!isCollapsed && (
                <div className="px-6 pb-4 space-y-4">
                  {groupFields.map((field) => (
                    <div key={field.key}>
                      <label className="block text-sm font-medium text-gray-700 mb-1">
                        {field.label}
                        {field.required && (
                          <span className="text-red-500 ml-1">*</span>
                        )}
                      </label>
                      <FieldInput
                        field={field}
                        value={values[field.key] ?? ""}
                        onChange={(val) => {
                          setSaveRefusal(null);
                          setValues((prev) => ({ ...prev, [field.key]: val }));
                        }}
                      />
                      <p className="text-xs text-gray-400 mt-1">{field.description}</p>
                    </div>
                  ))}
                </div>
              )}
            </div>
          );
        })}
      </div>

      {restartPanel && (
        <div
          data-testid="restart-result"
          className="mt-4 bg-white rounded-xl shadow-sm border border-gray-200 p-4"
        >
          <h3 className="text-sm font-semibold text-gray-900 mb-2">{restartPanel.heading}</h3>
          {restartPanel.result.restarted.length > 0 && (
            <p className="text-sm text-green-600">
              Restarted: {restartPanel.result.restarted.join(", ")}
            </p>
          )}
          {restartPanel.result.errors.length > 0 && (
            <div className="text-sm text-red-600 mt-1">
              {restartPanel.result.errors.map((err, i) => (
                <p key={i}>{err}</p>
              ))}
            </div>
          )}
        </div>
      )}

      {saveRefusal && (
        <div
          role="alert"
          data-testid="save-refusal"
          className="mt-4 rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700 break-words"
        >
          <p className="font-medium">Configuration not saved</p>
          <p className="mt-1">{saveRefusal}</p>
        </div>
      )}

      <div className="flex gap-3 mt-6 mb-8">
        <button
          onClick={handleSave}
          disabled={saveSettings.isPending}
          className="flex-1 bg-gray-100 text-gray-700 py-2 rounded-lg text-sm font-medium hover:bg-gray-200 disabled:opacity-50 transition-colors"
        >
          {saveSettings.isPending ? "Saving..." : "Save"}
        </button>
        <button
          onClick={handleSaveAndRestart}
          disabled={saveSettings.isPending || applyConfig.isPending || awaitingRestart}
          className="flex-1 bg-blue-600 text-white py-2 rounded-lg text-sm font-medium hover:bg-blue-700 disabled:opacity-50 transition-colors"
        >
          {applyConfig.isPending || awaitingRestart ? "Restarting..." : "Save and Restart"}
        </button>
      </div>

      <p className="text-center text-sm text-gray-500 mb-8">
        <Link to="/login" className="text-blue-600 hover:underline font-medium">
          <ArrowLeft className="w-3 h-3 inline mr-1" />
          Back to login
        </Link>
      </p>
    </div>
  );
}

// -- Main Page --

const answersPasswordChanged = (status: ConfigStatus) =>
  isPlainObject(status) && typeof status.password_changed === "boolean";

export function ConfigPage() {
  const configToken = useConfigStore((s) => s.configToken);
  const answered = useConfigStore((s) => s.passwordChanged);
  const clearConfigToken = useConfigStore((s) => s.clearConfigToken);
  // OPS-CONFIG-18: a session the page did not just open (a reload, a tab that copied
  // it) comes without the sign-in's answer, so the page asks before it shows a step.
  const statusQuery = useConfigStatus(configToken !== null && answered === null);
  const statusState = loadState(statusQuery, undefined, answersPasswordChanged);
  const passwordChanged =
    answered ?? (statusState === "loaded" ? statusQuery.data?.password_changed : undefined);

  // Not authenticated to config
  if (!configToken) {
    return (
      <div className="min-h-screen flex flex-col items-center justify-center bg-gray-50">
        <ConfigLogin />
        <footer className="mt-4 px-4 text-center">
          <AuthorCredit />
        </footer>
      </div>
    );
  }

  // Must change password first
  if (passwordChanged === false) {
    return (
      <div className="min-h-screen flex flex-col items-center justify-center bg-gray-50">
        <PasswordChange />
        <footer className="mt-4 px-4 text-center">
          <AuthorCredit />
        </footer>
      </div>
    );
  }

  // Not known yet, or the read failed: neither step.
  if (passwordChanged === undefined) {
    return (
      <div className="min-h-screen flex items-center justify-center bg-gray-50 p-4">
        {statusState === "error" ? (
          <div className="w-full max-w-2xl">
            <div className="flex items-center justify-between mb-6">
              <h1 className="text-2xl font-bold text-gray-900">HERD Configuration</h1>
              <button
                onClick={() => clearConfigToken()}
                className="text-sm text-gray-500 hover:text-gray-700"
              >
                Sign out
              </button>
            </div>
            <LoadError
              what="the configuration status"
              error={statusQuery.error}
              onRetry={() => void statusQuery.refetch()}
              retrying={statusQuery.isFetching}
            />
          </div>
        ) : (
          <div className="text-center py-12 text-gray-500">Loading configuration...</div>
        )}
      </div>
    );
  }

  // Config editor
  return (
    // Issue #988: the editor ends in Save, Save and Restart, and Back to login at
    // the bottom centre; the bottom padding lets them scroll clear of a toast.
    <div
      className={`min-h-screen flex items-center justify-center bg-gray-50 pt-8 ${TOAST_CLEARANCE_CLASS}`}
    >
      <ConfigEditor />
    </div>
  );
}
