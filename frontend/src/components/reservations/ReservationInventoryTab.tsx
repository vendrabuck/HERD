import { useState, useMemo, useId } from "react";
import { Link } from "react-router-dom";
import { isAxiosError } from "axios";
import { useDevice } from "@/api/inventory";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import {
  cablePeerLabel,
  reservationDeviceLabel,
  usableName,
  type CablePeerAnswer,
  type CablePeerLabel,
  type DeviceNameState,
} from "@/lib/deviceLabels";
import { useCablePeerNames } from "@/api/reservations";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import { usePorts } from "@/api/ports";
import { useDeviceConnections } from "@/api/connections";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { loadState, noEntries } from "@/lib/loadState";
import { ownValue } from "@/lib/ownValue";

interface Props {
  reservationId: string;
  deviceIds: string[];
  /** The names the reservation kept (`Reservation.device_names`). */
  keptNames?: Readonly<Record<string, string>>;
  /**
   * Whether the viewer may ask the reservation-scoped cable far-end names
   * (RES-VIEW-9): the owner or an admin, while the reservation holds its
   * devices (`canReadCablePeerNamesAs`). Otherwise the read is never sent and a
   * far end the shared source cannot name keeps that source's words.
   */
  canReadCablePeerNames: boolean;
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

function DevicePortsDetail({
  reservationId,
  deviceId,
  canReadCablePeerNames,
}: {
  reservationId: string;
  deviceId: string;
  canReadCablePeerNames: boolean;
}) {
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

  const connectionMap = useMemo(() => {
    const map = new Map<string, { deviceId: string; portName: string }>();
    if (!connections) return map;
    for (const conn of connections) {
      const isA = conn.device_a_id === deviceId;
      const thisPort = isA ? conn.port_a : conn.port_b;
      const otherDeviceId = isA ? conn.device_b_id : conn.device_a_id;
      const otherPort = isA ? conn.port_b : conn.port_a;
      map.set(thisPort, { deviceId: otherDeviceId, portName: otherPort });
    }
    return map;
  }, [connections, deviceId]);
  // The far end of a cable is named through the shared name source (issue
  // #2141): a switch granted to the viewer's group or another device they may
  // read is named, as a link to its page. A far end that source answered
  // without, or could not name because its read failed, is named by the
  // reservation-scoped read of this device's cable far ends (RES-VIEW-9),
  // which names switches only. It is asked only then, and only when
  // `canReadCablePeerNames` holds (the owner or an admin, while the
  // reservation holds its devices), so a viewer whose far ends are all named
  // never sends it; an admin sends it only for a far end the batch read
  // answered without (deleted since) or after that read failed. Never the id.
  const peerIds = useMemo(
    () => [...connectionMap.values()].map((c) => c.deviceId),
    [connectionMap],
  );
  const names = useDeviceNames(peerIds);
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  const needsScoped =
    canReadCablePeerNames &&
    names.settled &&
    peerIds.some((id) => {
      const kind = names.state(id).kind;
      return kind === "withheld" || kind === "failed";
    });
  const scopedQuery = useCablePeerNames(reservationId, deviceId, needsScoped);
  const scopedAnswer = (id: string): CablePeerAnswer => {
    if (!needsScoped) return { kind: "not-asked" };
    if (scopedQuery.isSuccess) return { kind: "answered", name: scopedQuery.data.get(id) };
    if (scopedQuery.isError) return { kind: "failed" };
    return { kind: "pending" };
  };
  const peerLabel = (id: string) => cablePeerLabel(names.state(id), scopedAnswer(id), isAdmin);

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
            const conn = connectionMap.get(port.name);
            return (
              <tr key={port.id} className="border-t border-gray-100">
                <td className="px-4 py-1.5 text-gray-700">{port.name}</td>
                <td className="px-4 py-1.5">
                  {conn ? (
                    <PeerCell label={peerLabel(conn.deviceId)} deviceId={conn.deviceId} portName={conn.portName} />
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
 * The far end of a cable: the name of a device the viewer may read as a link
 * to its page; the name from the reservation-scoped read as plain text (a page
 * the viewer cannot open); where no name can be had, the words in gray and no
 * link.
 */
function PeerCell({
  label,
  deviceId,
  portName,
}: {
  label: CablePeerLabel;
  deviceId: string;
  portName: string;
}) {
  if (!label.named) {
    return (
      <span className="text-gray-500">
        {label.text}, {portName}
      </span>
    );
  }
  if (!label.link) {
    return (
      <span className="text-gray-700">
        {label.text}, {portName}
      </span>
    );
  }
  return (
    <Link to={`/inventory/${deviceId}`} className="text-blue-600 hover:underline">
      {label.text}, {portName}
    </Link>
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
  if (isAxiosError(query.error) && query.error.response?.status === 404) return { kind: "withheld" };
  return { kind: "failed" };
}

function DeviceRow({
  reservationId,
  deviceId,
  keptName,
  canReadCablePeerNames,
}: {
  reservationId: string;
  deviceId: string;
  keptName: string | undefined;
  canReadCablePeerNames: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const panelId = useId();
  const deviceQuery = useDevice(deviceId);
  const device = deviceQuery.data;
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  const nameLabel = reservationDeviceLabel(rowNameState(deviceQuery), isAdmin, keptName);
  const templateName = device?.template_name ?? "-";
  const status = device?.status ?? "-";

  const statusColor: Record<string, string> = {
    AVAILABLE: "bg-green-100 text-green-800",
    RESERVED: "bg-yellow-100 text-yellow-800",
    OFFLINE: "bg-gray-100 text-gray-600",
    MAINTENANCE: "bg-red-100 text-red-700",
  };

  // The header is a disclosure button (issue #1405), the same shape as the
  // login page's administrator sign-in: aria-expanded carries the state and
  // aria-controls names a panel that stays mounted while its content does not.
  return (
    <div className="border-b border-gray-100 last:border-b-0">
      <button
        type="button"
        aria-expanded={expanded}
        aria-controls={panelId}
        className="w-full flex items-center gap-3 px-4 py-2.5 text-left cursor-pointer hover:bg-gray-50 focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500"
        onClick={() => setExpanded((open) => !open)}
      >
        <ChevronIcon expanded={expanded} />
        <span
          className={`text-sm font-medium flex-1 ${nameLabel.named ? "text-gray-800" : "text-gray-500"}`}
        >
          {nameLabel.text}
        </span>
        <span className="text-xs text-gray-400">{templateName}</span>
        <span className={`text-xs px-1.5 py-0.5 rounded font-medium ${ownValue(statusColor, status) ?? "bg-gray-100 text-gray-600"}`}>
          {status}
        </span>
      </button>
      <div id={panelId} className={expanded ? "pl-7 pb-2" : undefined}>
        {expanded && (
          <DevicePortsDetail
            reservationId={reservationId}
            deviceId={deviceId}
            canReadCablePeerNames={canReadCablePeerNames}
          />
        )}
      </div>
    </div>
  );
}

export function ReservationInventoryTab({
  reservationId,
  deviceIds,
  keptNames,
  canReadCablePeerNames,
}: Props) {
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
              reservationId={reservationId}
              deviceId={id}
              keptName={keptNames && ownValue(keptNames, id)}
              canReadCablePeerNames={canReadCablePeerNames}
            />
          ))}
        </div>
      </div>
    </div>
  );
}
