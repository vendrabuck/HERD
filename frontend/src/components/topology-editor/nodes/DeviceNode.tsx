import { Handle, Position, type NodeProps } from "@xyflow/react";
import type { DeviceNode as DeviceNodeType } from "@/types/topology.types";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { isInstanceDevice, l3RoutesOf } from "@/lib/canvasNodes";
import { cn } from "@/lib/cn";
import { ownValue } from "@/lib/ownValue";
import { UNNAMED_DEVICE_LABEL, canvasText } from "@/lib/canvasValues";

const TOPOLOGY_COLORS: Record<string, string> = {
  PHYSICAL: "bg-blue-100 border-blue-400 text-blue-900",
  CLOUD: "bg-purple-100 border-purple-400 text-purple-900",
};

// Issue #989: a stored node can be typed deviceNode with no `data.device` (the
// seeded "BROKEN - Half-Wired Chain" topology). It renders as a neutral
// unknown-device box, keeping its handles so the edges that reference it still
// draw and the validator's missing_device result has something to point at.
function UnknownDeviceNode({ selected }: { selected?: boolean }) {
  return (
    <div
      data-testid="unknown-device-node"
      className={`
        relative rounded-lg border-2 border-dashed border-gray-400 bg-gray-50 p-3 min-w-[140px]
        text-gray-600 shadow-sm cursor-grab
        ${selected ? "ring-2 ring-offset-1 ring-yellow-400" : ""}
      `}
    >
      <Handle type="source" id="top" position={Position.Top} className="!bg-gray-500" />
      <Handle type="source" id="right" position={Position.Right} className="!bg-gray-500" />
      <div className="flex flex-col items-center gap-1">
        <span className="inline-block w-8 h-8 bg-gray-200 rounded" />
        <span className="text-sm font-semibold text-center leading-tight">Unknown device</span>
        <span className="text-xs text-gray-500">No device on this node</span>
      </div>
      <Handle type="source" id="bottom" position={Position.Bottom} className="!bg-gray-500" />
      <Handle type="source" id="left" position={Position.Left} className="!bg-gray-500" />
    </div>
  );
}

export function DeviceNode({ data, selected }: NodeProps<DeviceNodeType>) {
  const device = data?.device as DeviceNodeType["data"]["device"] | undefined;
  if (typeof device !== "object" || device === null) {
    return <UnknownDeviceNode selected={selected} />;
  }
  return <KnownDeviceNode data={data} device={device} selected={selected} />;
}

function KnownDeviceNode({
  data,
  device,
  selected,
}: {
  data: DeviceNodeType["data"];
  device: DeviceNodeType["data"]["device"];
  selected?: boolean;
}) {
  const isProposal = !!data.isProposal;
  // A previewed version draws as a ghost too, but nothing in it is proposed.
  const isGhost = isProposal || !!data.isPreview;
  const { l3ValidationInvalid } = data;
  // Issue #1784: a stored device that inventory did not answer for keeps its
  // stored fields, each text or null as cabling stores it; a field that is not
  // text draws as the fallback below, never as itself (for another type, a
  // second line behind cabling's check).
  const name = canvasText(device.name, UNNAMED_DEVICE_LABEL);
  const templateName = canvasText(device.template_name, "");
  const templateIcon = typeof device.template_icon === "string" ? device.template_icon : "";
  const topologyType = canvasText(device.topology_type, "");
  const status: unknown = device.status;
  const colorClass = ownValue(TOPOLOGY_COLORS, topologyType) ?? "bg-gray-100 border-gray-400";
  // Review fix F6 (issue #34): l3RoutesOf never throws on a malformed
  // persisted/imported `data.l3` ({} or {routes: null}); it reads [] instead
  // of crashing this node into the ErrorBoundary with no way back into the
  // editor to fix it.
  const routeCount = l3RoutesOf(data).length;
  // A dynamic instance has no ports, so no line starts or ends on it. Its handles stay, for a
  // line a canvas stored through the API may hold, and are neither seen nor dragged from.
  const isInstance = isInstanceDevice(device);
  const handle = {
    isConnectable: isInstance ? false : undefined,
    className: isInstance ? "!opacity-0 !pointer-events-none" : "!bg-gray-500",
  };

  return (
    <div
      className={`
        relative rounded-lg border-2 p-3 min-w-[140px] shadow-sm cursor-grab
        ${colorClass}
        ${selected ? "ring-2 ring-offset-1 ring-yellow-400" : ""}
        ${isGhost ? "border-dashed opacity-70" : ""}
      `}
    >
      {isProposal && (
        <span className="absolute -top-2 -right-2 text-[10px] font-bold px-1.5 py-0.5 rounded bg-purple-600 text-white shadow">
          PROPOSED
        </span>
      )}
      {routeCount > 0 && (
        // ADR 0014 Decision 4 (issue #34): a route-count badge so routing
        // intent is visible on the canvas without opening the Routing panel.
        // Red variant when the last validation run reported a BLOCKING
        // problem for this node (review fix F1: an l3_duplicate_route-only
        // result is informational and does not turn this red). Not built on
        // components/ui/StatusBadge.tsx (review fix F11 considered it): that
        // component is keyed by a fixed backend enum string with a pale
        // -100/-800 tone, for an inline status pill; this is a solid overlay
        // chip anchored to the canvas node's corner (the same treatment as
        // the PROPOSED badge above), showing a dynamic count rather than one
        // of a closed set of enum values, so it stays a `cn()`-composed span
        // instead.
        <span
          className={cn(
            "absolute -top-2 -left-2 text-[10px] font-bold px-1.5 py-0.5 rounded shadow",
            l3ValidationInvalid ? "bg-red-600 text-white" : "bg-slate-600 text-white",
          )}
        >
          {routeCount} route{routeCount === 1 ? "" : "s"}
        </span>
      )}
      <Handle type="source" id="top" position={Position.Top} {...handle} />
      <Handle type="source" id="right" position={Position.Right} {...handle} />

      <div className="flex flex-col items-center gap-1">
        {templateIcon ? (
          <img
            src={templateIcon}
            alt={templateName}
            className="w-8 h-8 object-contain"
          />
        ) : (
          <span className="inline-block w-8 h-8 bg-gray-300 rounded" />
        )}
        <span className="text-sm font-semibold text-center leading-tight">{name}</span>
        <TopoBadge type={topologyType} variant="onCanvas" />
        <span className="text-xs text-gray-500">{templateName}</span>
        {isInstance && <span className="text-xs text-gray-500">No ports</span>}
        {status !== "AVAILABLE" && (
          <span className="text-xs text-red-600 font-medium">{canvasText(status, "")}</span>
        )}
      </div>

      <Handle type="source" id="bottom" position={Position.Bottom} {...handle} />
      <Handle type="source" id="left" position={Position.Left} {...handle} />
    </div>
  );
}
