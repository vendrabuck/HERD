import { useAllDeviceNames } from "@/api/inventory";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import {
  useReservationFork,
  useReservationWiringStatus,
  useRetryReservationWiring,
} from "@/api/reservations";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { wiringErrorText, wiringSwitchLabel } from "@/lib/deviceLabels";
import { loadState } from "@/lib/loadState";
import { actsOnReservationAs } from "@/lib/reservationStatus";
import { ownValue } from "@/lib/ownValue";
import { reservationInFlightSince } from "@/lib/statusPolling";
import { shownWiringRefusal } from "@/lib/wiringRefusal";
import { useAuthStore } from "@/stores/authStore";
import type {
  WiringStatusResponse,
  ForkVersionSummary,
  ReservationFork,
  Reservation,
  WiringConnectionStatus,
  WiringLayer,
} from "@/types/reservation.types";
import { WiringRefusalNotice } from "./WiringRefusalNotice";

// Layered per-connection wiring status (ADR 0007, issue #345 P3b; layered by
// ADR 0009 phase 8, issue #416). After a fork save reconciles the intended
// wiring, execution applies each layer connection-by-connection; this panel
// groups the applied rows by layer (L1 switch cross-connects, L2 VLAN
// memberships, L3 route pins) and surfaces each row's state (ACTIVE / RELEASED
// / FAILED, or CONNECTING or DISCONNECTING while a switch is being asked for it), the
// reservation-level last-applied fork version and frozen marker, and, for an
// ACTIVE reservation, a manual retry of the hardware-retryable FAILED rows
// across every layer. FAILED rows that are not hardware-retryable
// (an unresolvable or not-a-simple-chain intent) explain that a fork re-save is
// the recovery, not a retry (ADR 0007 Decision 5/6); once the reservation has ended
// they name what an admin does instead.

interface Props {
  // The reservation shown. The retry endpoint 409s for a non-ACTIVE reservation,
  // so the button renders only while it is ACTIVE; an ended reservation shows
  // the panel read-only. Its status and window also decide whether the list
  // polls (issue #1331), but only when `statusLive` says they refresh.
  reservation: Pick<
    Reservation,
    | "id"
    | "user_id"
    | "status"
    | "start_time"
    | "end_time"
    | "updated_at"
    | "topology_id"
    | "wiring_refusal"
  >;
  // Whether `reservation` is the modal's live by-id read (issue #1331). The
  // read answers only the owner, so for anyone else the modal passes the
  // clicked row, which never refreshes: its status must not keep the list
  // polling once the work it showed has ended.
  statusLive: boolean;
}

const STATUS_COLORS: Record<string, string> = {
  ACTIVE: "bg-green-100 text-green-800",
  RELEASED: "bg-gray-100 text-gray-600",
  FAILED: "bg-red-200 text-red-900",
};

// A row whose change HERD is asking the switch for right now: recorded before the switch
// answers, so it has not failed (WIRE-STATUS-4). A server older than the field sends none.
const isInProgress = (conn: WiringConnectionStatus) => conn.in_progress === true;
const isFailedRow = (conn: WiringConnectionStatus) =>
  conn.status === "FAILED" && !isInProgress(conn);

const LAYER_ORDER: WiringLayer[] = ["l1", "l2", "l3"];

const LAYER_HEADINGS: Record<WiringLayer, string> = {
  l1: "L1 cross-connects",
  l2: "L2 VLAN memberships",
  l3: "L3 route pins",
};

// A pre-phase-8 backend omits `layer`; those rows are L1 cross-connects.
function rowLayer(conn: WiringConnectionStatus): WiringLayer {
  return conn.layer ?? "l1";
}

// What HERD is doing on the switch for a row in progress, by the row's direction.
const PROGRESS_TEXT: Record<WiringLayer, { adding: string; removing: string }> = {
  l1: {
    adding: "Connecting these ports on the switch.",
    removing: "Disconnecting these ports on the switch.",
  },
  l2: {
    adding: "Adding this port to the VLAN on the switch.",
    removing: "Removing this port from the VLAN on the switch.",
  },
  l3: {
    adding: "Configuring the routes on the switch.",
    removing: "Removing the routes from the switch.",
  },
};

// An L2 row without a port is about the switch itself: the reservation's VLAN is not on it
// yet, and no port of the reservation waits for it there (WIRE-STATUS-15).
function isVlanOnSwitch(conn: WiringConnectionStatus): boolean {
  return rowLayer(conn) === "l2" && conn.port == null;
}

// The row's layer-specific identity line: an L1 row names its port pair, an L2
// row its member port and allocated VLAN (null while the allocation is parked),
// or the VLAN alone, an L3 row its pinned-route count.
function rowDetail(conn: WiringConnectionStatus): string {
  const layer = rowLayer(conn);
  if (layer === "l2") {
    const vlan = conn.vlan != null ? `VLAN ${conn.vlan}` : "VLAN unassigned";
    return isVlanOnSwitch(conn) ? `${vlan} on this switch` : `port ${conn.port} ${vlan}`;
  }
  if (layer === "l3") {
    const n = conn.route_count ?? 0;
    return n === 1 ? "1 route" : `${n} routes`;
  }
  return `${conn.port_a} to ${conn.port_b}`;
}

function progressText(conn: WiringConnectionStatus): string {
  if (isVlanOnSwitch(conn)) return "Creating the VLAN on the switch.";
  return PROGRESS_TEXT[rowLayer(conn)][conn.intended === "RELEASED" ? "removing" : "adding"];
}

// What to do about a FAILED row that a retry does not help, or null. Once the
// wiring is frozen no save can change it and HERD builds nothing, so a pending
// build gets the hint too, whatever its reason (issues #2177 and #2191). The
// answer does not say when the teardown is done, so the hint names that condition.
function rowHint(conn: WiringConnectionStatus, frozen: boolean): string | null {
  if (!isFailedRow(conn)) return null;
  if (frozen && (!conn.retryable || conn.intended === "ACTIVE")) {
    const settle =
      "This reservation has ended, so its wiring cannot be saved again. If this row is still " +
      "failed once HERD has finished releasing the wiring, HERD does not retry it, and an " +
      "admin can settle it after checking the switch by hand.";
    // The admin's re-drive only removes, so a pending build is not offered it.
    if (conn.intended !== "RELEASED") return settle;
    return (
      `${settle} A removal that failed on a broken driver package, a missing template, or ` +
      "withheld field data can be driven again by an admin once that is fixed."
    );
  }
  if (conn.retryable) {
    if (!isVlanOnSwitch(conn)) return null;
    return (
      "This switch is on the path between the reservation's ports, and its VLAN is not there " +
      "yet, so devices on either side may not reach each other. HERD tries again a few times " +
      "by itself."
    );
  }
  return (
    "This connection cannot be reapplied to hardware as recorded. Recovery is to re-save " +
    "the fork wiring, which re-resolves the path against current inventory, then retry."
  );
}

function ConnectionRow({
  conn,
  frozen,
  deviceNames,
}: {
  conn: WiringConnectionStatus;
  frozen: boolean;
  deviceNames: Map<string, string> | undefined;
}) {
  // The switch's name from the row, else the viewer's name map, else a fixed
  // label; the id is only in the fallback's tooltip, for support (issue #2139).
  const switchLabel = wiringSwitchLabel(conn.switch_name, conn.switch_device_id, deviceNames);
  const inProgress = isInProgress(conn);
  const removing = conn.intended === "RELEASED";
  const isFailed = isFailedRow(conn);
  const settledByHand = conn.settled_by_hand === true;
  const hint = rowHint(conn, frozen);

  return (
    <div className="border border-gray-200 rounded overflow-hidden">
      <div className="flex items-center gap-2 px-3 py-2 bg-gray-50 border-b border-gray-100">
        {switchLabel.named ? (
          <span className="text-sm font-medium text-gray-800">{switchLabel.text}</span>
        ) : (
          <span
            className="text-sm font-medium text-gray-500"
            title={`Switch id ${conn.switch_device_id}`}
          >
            {switchLabel.text}
          </span>
        )}
        <span className="text-xs font-mono text-gray-500">{rowDetail(conn)}</span>
        {isFailed && conn.intended === "RELEASED" && (
          <span className="text-xs px-1.5 py-0.5 rounded bg-amber-100 text-amber-800 font-medium">
            release pending
          </span>
        )}
        {settledByHand && (
          <span className="text-xs px-1.5 py-0.5 rounded bg-gray-200 text-gray-700 font-medium">
            settled by hand
          </span>
        )}
        <span
          className={`ml-auto text-xs px-1.5 py-0.5 rounded font-medium ${
            inProgress
              ? "bg-amber-100 text-amber-800"
              : (ownValue(STATUS_COLORS, conn.status) ?? "bg-gray-100 text-gray-600")
          }`}
        >
          {inProgress ? (removing ? "DISCONNECTING" : "CONNECTING") : conn.status}
        </span>
      </div>
      <div className="flex items-center gap-3 px-3 py-1.5 text-xs text-gray-500">
        <span>
          Attempts: <span className="font-medium text-gray-700">{conn.attempts}</span>
        </span>
      </div>
      {inProgress && (
        <p className="px-3 pb-2 text-xs text-gray-600">
          {progressText(conn)}
        </p>
      )}
      {isFailed && conn.last_error && (
        <p className="px-3 pb-2 text-xs text-red-600 break-words">
          {wiringErrorText(conn.last_error, conn.switch_device_id)}
        </p>
      )}
      {settledByHand && conn.last_error && (
        <p className="px-3 pb-2 text-xs text-gray-600 break-words">
          {wiringErrorText(conn.last_error, conn.switch_device_id)}
        </p>
      )}
      {hint && <p className="px-3 pb-2 text-xs text-amber-700">{hint}</p>}
    </div>
  );
}

/** `loadState`'s predicates for the fork and for the wiring answer: each holds its list. */
const hasVersions = (fork: ReservationFork) => Array.isArray(fork?.versions);
const hasConnections = (answer: WiringStatusResponse) => Array.isArray(answer?.connections);

export function ReservationWiringTab({ reservation, statusLive }: Props) {
  const reservationId = reservation.id;
  const active = reservation.status === "ACTIVE";
  const user = useAuthStore((s) => s.user);
  // The fork read answers the owner or an admin only (RES-FORK-4).
  const mayReadFork = actsOnReservationAs(reservation, user);
  // Issue #1331: the newest fork version, read once (not polled), tells whether
  // a save is still being applied. Only an ACTIVE reservation with a topology
  // has a fork whose saves are applied; reading it for any other reservation
  // would create one (RES-FORK-5), so none is read. A wiring refusal changes
  // that (RES-FORK-21): while the server retries it, the fork is not read at
  // all (each read would only ask cabling again, and be refused with a 503);
  // once the refusal clears, the read is enabled and loads the new fork, which
  // starts the rows polling while its first version is applied. While the
  // server does not retry, the read is the way to try again after the cause
  // is fixed, so it is made once each time the tab opens (`whileRefused`).
  const refusal = shownWiringRefusal(reservation);
  const forkQuery = useReservationFork(
    mayReadFork && active && reservation.topology_id && !refusal?.retrying ? reservationId : null,
    { whileRefused: refusal !== null },
  );
  const latestVersion =
    loadState(forkQuery, undefined, hasVersions) === "loaded"
      ? forkQuery.data?.versions.reduce<ForkVersionSummary | null>(
          (latest, v) => (latest === null || v.version_number > latest.version_number ? v : latest),
          null,
        )
      : null;
  const wiringQuery = useReservationWiringStatus(reservationId, {
    reservationInFlightSince: statusLive ? reservationInFlightSince(reservation) : null,
    latestForkVersion: latestVersion?.version_number ?? null,
    latestForkVersionSavedAt: latestVersion ? Date.parse(latestVersion.created_at) : null,
  });
  const { data } = wiringQuery;
  const state = loadState(wiringQuery, undefined, hasConnections);
  const { data: deviceNames } = useAllDeviceNames();
  // The refusal's held ports are on the reservation's own devices: named
  // through the shared name source (issue #2141), so an instance device or a
  // granted switch is named too, and words stand where no name can be had.
  // (The hook keys on the sorted ids, so a new array each render asks nothing again.)
  const refusalDeviceIds = (refusal?.details?.ports ?? []).map((p) => p.device_id);
  const refusalNames = useDeviceNames(refusalDeviceIds, { enabled: refusalDeviceIds.length > 0 });
  const retry = useRetryReservationWiring();

  if (state === "loading") {
    return <p className="text-xs text-gray-400 text-center py-8">Loading wiring status...</p>;
  }

  // A failed refresh keeps the rows already read and says so above them (the
  // list polls while wiring is in flight, so one failed poll must not blank it).
  if (state === "error") {
    return (
      <LoadError
        what="wiring status"
        error={wiringQuery.error}
        onRetry={() => void wiringQuery.refetch()}
        retrying={wiringQuery.isFetching}
      />
    );
  }
  const refreshNotice = (
    <LoadErrorNotice what="wiring status" query={wiringQuery} isValid={hasConnections} />
  );
  // Without the newest saved version the tab cannot tell that a save is still being
  // applied, and does not follow it. A refusal says why the fork is not there itself.
  const forkNotice = refusal === null && (
    <ReadFailure
      what="the newest saved wiring"
      query={forkQuery}
      isValid={hasVersions}
      note="A save made in the last moments may not show in the rows below."
      of={reservationId}
    />
  );
  // An ACTIVE reservation whose wiring was refused says why, in place of the
  // empty line (and above any rows an earlier wiring left).
  const refusalNotice = refusal && (
    <WiringRefusalNotice refusal={refusal} deviceText={refusalNames.text} />
  );

  const connections = data?.connections ?? [];

  if (connections.length === 0) {
    return (
      <div className="space-y-3">
        {refreshNotice}
        {forkNotice}
        {refusalNotice || (
          <p className="text-sm text-gray-400 text-center py-8">
            No per-connection wiring for this reservation.
          </p>
        )}
      </div>
    );
  }

  // A single retry button reattempts every hardware-retryable FAILED row across
  // all layers at once, matching the endpoint's all-FAILED semantics. It renders
  // only for an ACTIVE reservation with at least one retryable FAILED row (the
  // endpoint 409s for a non-provisioned reservation, and a retry with nothing to
  // retry is a no-op).
  const hasRetryable = connections.some((c) => isFailedRow(c) && c.retryable);
  const failedCount = connections.filter(isFailedRow).length;

  // Group rows by layer, in fixed L1/L2/L3 order; a section renders only when it
  // has rows, so an L1-only reservation still reads as a single flat list under
  // one heading.
  const sections = LAYER_ORDER.map((layer) => ({
    layer,
    rows: connections.filter((c) => rowLayer(c) === layer),
  })).filter((s) => s.rows.length > 0);

  return (
    <div className="space-y-3">
      {refreshNotice}
      {forkNotice}
      {refusalNotice}
      <div className="flex items-center gap-3 text-xs text-gray-500">
        <span>
          Applied fork version:{" "}
          <span className="font-medium text-gray-700">
            {data?.last_applied_fork_version ?? "none"}
          </span>
        </span>
        {data?.frozen && (
          <span className="px-1.5 py-0.5 rounded bg-gray-200 text-gray-700 font-medium">
            Frozen
          </span>
        )}
        {failedCount > 0 && (
          <span className="px-1.5 py-0.5 rounded bg-red-100 text-red-700 font-medium">
            {failedCount} failed
          </span>
        )}
        {active && hasRetryable && (
          <button
            onClick={() => retry.mutate(reservationId)}
            disabled={retry.isPending}
            className="ml-auto text-xs px-2.5 py-1.5 rounded bg-blue-600 text-white hover:bg-blue-700 disabled:opacity-50"
          >
            {retry.isPending ? "Retrying..." : "Retry failed"}
          </button>
        )}
      </div>

      {sections.map((section) => (
        <div key={section.layer} className="space-y-2">
          <p className="text-xs font-medium text-gray-500 uppercase tracking-wide">
            {LAYER_HEADINGS[section.layer]}
          </p>
          {section.rows.map((conn) => (
            <ConnectionRow
              key={conn.id}
              conn={conn}
              frozen={data?.frozen ?? false}
              deviceNames={deviceNames}
            />
          ))}
        </div>
      ))}
    </div>
  );
}
