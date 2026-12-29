import { useMemo } from "react";
import { usePorts } from "@/api/ports";
import { useDeviceConnections } from "@/api/connections";
import { computeBackboneNames, computeCabledNames } from "./portAvailability";
import { loadState, noEntries, refreshFailed, type LoadState } from "@/lib/loadState";
import type { Port } from "@/types/port.types";
import type { Connection } from "@/types/connection.types";

// Module-level, reused across every render and every call (issue #517
// review round 3 item 1): `const { data: x = [] } = usePorts(...)` fabricates
// a BRAND NEW `[]` on every single render for as long as `data` is
// `undefined` (before the query resolves, or on error), because a
// destructuring default re-evaluates its expression each time, unlike a
// module-level constant. A fresh reference defeats every memo built on it and
// renders both port columns again, and in a component that also sets state from
// an effect on it (as the wiring dialog once did for its lines) it is a
// "Maximum update depth exceeded" crash on the first mount. Every "no data
// yet" case must resolve to the SAME object reference.
const NO_PORTS: Port[] = [];
const NO_CONNECTIONS: Connection[] = [];

/**
 * A side whose ports or cabling could not be loaded (issue #1320): the column
 * shows `LoadError` for `what` with Retry instead of its ports, so a failed
 * ports read never reads "No ports configured" and a failed connections read
 * never shows every port as free to cable.
 */
export interface PortSideLoadError {
  what: string;
  error: unknown;
  retry: () => void;
  retrying: boolean;
}

export interface PortSideData {
  // The device whose ports these are; "" while none is chosen.
  deviceId: string;
  ports: Port[];
  // The ports or the connections are still being read, a read that waits for the
  // network included: no port is shown before what is known of it can be.
  isLoading: boolean;
  // The device's connections as cabling answered them.
  connections: Connection[];
  // Port names with a registered physical connection (see portAvailability).
  cabled: Set<string>;
  // Port names that end a shared connection (ADR 0019 BB-PROT-6): shown as
  // backbone and never the end of a drawn link.
  backbone: Set<string>;
  // Set when this side's ports or its connections failed to load (the ports
  // failure wins when both did); null otherwise.
  loadError: PortSideLoadError | null;
  // Set when what is shown is an earlier answer and the last read of it failed.
  refreshError: PortSideLoadError | null;
}

export interface PortAvailabilityResult {
  source: PortSideData;
  target: PortSideData;
  // True while the ports of a chosen device, or its connections, are not known:
  // the read is in flight or waits for the network, or it failed with nothing
  // loaded (issue #1320). Neither a list that never arrived nor a status worked
  // out from one may be acted on (issue #517 review item 6), so nothing is picked
  // or confirmed while this is true.
  portsUnknown: boolean;
}

/** The slice of a TanStack Query result this hook reads. */
interface SideQuery<T> {
  data: T | undefined;
  isError: boolean;
  isFetching: boolean;
  error: unknown;
  refetch: () => unknown;
}

/** One of a side's two reads: its query, and what it holds that the picker can use. */
interface SideRead<T> {
  what: string;
  query: SideQuery<T[]>;
  state: LoadState;
  list: T[];
  refreshFailed: boolean;
}

/** `none` is the one empty list handed out while there is no usable answer. */
function sideRead<T>(what: string, query: SideQuery<T[]>, none: T[], isEntry: (entry: T) => boolean): SideRead<T> {
  const isValid = (list: T[]) => list.every(isEntry);
  const state = loadState(query, noEntries, isValid);
  return {
    what,
    query,
    state,
    list: state === "loaded" ? (query.data ?? none) : none,
    refreshFailed: refreshFailed(query, noEntries, isValid),
  };
}

const isText = (value: unknown) => typeof value === "string";
const isPort = (port: Port) => isText(port.id) && isText(port.name);
const isCable = (c: Connection) =>
  [c.device_a_id, c.port_a, c.device_b_id, c.port_b].every(isText);

/**
 * How a read failed and the way to try it again, memoized on the fields it reads so
 * the side object (and every memo chain downstream of it) stays referentially
 * stable while nothing about the failure changes.
 */
function useSideFailure(failed: SideRead<Port> | SideRead<Connection> | undefined): PortSideLoadError | null {
  const what = failed?.what;
  const { error, isFetching: retrying = false, refetch } = failed?.query ?? {};
  return useMemo(
    () => (what && refetch ? { what, error, retrying, retry: () => void refetch() } : null),
    [what, error, retrying, refetch],
  );
}

/** Everything the picker knows of one device's ports. */
function usePortSide(deviceId: string): { side: PortSideData; unknown: boolean } {
  const portsRead = sideRead("this device's ports", usePorts(deviceId), NO_PORTS, isPort);
  const connectionsRead = sideRead(
    "this device's connections",
    useDeviceConnections(deviceId),
    NO_CONNECTIONS,
    isCable,
  );
  // The ports' failure is the one shown when both failed.
  const reads = [portsRead, connectionsRead];
  const loadError = useSideFailure(reads.find((r) => r.state === "error"));
  const refreshError = useSideFailure(reads.find((r) => r.refreshFailed));
  const unread = (r: (typeof reads)[number]) => r.state === "loading" || r.state === "error";
  const { list: ports } = portsRead;
  const { list: connections } = connectionsRead;
  // No device chosen is nothing to wait for, though its queries never load.
  const isLoading = deviceId !== "" && reads.some((r) => r.state === "loading");
  const side = useMemo(
    () => ({
      deviceId,
      ports,
      isLoading,
      connections,
      cabled: computeCabledNames(connections, deviceId),
      backbone: computeBackboneNames(connections, deviceId),
      loadError,
      refreshError,
    }),
    [deviceId, ports, isLoading, connections, loadError, refreshError],
  );
  return { side, unknown: deviceId !== "" && reads.some(unread) };
}

/**
 * Shared ports+connections+availability derivation for every surface that picks
 * ports (issue #517 review item 10).
 *
 * The whole per-side object and the overall result are memoized (review item
 * 10b) so a caller downstream (WiringDialog builds several useMemo/
 * useLayoutEffect chains off `source`/`target`) gets a referentially stable
 * value across renders where nothing actually changed. This only holds if
 * usePorts/useDeviceConnections themselves return stable references for
 * unchanged data, which TanStack Query does via structural sharing; a test
 * mock that fabricates a fresh `[]` on every call breaks that guarantee same
 * as a real, buggy query client would, so test fixtures reuse one stable
 * empty-array constant instead of inlining `[]` per mock call.
 */
export function usePortAvailability(
  sourceDeviceId: string,
  targetDeviceId: string,
): PortAvailabilityResult {
  const { side: source, unknown: sourceUnknown } = usePortSide(sourceDeviceId);
  const { side: target, unknown: targetUnknown } = usePortSide(targetDeviceId);
  const portsUnknown = sourceUnknown || targetUnknown;
  return useMemo(() => ({ source, target, portsUnknown }), [source, target, portsUnknown]);
}
