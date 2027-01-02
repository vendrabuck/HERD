import { useState, useMemo, useId } from "react";
import { isAxiosError } from "axios";
import { useDevice } from "@/api/inventory";
import { CableFarEnds } from "@/components/devices/CableFarEnds";
import { cableFarEndsByPort } from "@/lib/cableFarEnds";
import { reservationDeviceLabel, usableName, type DeviceNameState } from "@/lib/deviceLabels";
import { opensDevicePage } from "@/lib/devicePage";
import { isAdminRole } from "@/lib/roles";
import { rowClick } from "@/lib/rowNavigation";
import { useAuthStore } from "@/stores/authStore";
import { usePorts } from "@/api/ports";
import { useDeviceConnections } from "@/api/connections";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { loadState, noEntries } from "@/lib/loadState";
import { ownValue } from "@/lib/ownValue";
import type { ReservationStatus } from "@/types/reservation.types";
import { ReservedDeviceName } from "./ReservedDeviceName";

interface Props {
  deviceIds: string[];
  /** The reservation's status, which says whether its instances still exist. */
  status: ReservationStatus;
  /** The names the reservation kept (`Reservation.device_names`), for a row's own device only. */
  keptNames?: Readonly<Record<string, string>>;
}

function ChevronIcon({ expanded }: { expanded: boolean }) {
  return (
    <svg
      className={`w-4 h-4 text-gray-400 transition-transform ${expanded ? "rotate-90" : ""}`}
      aria-hidden="true"
      fill="none"
      viewBox="0 0 24 24"
      stroke="currentColor"
      strokeWidth={2}
    >
      <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
    </svg>
  );
}

function DevicePortsDetail({ deviceId }: { deviceId: string }) {
  const portsQuery = usePorts(deviceId);
  const { data: ports } = portsQuery;
  const portsState = loadState(portsQuery, noEntries);
  const connectionsQuery = useDeviceConnections(deviceId);
  const { data: connections } = connectionsQuery;
  // The Inventory page's expanded row, the same way (issue #1590): a failed
  // ports read is never "No ports", and a failed connections read fails the
  // panel, since every port would otherwise read "-", unconnected. A device
  // with no ports shows "No ports" whatever its connections read did, and a
  // failed connections refresh keeps the peers under LoadErrorNotice.
  const connectionsState = loadState(connectionsQuery, noEntries);

  // The far ends as the device page and the Inventory list name them (issue #2154).
  const farEnds = useMemo(() => cableFarEndsByPort(connections, deviceId), [connections, deviceId]);

  if (portsState === "error") {
    return (
      <LoadError
        what="this device's ports"
        error={portsQuery.error}
        onRetry={() => void portsQuery.refetch()}
        retrying={portsQuery.isFetching}
        className="mx-4 my-2"
      />
    );
  }

  if (portsState === "loading") {
    return <p className="text-xs text-gray-400 px-4 py-2">Loading ports...</p>;
  }

  if (!ports || portsState === "empty") {
    return <p className="text-xs text-gray-400 px-4 py-2">No ports</p>;
  }

  if (connectionsState === "error") {
    return (
      <LoadError
        what="this device's connections"
        error={connectionsQuery.error}
        onRetry={() => void connectionsQuery.refetch()}
        retrying={connectionsQuery.isFetching}
        className="mx-4 my-2"
      />
    );
  }

  if (connectionsState === "loading") {
    return <p className="text-xs text-gray-400 px-4 py-2">Loading ports...</p>;
  }

  return (
    <>
      <LoadErrorNotice
        what="this device's connections"
        query={connectionsQuery}
        isEmpty={noEntries}
        className="mx-4 my-2"
      />
      <table className="w-full text-xs">
        <thead>
          <tr className="bg-gray-50">
            <th className="px-4 py-1.5 text-left font-medium text-gray-500">Port</th>
            <th className="px-4 py-1.5 text-left font-medium text-gray-500">Connected To</th>
          </tr>
        </thead>
        <tbody>
          {ports.map((port) => {
            const ends = farEnds.get(port.name);
            return (
              <tr key={port.id} className="border-t border-gray-100">
                <td className="px-4 py-1.5 text-gray-700">{port.name}</td>
                <td className="px-4 py-1.5">
                  {ends ? (
                    <CableFarEnds ends={ends} />
                  ) : (
                    <span className="text-gray-300">-</span>
                  )}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </>
  );
}

/**
 * What the row's own device read says of its name (issue #2141): the read
 * answers every device the viewer may read, their instance devices included
 * (a name that is empty or only white space is `Unnamed device`); a 404 is one
 * they may not see or one deleted since (INV-VIS-6).
 */
function rowNameState(query: ReturnType<typeof useDevice>): DeviceNameState {
  if (query.data) {
    const name = usableName(query.data.name);
    return name === undefined ? { kind: "unnamed" } : { kind: "named", name };
  }
  if (query.isPending) return { kind: "pending" };
  return { kind: answeredNotFound(query) ? "withheld" : "failed" };
}

/** The last read answered 404, also over a device an earlier read returned. */
function answeredNotFound(query: ReturnType<typeof useDevice>): boolean {
  return isAxiosError(query.error) && query.error.response?.status === 404;
}

interface DeviceRowProps {
  deviceId: string;
  keptName: string | undefined;
  reservationStatus: ReservationStatus;
}

function DeviceRow({ deviceId, keptName, reservationStatus }: DeviceRowProps) {
  const [expanded, setExpanded] = useState(false);
  const panelId = useId();
  const deviceQuery = useDevice(deviceId);
  const device = deviceQuery.data;
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  const nameLabel = reservationDeviceLabel(rowNameState(deviceQuery), isAdmin, keptName);
  // The row's read is the one the device's page makes, so what it answers opens there.
  const opens = opensDevicePage(
    answeredNotFound(deviceQuery) ? undefined : device,
    reservationStatus,
  );
  const toggle = () => setExpanded((open) => !open);
  const templateName = device?.template_name ?? "-";
  const status = device?.status ?? "-";

  const statusColor: Record<string, string> = {
    AVAILABLE: "bg-green-100 text-green-800",
    RESERVED: "bg-yellow-100 text-yellow-800",
    OFFLINE: "bg-gray-100 text-gray-600",
    MAINTENANCE: "bg-red-100 text-red-700",
  };

  // The chevron is a disclosure button (issue #1405): aria-expanded carries the
  // state and aria-controls names a panel that stays mounted while its content
  // does not. It stands beside the name, which is a link of its own (issue #2582);
  // a mouse click anywhere else on the header toggles the ports too.
  return (
    <div className="border-b border-gray-100 last:border-b-0">
      <div
        className="flex items-center gap-2 px-3 py-1.5 cursor-pointer hover:bg-gray-50"
        onClick={rowClick(toggle)}
      >
        <button
          type="button"
          aria-expanded={expanded}
          aria-controls={panelId}
          aria-label={`${nameLabel.text}, ports`}
          className="p-1 rounded focus:outline-none focus:ring-2 focus:ring-blue-500"
          onClick={toggle}
        >
          <ChevronIcon expanded={expanded} />
        </button>
        <span
          className={`text-sm font-medium flex-1 ${nameLabel.named ? "text-gray-800" : "text-gray-500"}`}
        >
          <ReservedDeviceName deviceId={deviceId} text={nameLabel.text} opens={opens} />
        </span>
        <span className="text-xs text-gray-400">{templateName}</span>
        <span className={`text-xs px-1.5 py-0.5 rounded font-medium ${ownValue(statusColor, status) ?? "bg-gray-100 text-gray-600"}`}>
          {status}
        </span>
      </div>
      <div id={panelId} className={expanded ? "pl-7 pb-2" : undefined}>
        {expanded && (
          <DevicePortsDetail deviceId={deviceId} />
        )}
      </div>
    </div>
  );
}

export function ReservationInventoryTab({ deviceIds, status, keptNames }: Props) {
  if (deviceIds.length === 0) {
    return <p className="text-sm text-gray-400 text-center py-8">No devices in this reservation.</p>;
  }

  return (
    <div className="space-y-4">
      {/* Device list */}
      <div>
        <h4 className="text-xs font-medium text-gray-500 uppercase mb-2">
          Devices ({deviceIds.length})
        </h4>
        <div className="border border-gray-200 rounded overflow-hidden">
          {deviceIds.map((id) => (
            <DeviceRow
              key={id}
              deviceId={id}
              keptName={keptNames && ownValue(keptNames, id)}
              reservationStatus={status}
            />
          ))}
        </div>
      </div>
    </div>
  );
}
