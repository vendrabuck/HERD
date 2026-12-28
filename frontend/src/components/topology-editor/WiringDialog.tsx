import { useCallback, useMemo, useState } from "react";
import { Trash2 } from "lucide-react";
import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { usePortAvailability } from "./wiring/usePortAvailability";
import { EMPTY_ID_SET } from "./wiring/portAvailability";
import type { PortRowVisual, Side } from "./wiring/PortColumn";
import { PortPicker } from "./wiring/PortPicker";
import { usePortPicker } from "./wiring/usePortPicker";
import { LayerSegmentedControl } from "./wiring/LayerSegmentedControl";
import { LayerBadge } from "./wiring/LayerBadge";
import { LAYER_STYLES } from "./edges/layerStyles";
import { resolveEdgeStroke } from "./edges/edgeStatus";
import { genId } from "@/lib/id";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { EdgeLayerType } from "@/types/topology.types";
import type { TopologyType } from "@/types/device.types";
import type { Port } from "@/types/port.types";

export interface SessionConnection {
  id: string;
  sourcePortId: string;
  sourcePortName: string;
  targetPortId: string;
  targetPortName: string;
  layer: EdgeLayerType;
  // True only when both ports carry a registered physical connection (any
  // connection, not necessarily to each other): pathfind, run separately by
  // the editor once the edge lands on the canvas, is the real reachability
  // authority. A free-but-unwired port is still allowed (soft warn) and
  // lands false, matching the existing LayerEdge "uncabled port" treatment.
  portsCabled: boolean;
}

export interface WiringDialogProps {
  open: boolean;
  sourceDeviceId: string;
  sourceDeviceName: string;
  sourceTopologyType: TopologyType;
  targetDeviceId: string;
  targetDeviceName: string;
  targetTopologyType: TopologyType;
  defaultLayer: EdgeLayerType;
  // Ports already wired to the counterpart device by an EXISTING canvas
  // edge (issue #517 review item 8): render WIRED/unavailable exactly like
  // a port used earlier in this session, so the same port pair cannot be
  // drawn twice across dialog sessions or after a reload.
  existingWiredSourcePortIds?: ReadonlySet<string>;
  existingWiredTargetPortIds?: ReadonlySet<string>;
  onConfirm: (connections: SessionConnection[]) => void;
  onCancel: () => void;
}

// Issue #531 (layer half, decided as canvas-annotation-only, ADR 0009 option
// C): the per-line layer is recorded on the canvas edge but provisioning
// derives L2 membership and L3 route adjacency from the resolved path hops,
// not from this field. Surfaced as a hover tooltip on both layer controls
// below so the annotation-only behavior is discoverable without another
// permanent line of dialog text.
const LAYER_TOOLTIP =
  "Recorded on the canvas as the intended layer for this line. Provisioning derives L2 VLAN " +
  "membership and L3 routes from the resolved path, so this selection does not change what is " +
  "configured.";

function buildVisuals(
  ports: Port[],
  cabled: Set<string>,
  backbone: Set<string>,
  sessionByPortId: Map<string, EdgeLayerType>,
  canvasWiredIds: ReadonlySet<string>,
): Map<string, PortRowVisual> {
  const map = new Map<string, PortRowVisual>();
  for (const port of ports) {
    const sessionLayer = sessionByPortId.get(port.id);
    if (sessionLayer) {
      map.set(port.id, { status: "session-wired", layer: sessionLayer, cabled: cabled.has(port.name) });
    } else if (backbone.has(port.name)) {
      map.set(port.id, { status: "backbone", cabled: cabled.has(port.name) });
    } else if (canvasWiredIds.has(port.id)) {
      map.set(port.id, { status: "canvas-wired", cabled: cabled.has(port.name) });
    } else {
      map.set(port.id, { status: "free", cabled: cabled.has(port.name) });
    }
  }
  return map;
}

// Shared by addLine and the "Connect 1:1 in order" loop: both build the exact
// same SessionConnection shape from a source port, a target port, and the
// session's current default layer.
function buildSessionConnection(
  src: Port,
  tgt: Port,
  layer: EdgeLayerType,
  sourceCabled: Set<string>,
  targetCabled: Set<string>,
): SessionConnection {
  return {
    id: genId(),
    sourcePortId: src.id,
    sourcePortName: src.name,
    targetPortId: tgt.id,
    targetPortName: tgt.name,
    layer,
    portsCabled: sourceCabled.has(src.name) && targetCabled.has(tgt.name),
  };
}

export function WiringDialog({
  open,
  sourceDeviceId,
  sourceDeviceName,
  sourceTopologyType,
  targetDeviceId,
  targetDeviceName,
  targetTopologyType,
  defaultLayer,
  existingWiredSourcePortIds = EMPTY_ID_SET,
  existingWiredTargetPortIds = EMPTY_ID_SET,
  onConfirm,
  onCancel,
}: WiringDialogProps) {
  const availability = usePortAvailability(sourceDeviceId, targetDeviceId);
  const { source, target, connectionsUnknown } = availability;

  const [sessionConnections, setSessionConnections] = useState<SessionConnection[]>([]);
  const [newLineLayer, setNewLineLayer] = useState<EdgeLayerType>(defaultLayer);
  const [selectedLineId, setSelectedLineId] = useState<string | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);

  const sourceSessionByPortId = useMemo(() => {
    const map = new Map<string, EdgeLayerType>();
    for (const c of sessionConnections) map.set(c.sourcePortId, c.layer);
    return map;
  }, [sessionConnections]);
  const targetSessionByPortId = useMemo(() => {
    const map = new Map<string, EdgeLayerType>();
    for (const c of sessionConnections) map.set(c.targetPortId, c.layer);
    return map;
  }, [sessionConnections]);

  const sourceVisuals = useMemo(
    () =>
      buildVisuals(source.ports, source.cabled, source.backbone, sourceSessionByPortId, existingWiredSourcePortIds),
    [source.ports, source.cabled, source.backbone, sourceSessionByPortId, existingWiredSourcePortIds],
  );
  const targetVisuals = useMemo(
    () =>
      buildVisuals(target.ports, target.cabled, target.backbone, targetSessionByPortId, existingWiredTargetPortIds),
    [target.ports, target.cabled, target.backbone, targetSessionByPortId, existingWiredTargetPortIds],
  );
  const visuals: Record<Side, Map<string, PortRowVisual>> = useMemo(
    () => ({ source: sourceVisuals, target: targetVisuals }),
    [sourceVisuals, targetVisuals],
  );

  const addLine = useCallback(
    (src: Port, tgt: Port) => {
      const conn = buildSessionConnection(src, tgt, newLineLayer, source.cabled, target.cabled);
      setSessionConnections((prev) => [...prev, conn]);
      return null;
    },
    [newLineLayer, source.cabled, target.cabled],
  );

  const picker = usePortPicker({ availability, visuals, disabled: connectionsUnknown, addLine });
  const { armed, dragFrom, freeShown, freeCounts, errorMessage, setErrorMessage, disarm } = picker;

  const handleLayerChange = useCallback((lineId: string, layer: EdgeLayerType) => {
    setSessionConnections((prev) => prev.map((c) => (c.id === lineId ? { ...c, layer } : c)));
    setNewLineLayer(layer);
  }, []);

  const handleRemoveLine = useCallback((lineId: string) => {
    setSessionConnections((prev) => prev.filter((c) => c.id !== lineId));
    setSelectedLineId((current) => (current === lineId ? null : current));
  }, []);

  const handleConnectOneToOne = useCallback(() => {
    if (connectionsUnknown) return;
    const n = Math.min(freeShown.source.length, freeShown.target.length);
    if (n === 0) {
      setErrorMessage("No free ports left to pair");
      return;
    }
    const newConns: SessionConnection[] = [];
    for (let i = 0; i < n; i++) {
      newConns.push(buildSessionConnection(freeShown.source[i], freeShown.target[i], newLineLayer, source.cabled, target.cabled));
    }
    setSessionConnections((prev) => [...prev, ...newConns]);
    // Whatever was armed may now be part of the batch above. The "nothing to
    // pair" path leaves it: an error should not drop the user's selection.
    disarm(null);
  }, [connectionsUnknown, freeShown, source.cabled, target.cabled, newLineLayer, setErrorMessage, disarm]);

  const handleConfirm = useCallback(() => {
    if (sessionConnections.length === 0 || connectionsUnknown) return;
    onConfirm(sessionConnections);
  }, [sessionConnections, connectionsUnknown, onConfirm]);

  const hint = dragFrom
    ? "Release on a highlighted port"
    : armed
      ? <><bdi className={BREAK_ANYWHERE_CLASS}>{containedText(armed.port.name)}</bdi> selected. Click a target port to connect</>
      : "Drag from a source port to a target port, or click one then the other";

  const confirmLabel = useMemo(() => {
    if (sessionConnections.length === 0) return "Add connections";
    // The "(keeps 1 per pair)" caveat (issue #517 review item 4) is gone: issue
    // #531 made resolve_canvas_wiring honor each staged line's own ports, so
    // provisioning no longer collapses same-pair lines to one wire.
    return sessionConnections.length === 1
      ? "Add 1 connection"
      : `Add ${sessionConnections.length} connections`;
  }, [sessionConnections.length]);

  return (
    <Modal
      open={open}
      onClose={onCancel}
      title={
        <>
          Wire <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(sourceDeviceName)}</bdi> to <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(targetDeviceName)}</bdi>
        </>
      }
      className="max-w-[824px]"
      bodyClassName="p-0"
    >
      <div className="flex flex-col max-h-[calc(96vh-56px)]">
        <PortPicker
          picker={picker}
          devices={{
            source: { name: sourceDeviceName, topologyType: sourceTopologyType },
            target: { name: targetDeviceName, topologyType: targetTopologyType },
          }}
          header={
            <div className="flex items-center gap-2">
              <span className="text-xs font-medium text-gray-600">New lines</span>
              <LayerSegmentedControl
                value={newLineLayer}
                onChange={setNewLineLayer}
                size="sm"
                testIdPrefix="new-line-layer"
                title={LAYER_TOOLTIP}
              />
            </div>
          }
          hint={hint}
          lines={sessionConnections}
          emptyText="No connections yet"
          lineTestId="wiring-line"
          lineStyle={(c) => LAYER_STYLES[c.layer]}
          onAreaClick={() => setSelectedLineId(null)}
          renderLineControl={(c) =>
            selectedLineId === c.id ? (
              <div className="flex items-center gap-1 bg-white border border-gray-200 rounded-md shadow-xl px-1 py-1">
                <LayerSegmentedControl
                  value={c.layer}
                  onChange={(l) => handleLayerChange(c.id, l)}
                  size="xs"
                  testIdPrefix={`line-layer-${c.id}`}
                  title={LAYER_TOOLTIP}
                />
                <div className="w-px h-4 bg-gray-200 mx-0.5" />
                <button
                  type="button"
                  onClick={() => handleRemoveLine(c.id)}
                  aria-label={`Delete line ${c.sourcePortName} to ${c.targetPortName}`}
                  className="p-1 rounded text-gray-500 hover:text-red-600 hover:bg-red-50"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ) : (
              <LayerBadge layer={c.layer} onClick={() => setSelectedLineId(c.id)} testId={`line-pill-${c.id}`} />
            )
          }
        />

        {reviewOpen && (
          <div
            data-testid="review-strip"
            className="bg-gray-50 border-t border-gray-200 max-h-[168px] overflow-y-auto"
          >
            {sessionConnections.map((c) => {
              // The pre-confirm signal restored (issue #517 review round 3
              // item 6): pathValid is unresolved pre-confirm (the edge is
              // not on the canvas yet), so this only ever surfaces the
              // uncabled case, but that is exactly what the review strip
              // should show before the user commits.
              const status = resolveEdgeStroke({ layer: c.layer, portsCabled: c.portsCabled });
              return (
                <div
                  key={c.id}
                  className="flex items-center gap-2 px-3 py-1 text-xs border-b border-gray-100 last:border-b-0"
                >
                  <span className="font-mono">{c.sourcePortName}</span>
                  <span className="text-gray-400">to</span>
                  <span className="font-mono">{c.targetPortName}</span>
                  <LayerBadge layer={c.layer} strokeOverride={status.stroke} />
                  {status.statusLabel && (
                    <span className="text-[10px]" style={{ color: status.stroke }}>
                      {status.statusLabel}
                    </span>
                  )}
                  <button
                    type="button"
                    onClick={() => handleRemoveLine(c.id)}
                    aria-label={`Remove ${c.sourcePortName} to ${c.targetPortName}`}
                    className="ml-auto text-gray-400 hover:text-gray-600"
                  >
                    &times;
                  </button>
                </div>
              );
            })}
          </div>
        )}

        <div className="flex items-center gap-3 px-4 py-3 border-t border-gray-200">
          <div className="flex-1 min-w-0">
            <p className="text-xs text-gray-500">
              Free ports: {freeCounts.source} source, {freeCounts.target} target
            </p>
            <p data-testid="layer-annotation-note" className="text-[11px] text-gray-500 mt-0.5">
              Layer is recorded on the canvas per line; provisioning derives L2 and L3 from the
              resolved path.
            </p>
            {errorMessage && <p className="text-xs text-red-600 mt-0.5">{errorMessage}</p>}
          </div>
          <Button variant="ghost" size="sm" onClick={() => setReviewOpen((v) => !v)}>
            Review ({sessionConnections.length})
          </Button>
          <Button variant="outline" size="sm" onClick={handleConnectOneToOne} disabled={connectionsUnknown}>
            Connect 1:1 in order
          </Button>
          <Button variant="secondary" size="sm" onClick={onCancel}>
            Cancel
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={handleConfirm}
            disabled={sessionConnections.length === 0 || connectionsUnknown}
          >
            {confirmLabel}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
