import { Fragment, useMemo } from "react";
import { HIDDEN_DEVICE_LABEL, type DeviceLabel } from "@/lib/deviceLabels";
import { useDeviceNames, type DeviceNames } from "@/hooks/useDeviceNames";
import { usePathfindPairs } from "@/api/connections";
import type { DevicePair } from "@/api/connections";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { loadState } from "@/lib/loadState";
import type { PathHop } from "@/types/connection.types";

interface Props {
  deviceIds: string[];
  /** The names the reservation kept (`Reservation.device_names`). */
  keptNames?: Readonly<Record<string, string>>;
}

// A hop the server redacted (issue #763: a transit device outside this
// non-admin caller's visibility) carries no device_id and no port names. It
// still occupies its place in the path, so it renders as an anonymous hop:
// never the raw id, never a crash on the null. Any other hop, and each end of
// a route card, is named through the shared name source (issue #2141), so a
// switch granted to the viewer's group and their own instance devices read by
// name; where no name can be had, words, never the id.
function hopLabel(hop: PathHop, names: DeviceNames): DeviceLabel {
  if (!hop.device_id) return { text: HIDDEN_DEVICE_LABEL, named: false };
  return names.label(hop.device_id);
}

/** A label in a name's place: the name as it was, words in gray. */
function NameText({ label, className }: { label: DeviceLabel; className: string }) {
  return (
    <span className={`${className} ${label.named ? "text-gray-800" : "text-gray-500"}`}>
      {label.text}
    </span>
  );
}

function RouteHops({
  path,
  names,
}: {
  path: PathHop[];
  names: DeviceNames;
}) {
  return (
    <div className="flex items-center gap-1 overflow-x-auto py-2 px-1">
      {path.map((hop, idx) => (
        <Fragment key={idx}>
          {idx > 0 && (
            <div className="flex items-center gap-0.5 shrink-0 text-xs text-gray-400 font-mono">
              {path[idx - 1].port_out && <span>{path[idx - 1].port_out}</span>}
              <svg className="w-4 h-4" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
                <path strokeLinecap="round" strokeLinejoin="round" d="M9 5l7 7-7 7" />
              </svg>
              {hop.port_in && <span>{hop.port_in}</span>}
            </div>
          )}
          <div className="shrink-0 px-2.5 py-1.5 rounded border border-gray-200 bg-gray-50 text-center">
            <NameText label={hopLabel(hop, names)} className="text-xs font-medium whitespace-nowrap" />
          </div>
        </Fragment>
      ))}
    </div>
  );
}

function RouteCard({
  sourceId,
  targetId,
  reachable,
  hopCount,
  paths,
  names,
}: {
  sourceId: string;
  targetId: string;
  reachable: boolean;
  hopCount: number;
  paths: PathHop[][];
  names: DeviceNames;
}) {
  const routeCount = paths.length;

  return (
    <div className="border border-gray-200 rounded overflow-hidden">
      <div className="flex items-center gap-2 px-4 py-2 bg-gray-50 border-b border-gray-100">
        <NameText label={names.label(sourceId)} className="text-sm font-medium" />
        <svg className="w-4 h-4 text-gray-400 shrink-0" fill="none" viewBox="0 0 24 24" stroke="currentColor" strokeWidth={2}>
          <path strokeLinecap="round" strokeLinejoin="round" d="M17 8l4 4m0 0l-4 4m4-4H3" />
        </svg>
        <NameText label={names.label(targetId)} className="text-sm font-medium" />
        {reachable ? (
          <span className="ml-auto text-xs px-1.5 py-0.5 rounded bg-green-100 text-green-700 font-medium">
            {routeCount > 1 ? `${routeCount} routes, ` : ""}
            {hopCount} {hopCount === 1 ? "hop" : "hops"}
          </span>
        ) : (
          <span className="ml-auto text-xs px-1.5 py-0.5 rounded bg-red-100 text-red-700 font-medium">
            Unreachable
          </span>
        )}
      </div>
      {reachable ? (
        <div className="px-3 py-1 divide-y divide-gray-100">
          {paths.map((path, idx) => (
            <RouteHops key={idx} path={path} names={names} />
          ))}
        </div>
      ) : (
        <p className="text-xs text-gray-400 px-4 py-3">No physical path found between these devices.</p>
      )}
    </div>
  );
}

// What the tab shows (the newcomer walk, 2026-12-17): the cabling pathfind
// for every pair of booked devices, asked with no port (TOPO-PATH-1), so not
// the links drawn on the topology or the ports HERD wired for them, which the
// Wiring tab lists. Chains through the same sequence of devices collapse to one
// route carrying the ports of the first chain found, at most 256 per pair
// (TOPO-PATH-4), so a drawn eth1 to eth1 link can sit beside a route here
// through other ports, and parallel cables show as one route.
export const ROUTES_TAB_HEADING = "Possible routes between these devices";
export const ROUTES_TAB_NOTE =
  "The shortest chains of lab cables between each pair of booked devices: one route for each sequence of devices passed through, shown on the ports of the first such chain found, at most 256 routes per pair. What HERD wired for this reservation, and on which ports, is on the Wiring tab.";

export function ReservationRoutesTab({ deviceIds, keptNames }: Props) {
  const pairs = useMemo(() => {
    const result: DevicePair[] = [];
    for (let i = 0; i < deviceIds.length; i++) {
      for (let j = i + 1; j < deviceIds.length; j++) {
        result.push({ sourceDeviceId: deviceIds[i], targetDeviceId: deviceIds[j] });
      }
    }
    return result;
  }, [deviceIds]);

  const routesQuery = usePathfindPairs(pairs);
  const routeMap = routesQuery.data;
  const state = loadState(routesQuery);

  // The ids a card names: every booked device and every hop the routes pass.
  // Asked once the routes are in (the tab shows only its loading line before),
  // so the batch read is sent once for the whole tab, not again when the
  // routes add their hops.
  const namedIds = useMemo(() => {
    if (!routeMap) return [];
    const ids = new Set(deviceIds);
    for (const result of routeMap.values()) {
      for (const path of result.paths) {
        for (const hop of path) if (hop.device_id) ids.add(hop.device_id);
      }
    }
    return [...ids];
  }, [routeMap, deviceIds]);
  const names = useDeviceNames(namedIds, { kept: keptNames });

  if (deviceIds.length < 2) {
    return <p className="text-sm text-gray-400 text-center py-8">Routes require at least 2 devices.</p>;
  }

  if (state === "loading") {
    return <p className="text-xs text-gray-400 text-center py-8">Discovering routes...</p>;
  }

  if (state === "error") {
    return (
      <LoadError
        what="routes"
        error={routesQuery.error}
        onRetry={() => void routesQuery.refetch()}
        retrying={routesQuery.isFetching}
      />
    );
  }
  const refreshNotice = <LoadErrorNotice what="routes" query={routesQuery} />;

  const reachableRoutes = pairs.filter((p) => {
    const result = routeMap?.get(`${p.sourceDeviceId}::${p.targetDeviceId}`);
    return result?.reachable;
  });

  const unreachableRoutes = pairs.filter((p) => {
    const result = routeMap?.get(`${p.sourceDeviceId}::${p.targetDeviceId}`);
    return result && !result.reachable;
  });

  if (reachableRoutes.length === 0 && unreachableRoutes.length === 0) {
    return (
      <>
        {refreshNotice}
        <p className="text-sm text-gray-400 text-center py-8">No physical routes found between reservation devices.</p>
      </>
    );
  }

  return (
    <div className="space-y-3">
      {refreshNotice}
      <div>
        <h3 className="text-sm font-medium text-gray-800">{ROUTES_TAB_HEADING}</h3>
        <p className="text-xs text-gray-500">{ROUTES_TAB_NOTE}</p>
      </div>
      {reachableRoutes.map((p) => {
        const result = routeMap!.get(`${p.sourceDeviceId}::${p.targetDeviceId}`)!;
        return (
          <RouteCard
            key={`${p.sourceDeviceId}::${p.targetDeviceId}`}
            sourceId={p.sourceDeviceId}
            targetId={p.targetDeviceId}
            reachable={result.reachable}
            hopCount={result.hop_count}
            paths={result.paths}
            names={names}
          />
        );
      })}
      {unreachableRoutes.map((p) => (
        <RouteCard
          key={`${p.sourceDeviceId}::${p.targetDeviceId}`}
          sourceId={p.sourceDeviceId}
          targetId={p.targetDeviceId}
          reachable={false}
          hopCount={0}
          paths={[]}
          names={names}
        />
      ))}
    </div>
  );
}
