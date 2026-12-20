import { useState } from "react";

import { forkDeviceText, skippedEdgeText } from "@/lib/forkSaveResult";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { ForkConnectionDelta, ForkSaveResult } from "@/types/reservation.types";

interface ForkSaveResultToastProps {
  result: ForkSaveResult;
  onDismiss: () => void;
  // Device id to display name (`forkSaveDeviceLabels`). A device missing from
  // the map reads "Unknown device", one labelled "" reads "Unnamed device";
  // its id is never shown (issue #2140).
  deviceLabels?: Record<string, string>;
}

// One end of a released or built line, "<device> <port>" (issue #2140): the
// device's name and the port's name are operator text, each in its own <bdi>
// (issue #1854); the words for a device with no name are not.
function DeltaEnd({
  deviceId,
  port,
  deviceLabels,
}: {
  deviceId: string;
  port: string;
  deviceLabels: Record<string, string> | undefined;
}) {
  const device = forkDeviceText(deviceId, deviceLabels);
  return (
    <>
      {"name" in device ? (
        <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(device.name)}</bdi>
      ) : (
        device.words
      )}{" "}
      <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(port)}</bdi>
    </>
  );
}

function DeltaRow({
  delta,
  tone,
  deviceLabels,
}: {
  delta: ForkConnectionDelta;
  tone: "release" | "build";
  deviceLabels: Record<string, string> | undefined;
}) {
  const badge =
    tone === "release" ? "bg-amber-100 text-amber-800" : "bg-green-100 text-green-800";
  return (
    <li className="flex items-center gap-2 py-0.5">
      <span className={`text-[10px] font-semibold px-1 rounded ${badge}`}>{delta.layer}</span>
      <span className="font-mono text-[11px] text-gray-700 break-all">
        <DeltaEnd deviceId={delta.device_a_id} port={delta.port_a} deviceLabels={deviceLabels} /> to{" "}
        <DeltaEnd deviceId={delta.device_b_id} port={delta.port_b} deviceLabels={deviceLabels} />
      </span>
    </li>
  );
}

// Custom react-hot-toast body for a successful fork reconcile (ADR 0006
// Decision 6). Shows the released/built/unchanged counts (plus the L3 routes
// released and built when either is non-zero, issue #1321), expandable to the
// per-connection release and build lists, each end named by its device's
// name and its port (issue #2140). Lines the save could not wire on
// their chosen ports (issue #1007) are always listed, never behind the toggle.
export function ForkSaveResultToast({ result, onDismiss, deviceLabels }: ForkSaveResultToastProps) {
  const [expanded, setExpanded] = useState(false);
  const skipped = result.constrained_edges_skipped ?? [];
  const hasDetail = result.released.length > 0 || result.built.length > 0;
  // Issue #1321: the Layer 3 routing-intent reconcile's own counts (ADR 0014),
  // so a routing-only commit does not read as "built 0". An older response
  // without the fields reads as 0 for each.
  const routesReleased = result.l3_routes_released ?? 0;
  const routesBuilt = result.l3_routes_built ?? 0;

  return (
    <div className="bg-white border border-gray-200 rounded-lg shadow-lg px-4 py-3 max-w-md w-full">
      <div className="flex items-start gap-3">
        <div className="flex-1 min-w-0">
          <p className="text-sm font-semibold text-gray-900">Fork saved as v{result.version_number}</p>
          <p className="text-xs text-gray-600 mt-0.5">
            Released {result.released.length}, built {result.built.length}, unchanged{" "}
            {result.unchanged_count}
          </p>
          {(routesReleased > 0 || routesBuilt > 0) && (
            <p className="text-xs text-gray-600 mt-0.5">
              Routes released {routesReleased}, built {routesBuilt}
            </p>
          )}
          {!!result.element_attachments_skipped && result.element_attachments_skipped > 0 && (
            <p className="text-xs text-gray-600 mt-0.5">
              {result.element_attachments_skipped} element attachment
              {result.element_attachments_skipped === 1 ? "" : "s"} recorded (not wired)
            </p>
          )}
          {skipped.length > 0 && (
            <div className="mt-1" role="alert">
              <p className="text-xs font-semibold text-amber-800">
                {skipped.length} line{skipped.length === 1 ? "" : "s"} not wired: no cable path on
                the chosen ports
              </p>
              <ul>
                {skipped.map((edge, i) => (
                  <li
                    key={edge.edge_id ?? `skipped-${i}`}
                    className="text-[11px] font-mono text-amber-800 break-all"
                  >
                    {skippedEdgeText(edge, deviceLabels)}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {hasDetail && (
            <button
              onClick={() => setExpanded((v) => !v)}
              className="text-xs text-blue-600 hover:text-blue-800 mt-1"
            >
              {expanded ? "Hide detail" : "Show detail"}
            </button>
          )}
          {expanded && (
            <div className="mt-2 space-y-2">
              {result.released.length > 0 && (
                <div>
                  <p className="text-[11px] font-semibold uppercase text-amber-700">Released</p>
                  <ul>
                    {result.released.map((d, i) => (
                      <DeltaRow key={`rel-${i}`} delta={d} tone="release" deviceLabels={deviceLabels} />
                    ))}
                  </ul>
                </div>
              )}
              {result.built.length > 0 && (
                <div>
                  <p className="text-[11px] font-semibold uppercase text-green-700">Built</p>
                  <ul>
                    {result.built.map((d, i) => (
                      <DeltaRow key={`build-${i}`} delta={d} tone="build" deviceLabels={deviceLabels} />
                    ))}
                  </ul>
                </div>
              )}
            </div>
          )}
        </div>
        <button
          onClick={onDismiss}
          aria-label="Dismiss"
          className="text-gray-400 hover:text-gray-600 text-lg leading-none"
        >
          &times;
        </button>
      </div>
    </div>
  );
}
