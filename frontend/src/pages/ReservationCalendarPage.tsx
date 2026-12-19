import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useCalendarReservations } from "@/api/reservations";
import { useAllDevices } from "@/api/inventory";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { loadState } from "@/lib/loadState";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import { getDayRange, getWeekRange, getMonthRange } from "@/utils/dateUtils";
import {
  assignLanes,
  calendarBlockExtent,
  laneBlockPosition,
  laneRowMinHeightPx,
  type CalendarBlockExtent,
} from "@/lib/calendarLanes";
import type { Reservation, ReservationStatus } from "@/types/reservation.types";

type ViewMode = "day" | "week" | "month";

/**
 * The longest the timeline waits for the device names before it is drawn with
 * id labels anyway (issue #2137, RES-CAL-6): the bound of the refresh, login,
 * canvas batch, and availability calls. The API client has no timeout of its
 * own, so without this a device list that never answers would hold the
 * calendar on its loading line for as long as the page stays open. Counted
 * from the page's first render.
 */
export const CALENDAR_NAMES_WAIT_MS = 15000;

const ALL_STATUSES: ReservationStatus[] = [
  "ACTIVE",
  "PENDING",
  "PENDING_PROVISION",
  "COMPLETED",
  "CANCELLED",
  "FAILED",
];

const STATUS_COLORS: Record<string, string> = {
  ACTIVE: "bg-green-500",
  PENDING: "bg-yellow-500",
  PENDING_PROVISION: "bg-amber-500",
  COMPLETED: "bg-gray-400",
  CANCELLED: "bg-red-400",
  FAILED: "bg-red-600",
};

const STATUS_HOVER: Record<string, string> = {
  ACTIVE: "hover:bg-green-600",
  PENDING: "hover:bg-yellow-600",
  PENDING_PROVISION: "hover:bg-amber-600",
  COMPLETED: "hover:bg-gray-500",
  CANCELLED: "hover:bg-red-500",
  FAILED: "hover:bg-red-700",
};

/** One device row's blocks, in the calendar's (start time) order, with their lanes. */
interface RowLayout {
  blocks: Array<{ reservation: Reservation; extent: CalendarBlockExtent; lane: number }>;
  laneCount: number;
}

/**
 * Every device row's blocks and lanes (issue #1903), built once per answer and
 * range: one pass groups the reservations by device, keeping the answer's
 * order, which is by start time (the route orders by `start_time`), so a
 * row's tab order stays by time whatever lane a block takes; then each row is
 * laid out by `assignLanes` over the drawn extents (RES-CAL-5).
 */
function buildRowLayouts(
  reservations: readonly Reservation[],
  rangeStartMs: number,
  rangeEndMs: number,
): Map<string, RowLayout> {
  const byDevice = new Map<string, Reservation[]>();
  for (const r of reservations) {
    for (const did of new Set(r.device_ids)) {
      const row = byDevice.get(did);
      if (row) row.push(r);
      else byDevice.set(did, [r]);
    }
  }
  const layouts = new Map<string, RowLayout>();
  for (const [deviceId, rowReservations] of byDevice) {
    const extents = rowReservations.map((r) =>
      calendarBlockExtent(r.start_time, r.end_time, rangeStartMs, rangeEndMs),
    );
    const { lanes, laneCount } = assignLanes(
      extents.map((e, i) => ({ id: rowReservations[i].id, startMs: e.startMs, endMs: e.endMs })),
    );
    layouts.set(deviceId, {
      blocks: rowReservations.map((reservation, i) => ({
        reservation,
        extent: extents[i],
        lane: lanes[i],
      })),
      laneCount,
    });
  }
  return layouts;
}

function getRange(mode: ViewMode, date: Date) {
  if (mode === "day") return getDayRange(date);
  if (mode === "month") return getMonthRange(date);
  return getWeekRange(date);
}

function navigate(mode: ViewMode, date: Date, delta: number): Date {
  const d = new Date(date);
  if (mode === "day") d.setDate(d.getDate() + delta);
  else if (mode === "week") d.setDate(d.getDate() + delta * 7);
  else d.setMonth(d.getMonth() + delta);
  return d;
}

function formatColumnHeader(date: Date, mode: ViewMode): string {
  if (mode === "month") return date.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return date.toLocaleDateString(undefined, { weekday: "short", month: "short", day: "numeric" });
}

function getTimeColumns(start: Date, end: Date, mode: ViewMode): Date[] {
  const cols: Date[] = [];
  const cur = new Date(start);
  if (mode === "day") {
    // 24 hourly columns
    for (let h = 0; h < 24; h++) {
      const d = new Date(cur);
      d.setHours(h, 0, 0, 0);
      cols.push(d);
    }
  } else {
    while (cur < end) {
      cols.push(new Date(cur));
      cur.setDate(cur.getDate() + 1);
    }
  }
  return cols;
}

function formatDayHeader(date: Date): string {
  return `${date.getHours().toString().padStart(2, "0")}:00`;
}

export function ReservationCalendarPage() {
  const [viewMode, setViewMode] = useState<ViewMode>("week");
  const [currentDate, setCurrentDate] = useState(new Date());
  const [selectedReservation, setSelectedReservation] = useState<Reservation | null>(null);
  const [statusFilter, setStatusFilter] = useState<ReservationStatus[]>([...ALL_STATUSES]);

  const { start, end } = getRange(viewMode, currentDate);
  const rangeStartIso = start.toISOString();
  const rangeEndIso = end.toISOString();

  const calendarQuery = useCalendarReservations({
    range_start: rangeStartIso,
    range_end: rangeEndIso,
    status: statusFilter.length < ALL_STATUSES.length ? statusFilter : undefined,
  });

  const { data: reservations, isLoading } = calendarQuery;

  // Once per answer and range: a re-render for the detail modal, say, keeps it.
  const rowLayouts = useMemo(() => {
    const range = getRange(viewMode, currentDate);
    return buildRowLayouts(reservations ?? [], range.start.getTime(), range.end.getTime());
  }, [reservations, viewMode, currentDate]);

  const devicesQuery = useAllDevices();
  const devices = devicesQuery.data;

  // Issue #2137 (RES-CAL-6): the rows are sorted by device name, so they are
  // drawn only once the device list has answered or failed, never first by id
  // and then again by name (the same rows moving under the user). Names are a
  // label, never a gate: a failed read, or none within CALENDAR_NAMES_WAIT_MS,
  // draws the rows with id labels. The latch is set once per page and never
  // cleared, so a later refetch of the list (which puts a failed query back
  // to pending) never takes the drawn timeline away again.
  const namesSettled = devices !== undefined || devicesQuery.isError;
  const [namesReady, setNamesReady] = useState(namesSettled);
  if (namesSettled && !namesReady) setNamesReady(true);
  useEffect(() => {
    if (namesReady) return;
    const timer = setTimeout(() => setNamesReady(true), CALENDAR_NAMES_WAIT_MS);
    return () => clearTimeout(timer);
  }, [namesReady]);

  const deviceNames = useMemo(() => {
    const map = new Map<string, string>();
    if (devices) {
      for (const d of devices) {
        map.set(d.id, d.name);
      }
    }
    return map;
  }, [devices]);

  // Build device rows from reservations
  const deviceRows = useMemo(() => {
    if (!reservations) return [];
    const deviceIdSet = new Set<string>();
    for (const r of reservations) {
      for (const did of r.device_ids) {
        deviceIdSet.add(did);
      }
    }
    return Array.from(deviceIdSet).sort((a, b) => {
      const na = deviceNames.get(a) || a;
      const nb = deviceNames.get(b) || b;
      return na.localeCompare(nb);
    });
  }, [reservations, deviceNames]);

  const columns = getTimeColumns(start, end, viewMode);
  const hasRows = reservations !== undefined && reservations.length > 0;

  const toggleStatus = (s: ReservationStatus) => {
    setStatusFilter((prev) =>
      prev.includes(s) ? prev.filter((x) => x !== s) : [...prev, s]
    );
  };

  const headerLabel = viewMode === "day"
    ? start.toLocaleDateString(undefined, { weekday: "long", year: "numeric", month: "long", day: "numeric" })
    : viewMode === "month"
    ? start.toLocaleDateString(undefined, { year: "numeric", month: "long" })
    : `${start.toLocaleDateString(undefined, { month: "short", day: "numeric" })} - ${new Date(end.getTime() - 86400000).toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" })}`;

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-6">
        {/* Tab toggle */}
        <div className="flex items-center gap-4 mb-4">
          <Link
            to="/reservations"
            className="text-sm px-3 py-1.5 rounded text-gray-500 hover:text-gray-900 hover:bg-gray-100"
          >
            My Reservations
          </Link>
          <span className="text-sm px-3 py-1.5 rounded bg-gray-900 text-white">
            Calendar
          </span>
        </div>

        {/* Controls */}
        <div className="flex items-center justify-between mb-4 flex-wrap gap-2">
          <div className="flex items-center gap-2">
            <button
              onClick={() => setCurrentDate(navigate(viewMode, currentDate, -1))}
              className="text-sm px-2 py-1 rounded border border-gray-300 hover:bg-gray-100"
            >
              Prev
            </button>
            <button
              onClick={() => setCurrentDate(new Date())}
              className="text-sm px-2 py-1 rounded border border-gray-300 hover:bg-gray-100"
            >
              Today
            </button>
            <button
              onClick={() => setCurrentDate(navigate(viewMode, currentDate, 1))}
              className="text-sm px-2 py-1 rounded border border-gray-300 hover:bg-gray-100"
            >
              Next
            </button>
            <span className="text-sm font-medium text-gray-700 ml-2">{headerLabel}</span>
          </div>

          <div className="flex items-center gap-3">
            {/* View mode toggle */}
            <div className="flex rounded border border-gray-300 overflow-hidden">
              {(["day", "week", "month"] as ViewMode[]).map((m) => (
                <button
                  key={m}
                  onClick={() => setViewMode(m)}
                  className={`text-xs px-3 py-1 capitalize ${
                    viewMode === m ? "bg-gray-900 text-white" : "text-gray-600 hover:bg-gray-100"
                  }`}
                >
                  {m}
                </button>
              ))}
            </div>

            {/* Status filter */}
            <div className="flex items-center gap-2">
              {ALL_STATUSES.map((s) => (
                <label key={s} className="flex items-center gap-1 text-xs text-gray-600 cursor-pointer">
                  <input
                    type="checkbox"
                    checked={statusFilter.includes(s)}
                    onChange={() => toggleStatus(s)}
                    className="rounded border-gray-300"
                  />
                  {s}
                </label>
              ))}
            </div>
          </div>
        </div>

        {/* Timeline */}
        <div className="bg-white rounded-lg border border-gray-200 overflow-x-auto">
          <LoadErrorNotice what="the calendar" query={calendarQuery} className="m-4" />
          {(isLoading || (hasRows && !namesReady)) && (
            <p className="text-sm text-gray-400 text-center py-8">Loading calendar...</p>
          )}
          {loadState(calendarQuery) === "error" && (
            <LoadError
              what="the calendar"
              error={calendarQuery.error}
              onRetry={() => void calendarQuery.refetch()}
              retrying={calendarQuery.isFetching}
              className="m-4"
            />
          )}
          {reservations && reservations.length === 0 && !isLoading && (
            <p className="text-sm text-gray-400 text-center py-8">No reservations in this range</p>
          )}
          {hasRows && namesReady && (
            <div className="min-w-[800px]">
              {/* Header row */}
              <div className="flex border-b border-gray-200">
                <div className="w-40 shrink-0 px-3 py-2 text-xs font-medium text-gray-500 uppercase bg-gray-50 border-r border-gray-200">
                  Device
                </div>
                <div className="flex-1 flex">
                  {columns.map((col, i) => (
                    <div
                      key={i}
                      className="flex-1 px-1 py-2 text-xs text-center text-gray-500 bg-gray-50 border-r border-gray-100 last:border-r-0"
                    >
                      {viewMode === "day" ? formatDayHeader(col) : formatColumnHeader(col, viewMode)}
                    </div>
                  ))}
                </div>
              </div>

              {/* Device rows */}
              {deviceRows.map((deviceId) => {
                const layout = rowLayouts.get(deviceId);
                const laneCount = layout?.laneCount ?? 1;
                return (
                  <div key={deviceId} className="flex border-b border-gray-100 last:border-b-0">
                    <div className="w-40 shrink-0 px-3 py-3 text-sm text-gray-700 border-r border-gray-200 truncate" title={deviceNames.get(deviceId) || deviceId}>
                      {deviceNames.get(deviceId) || deviceId.slice(0, 8)}
                    </div>
                    <div className="flex-1 relative" style={{ minHeight: `${laneRowMinHeightPx(laneCount)}px` }}>
                      {/* Grid lines */}
                      <div className="absolute inset-0 flex pointer-events-none">
                        {columns.map((_, i) => (
                          <div key={i} className="flex-1 border-r border-gray-50 last:border-r-0" />
                        ))}
                      </div>
                      {/* Reservation blocks: overlapping ones in sub-lanes (issue #1903) */}
                      {layout?.blocks.map(({ reservation: r, extent, lane }) => {
                        const position = laneBlockPosition(lane, laneCount);
                        const vertical = position ? "" : " top-1 h-[calc(100%-8px)]";
                        return (
                          <button
                            key={`${r.id}-${deviceId}`}
                            onClick={() => setSelectedReservation(r)}
                            title={`${r.owner_name || r.user_id.slice(0, 8)}: ${r.purpose || "No purpose"}`}
                            className={`absolute${vertical} rounded overflow-hidden text-[10px] text-white cursor-pointer ${STATUS_COLORS[r.status]} ${STATUS_HOVER[r.status]}`}
                            style={{
                              left: `${extent.leftPct}%`,
                              width: `${extent.widthPct}%`,
                              ...(position && {
                                top: `${position.top}px`,
                                height: `${position.height}px`,
                              }),
                            }}
                          >
                            {/* The inset lives on the label, not the button: padding on the
                                button would floor its drawn width above `width` (#1903). */}
                            <span className="block truncate px-1">
                              {r.owner_name || r.user_id.slice(0, 8)}
                            </span>
                          </button>
                        );
                      })}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </div>

      <ReservationDetailModal
        reservation={selectedReservation}
        deviceNames={deviceNames}
        onClose={() => setSelectedReservation(null)}
      />
    </div>
  );
}
