import { useState } from "react";
import toast from "react-hot-toast";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import {
  useAllDeviceConfigVersions,
  useDeviceConfigVersion,
  useDeviceConfigDiff,
  useCreateDeviceConfigVersion,
  useRestoreDeviceConfigVersion,
  useApplyDeviceConfigVersion,
} from "@/api/deviceConfig";
import { useScheduleApplyJob } from "@/api/deviceConfigJobs";
import { configApplyErrorText, configRestoreErrorText } from "@/lib/errors";
import { refusedByReservationLabel } from "@/lib/connectionSharing";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { answerLostText, toastWriteFailure, writeFailureText } from "@/lib/removalOutcome";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import type { DeviceConfigHistory, DeviceConfigVersion } from "@/api/deviceConfig";
import { ApplyJobsPanel } from "./ApplyJobsPanel";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { isPlainObject, loadState, noEntries } from "@/lib/loadState";

const SAVE_VERSION_ANSWER_LOST_TEXT = answerLostText("the config version may have been saved", "the versions");
const SAVE_VERSION_REFUSED_TEXT = "Could not save the config version. Try again.";
const SCHEDULE_ANSWER_LOST_TEXT = answerLostText("the apply may have been scheduled", "the device's apply jobs");
const APPLY_ANSWER_LOST_TEXT = answerLostText("the configuration may have been applied", "the device");
const scheduleRefusalText = (err: unknown) => configApplyErrorText(err, "Schedule failed");
const applyRefusalText = (err: unknown) => configApplyErrorText(err, "Apply request failed");

export const CONFIG_RESTORE_ANSWER_LOST_TEXT =
  "No usable answer came back, so the version may have been restored. Check the version list before trying again.";

interface Props {
  deviceId: string;
}

export function DeviceConfigSection({ deviceId }: Props) {
  // Whether a blocking reservation without a name is one the server hid (issue #2153).
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  // Every version, across all pages (issue #1590): the history is one list,
  // and a failed read (any page of it) is LoadError, never "No config versions yet.".
  const versionsQuery = useAllDeviceConfigVersions(deviceId);
  const versionsState = loadState(versionsQuery, noVersions);
  const loaded = versionsState === "loaded" || versionsState === "empty";
  const versions = loaded ? (versionsQuery.data?.versions ?? []) : [];
  // The version the device runs (issue #2070): marked Current; none when null.
  const currentVersionId = loaded ? (versionsQuery.data?.currentVersionId ?? null) : null;
  const total = versions.length;

  const createVersion = useCreateDeviceConfigVersion(deviceId);
  const restoreVersion = useRestoreDeviceConfigVersion(deviceId);
  const applyVersion = useApplyDeviceConfigVersion(deviceId);
  const scheduleApply = useScheduleApplyJob(deviceId);

  const [showCreate, setShowCreate] = useState(false);
  const [configText, setConfigText] = useState("");
  const [createDescription, setCreateDescription] = useState("");
  const [createError, setCreateError] = useState<string | null>(null);

  const [viewVersionId, setViewVersionId] = useState<string | null>(null);
  const [restoreVersionId, setRestoreVersionId] = useState<string | null>(null);
  const [applyVersionId, setApplyVersionId] = useState<string | null>(null);
  const [scheduleAt, setScheduleAt] = useState("");

  const [compareSelection, setCompareSelection] = useState<string[]>([]);
  const [showDiff, setShowDiff] = useState(false);

  const toggleCompare = (id: string) => {
    setCompareSelection((prev) => {
      if (prev.includes(id)) return prev.filter((p) => p !== id);
      if (prev.length >= 2) return [prev[1], id];
      return [...prev, id];
    });
  };

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    setCreateError(null);
    let parsed: Record<string, unknown>;
    try {
      parsed = JSON.parse(configText || "{}");
    } catch (err) {
      setCreateError(err instanceof Error ? err.message : "Invalid JSON");
      return;
    }
    try {
      await createVersion.mutateAsync({
        config: parsed,
        description: createDescription.trim() || undefined,
      });
      setShowCreate(false);
      setConfigText("");
      setCreateDescription("");
      toast.success("Config version created");
    } catch (err: unknown) {
      setCreateError(writeFailureText(err, SAVE_VERSION_ANSWER_LOST_TEXT, SAVE_VERSION_REFUSED_TEXT));
    }
  };

  return (
    <div className="bg-white rounded-lg border border-gray-200 p-4">
      <div className="flex items-center justify-between mb-3">
        <div>
          <h3 className="text-sm font-medium text-gray-900">Configuration history</h3>
          {(versionsState === "loaded" || versionsState === "empty") && (
            <p className="text-xs text-gray-500">{total} version{total === 1 ? "" : "s"}</p>
          )}
        </div>
        <div className="flex gap-2">
          <button
            type="button"
            onClick={() => setShowDiff(true)}
            disabled={compareSelection.length !== 2}
            className="text-xs px-3 py-1.5 border border-gray-300 rounded hover:bg-gray-50 disabled:opacity-50"
          >
            Compare
          </button>
          <button
            type="button"
            onClick={() => setShowCreate(true)}
            className="text-xs px-3 py-1.5 bg-blue-600 text-white rounded hover:bg-blue-700"
          >
            New version
          </button>
        </div>
      </div>

      <LoadErrorNotice
        what="config versions"
        query={versionsQuery}
        isEmpty={noVersions}
        className="mb-3"
      />
      {versionsState === "loading" && <p className="text-xs text-gray-400">Loading versions...</p>}
      {versionsState === "error" && (
        <LoadError
          what="config versions"
          error={versionsQuery.error}
          onRetry={() => void versionsQuery.refetch()}
          retrying={versionsQuery.isFetching}
        />
      )}
      {versionsState === "empty" && (
        <p className="text-xs text-gray-400">No config versions yet.</p>
      )}
      {versions.length > 0 && (
        <table className="w-full text-sm">
          <thead>
            <tr className="border-b border-gray-200 text-left text-xs uppercase text-gray-500">
              <th className="py-2 w-10"></th>
              <th className="py-2 w-12">Ver</th>
              <th className="py-2">Author</th>
              <th className="py-2">When</th>
              <th className="py-2">Description</th>
              <th className="py-2 w-44 text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {versions.map((v) => (
              <VersionRow
                key={v.id}
                v={v}
                current={v.id === currentVersionId}
                checked={compareSelection.includes(v.id)}
                onToggle={() => toggleCompare(v.id)}
                onView={() => setViewVersionId(v.id)}
                onRestore={() => setRestoreVersionId(v.id)}
                onApply={() => setApplyVersionId(v.id)}
              />
            ))}
          </tbody>
        </table>
      )}

      <ApplyJobsPanel deviceId={deviceId} />

      <Modal open={showCreate} onClose={() => setShowCreate(false)} title="New config version">
        <form onSubmit={handleCreate}>
          <label htmlFor="config-json" className="block text-xs font-medium text-gray-700 mb-1">
            Config (JSON)
          </label>
          <textarea
            id="config-json"
            value={configText}
            onChange={(e) => setConfigText(e.target.value)}
            rows={8}
            spellCheck={false}
            className="w-full px-3 py-2 border border-gray-300 rounded font-mono text-xs focus:outline-none focus:ring-2 focus:ring-blue-500"
            placeholder='{ "vlan": 100, "ip": "10.0.0.1", "hostname": "fw-1" }'
          />
          <label
            htmlFor="config-description"
            className="block text-xs font-medium text-gray-700 mt-3 mb-1"
          >
            Description (optional)
          </label>
          <input
            id="config-description"
            value={createDescription}
            onChange={(e) => setCreateDescription(e.target.value)}
            className="w-full px-3 py-2 border border-gray-300 rounded text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
          {createError && (
            <p className="text-xs text-red-600 mt-2 whitespace-pre-wrap">{createError}</p>
          )}
          <div className="flex justify-end gap-2 mt-4">
            <button
              type="button"
              onClick={() => setShowCreate(false)}
              className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
            >
              Cancel
            </button>
            <button
              type="submit"
              disabled={createVersion.isPending}
              className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50"
            >
              {createVersion.isPending ? "Saving..." : "Save"}
            </button>
          </div>
        </form>
      </Modal>

      {viewVersionId && (
        <ViewVersionModal
          deviceId={deviceId}
          versionId={viewVersionId}
          onClose={() => setViewVersionId(null)}
        />
      )}

      {showDiff && compareSelection.length === 2 && (
        <DiffModal
          deviceId={deviceId}
          from={compareSelection[0]}
          to={compareSelection[1]}
          onClose={() => setShowDiff(false)}
        />
      )}

      <ConfirmDialog
        open={!!restoreVersionId}
        title="Restore this version?"
        description="This writes a new snapshot with the older config. Use Apply afterwards to push it to the device."
        confirmLabel="Restore"
        onConfirm={async () => {
          if (!restoreVersionId) return;
          try {
            await restoreVersion.mutateAsync({ versionId: restoreVersionId, body: {} });
            toast.success("Restored as a new version");
          } catch (err: unknown) {
            // The route answers its 4xx and its 503 before it writes, so any
            // other failure may follow a stored restore (issue #1813): say so,
            // until dismissed; the hook reads the list again.
            toastWriteFailure(
              err,
              CONFIG_RESTORE_ANSWER_LOST_TEXT,
              (e) => configRestoreErrorText(e, (r) => refusedByReservationLabel(r, isAdmin)),
              undefined,
              { className: BREAK_ANYWHERE_CLASS },
            );
          } finally {
            setRestoreVersionId(null);
          }
        }}
        onCancel={() => setRestoreVersionId(null)}
      />

      <Modal
        open={!!applyVersionId}
        onClose={() => {
          setApplyVersionId(null);
          setScheduleAt("");
        }}
        title="Apply config to device"
      >
        <p className="text-sm text-gray-700">
          Apply this version now, or schedule it for later. Scheduled jobs fire from the server
          when their time arrives; jobs tied to a reservation only fire while the reservation is
          active.
        </p>
        <div className="mt-3">
          <label
            htmlFor="schedule-at"
            className="block text-xs font-medium text-gray-700 mb-1"
          >
            Schedule for (optional)
          </label>
          <input
            id="schedule-at"
            type="datetime-local"
            value={scheduleAt}
            onChange={(e) => setScheduleAt(e.target.value)}
            className="px-3 py-2 border border-gray-300 rounded text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
          <p className="text-xs text-gray-500 mt-1">
            Leave blank to apply now.
          </p>
        </div>

        <div className="flex justify-end gap-2 mt-4">
          <button
            type="button"
            onClick={() => {
              setApplyVersionId(null);
              setScheduleAt("");
            }}
            className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
          >
            Cancel
          </button>
          <button
            type="button"
            disabled={applyVersion.isPending || scheduleApply.isPending}
            onClick={async () => {
              if (!applyVersionId) return;
              if (scheduleAt) {
                try {
                  const iso = new Date(scheduleAt).toISOString();
                  await scheduleApply.mutateAsync({
                    versionId: applyVersionId,
                    scheduled_for: iso,
                  });
                  toast.success("Scheduled");
                } catch (err: unknown) {
                  toastWriteFailure(err, SCHEDULE_ANSWER_LOST_TEXT, scheduleRefusalText);
                  return;
                }
              } else {
                try {
                  const result = await applyVersion.mutateAsync(applyVersionId);
                  // Only `success` is applied: a run can also end `timeout`, and
                  // `unknown` means HERD does not know (issue #2296).
                  if (result.status === "success") {
                    toast.success(`Applied (run ${result.run_id?.slice(0, 8) ?? "n/a"})`);
                  } else if (result.status === "unknown") {
                    toast.error(`Apply not confirmed: ${result.error ?? "check the device"}`);
                  } else {
                    toast.error(`Apply failed: ${result.error ?? "unknown"}`);
                  }
                } catch (err: unknown) {
                  toastWriteFailure(err, APPLY_ANSWER_LOST_TEXT, applyRefusalText);
                  return;
                }
              }
              setApplyVersionId(null);
              setScheduleAt("");
            }}
            className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50"
          >
            {scheduleAt ? "Schedule" : "Apply now"}
          </button>
        </div>
      </Modal>
    </div>
  );
}

/** `isEmpty` for the history: no versions. Throws on a shape without a list. */
function noVersions(history: DeviceConfigHistory): boolean {
  return noEntries(history?.versions);
}

export const CURRENT_VERSION_TITLE = "The version the last successful apply pushed to the device";

function VersionRow({
  v,
  current,
  checked,
  onToggle,
  onView,
  onRestore,
  onApply,
}: {
  v: DeviceConfigVersion;
  current: boolean;
  checked: boolean;
  onToggle: () => void;
  onView: () => void;
  onRestore: () => void;
  onApply: () => void;
}) {
  const created = new Date(v.created_at).toLocaleString();
  return (
    <tr className="border-b border-gray-100 hover:bg-gray-50">
      <td className="py-2">
        <input
          type="checkbox"
          checked={checked}
          onChange={onToggle}
          aria-label={`Compare v${v.version_number}`}
        />
      </td>
      <td className="py-2 text-xs font-medium whitespace-nowrap">
        v{v.version_number}
        {current && (
          <span
            title={CURRENT_VERSION_TITLE}
            className="ml-1 px-1.5 py-0.5 rounded bg-green-100 text-green-800 text-[10px] font-semibold uppercase"
          >
            Current
          </span>
        )}
      </td>
      <td className="py-2 text-xs text-gray-600">{v.author_name || v.created_by.slice(0, 8)}</td>
      <td className="py-2 text-xs text-gray-500">{created}</td>
      <td className="py-2 text-xs text-gray-700">{v.description ?? ""}</td>
      <td className="py-2 text-right">
        <div className="flex justify-end gap-1">
          <button
            type="button"
            onClick={onView}
            className="text-xs px-2 py-1 rounded hover:bg-gray-100"
          >
            View
          </button>
          <button
            type="button"
            onClick={onRestore}
            className="text-xs px-2 py-1 rounded hover:bg-gray-100"
          >
            Restore
          </button>
          <button
            type="button"
            onClick={onApply}
            className="text-xs px-2 py-1 rounded text-blue-700 hover:bg-blue-50"
          >
            Apply
          </button>
        </div>
      </td>
    </tr>
  );
}

function ViewVersionModal({
  deviceId,
  versionId,
  onClose,
}: {
  deviceId: string;
  versionId: string;
  onClose: () => void;
}) {
  const query = useDeviceConfigVersion(deviceId, versionId);
  const state = loadState(query, undefined, isPlainObject);
  const data = state === "loaded" ? query.data : undefined;
  return (
    <Modal open onClose={onClose} title={data ? `Config v${data.version_number}` : "Config"}>
      {state === "loading" && <p className="text-xs text-gray-400">Loading...</p>}
      {state === "error" && (
        <LoadError
          what="this config version"
          error={query.error}
          onRetry={() => void query.refetch()}
          retrying={query.isFetching}
        />
      )}
      {data && (
        <pre className="bg-gray-50 border border-gray-200 rounded p-3 text-xs font-mono whitespace-pre-wrap break-all max-h-96 overflow-auto">
          {JSON.stringify(data.config, null, 2)}
        </pre>
      )}
      <div className="flex justify-end mt-4">
        <button
          type="button"
          onClick={onClose}
          className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
        >
          Close
        </button>
      </div>
    </Modal>
  );
}

function DiffModal({
  deviceId,
  from,
  to,
  onClose,
}: {
  deviceId: string;
  from: string;
  to: string;
  onClose: () => void;
}) {
  const query = useDeviceConfigDiff(deviceId, from, to);
  const state = loadState(query, undefined, isPlainObject);
  const data = state === "loaded" ? query.data : undefined;
  return (
    <Modal open onClose={onClose} title="Config diff">
      {state === "loading" && <p className="text-xs text-gray-400">Computing...</p>}
      {state === "error" && (
        <LoadError
          what="the config diff"
          error={query.error}
          onRetry={() => void query.refetch()}
          retrying={query.isFetching}
        />
      )}
      {data && (
        <pre className="bg-gray-50 border border-gray-200 rounded p-3 text-xs font-mono whitespace-pre-wrap break-all max-h-96 overflow-auto">
          {data.diff || "(no changes)"}
        </pre>
      )}
      <div className="flex justify-end mt-4">
        <button
          type="button"
          onClick={onClose}
          className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
        >
          Close
        </button>
      </div>
    </Modal>
  );
}
