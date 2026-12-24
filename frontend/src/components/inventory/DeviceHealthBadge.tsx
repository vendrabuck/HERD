import { useDeviceHealth } from "@/api/health";
import type { DeviceHealthSnapshot, HealthStatus } from "@/api/health";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { isPlainObject, loadState } from "@/lib/loadState";
import { ownValue } from "@/lib/ownValue";
import { PANEL_STRIP_CLASS } from "./panelStrip";

const STATUS_LABELS: Record<HealthStatus, string> = {
  HEALTHY: "Healthy",
  DEGRADED: "Degraded",
  UNREACHABLE: "Unreachable",
  UNKNOWN: "Unknown",
};

const WHAT = "this device's health";

/** `isValid` for the answer: a status the badge has a word for, and a time or null. */
function isSnapshot(data: DeviceHealthSnapshot): boolean {
  return (
    isPlainObject(data) &&
    ownValue(STATUS_LABELS, data.last_status) !== undefined &&
    (data.last_polled_at === null ||
      (typeof data.last_polled_at === "string" &&
        !Number.isNaN(Date.parse(data.last_polled_at))))
  );
}

function formatLastPolled(iso: string | null): string {
  if (!iso) return "Never polled";
  return `Last polled: ${new Date(iso).toLocaleString()}`;
}

/**
 * The device's health, or what became of the read of it (issue #2227,
 * OPS-HEALTH-12): `...` only while a read is out, the load error in place of
 * the badge when none has answered, and the last status under a notice when a
 * later read failed. `Unknown` is a status, never a failed read. The strips
 * take a line of their own in the panel's wrapping Health row.
 */
export function DeviceHealthBadge({ deviceId }: { deviceId: string }) {
  const query = useDeviceHealth(deviceId);
  const state = loadState(query, undefined, isSnapshot);
  if (state === "error") {
    return (
      <div className="w-full">
        <LoadError
          what={WHAT}
          error={query.error}
          onRetry={() => void query.refetch()}
          retrying={query.isFetching}
          className={PANEL_STRIP_CLASS}
        />
      </div>
    );
  }
  // Only `loading` is left without one, since `loaded` means a usable answer.
  const snapshot = state === "loaded" ? query.data : undefined;
  if (!snapshot) {
    return (
      <span className="inline-block px-1.5 py-0.5 text-xs rounded bg-gray-100 text-gray-400">
        ...
      </span>
    );
  }
  const status = snapshot.last_status;
  return (
    <>
      <div className="w-full empty:hidden">
        <LoadErrorNotice
          what={WHAT}
          query={query}
          isValid={isSnapshot}
          className={PANEL_STRIP_CLASS}
        />
      </div>
      <StatusBadge
        status={status}
        label={STATUS_LABELS[status]}
        title={formatLastPolled(snapshot.last_polled_at)}
      />
    </>
  );
}
