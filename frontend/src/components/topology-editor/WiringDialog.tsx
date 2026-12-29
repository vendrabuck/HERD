import { useCallback, useState } from "react";
import { Trash2 } from "lucide-react";
import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { usePortAvailability } from "./wiring/usePortAvailability";
import { EMPTY_ID_SET } from "./wiring/portAvailability";
import { portKey, portVisuals } from "./wiring/portRule";
import { PortName } from "./wiring/PortName";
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

const NO_REFUSAL = () => null;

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

  const [newLineLayer, setNewLineLayer] = useState<EdgeLayerType>(defaultLayer);

  const visualsOf = useCallback(
    (lines: SessionConnection[]) => {
      const taken = (portIdOf: (c: SessionConnection) => string, deviceId: string) =>
        new Map(lines.map((c) => [portKey(deviceId, portIdOf(c)), c.layer]));
      return {
        source: portVisuals(source, {
          taken: taken((c) => c.sourcePortId, source.deviceId),
          canvasWired: existingWiredSourcePortIds,
          refusesBackbone: true,
        }),
        target: portVisuals(target, {
          taken: taken((c) => c.targetPortId, target.deviceId),
          canvasWired: existingWiredTargetPortIds,
          refusesBackbone: true,
        }),
      };
    },
    [source, target, existingWiredSourcePortIds, existingWiredTargetPortIds],
  );

  const newLine = useCallback(
    (src: Port, tgt: Port): SessionConnection => ({
      id: genId(),
      sourcePortId: src.id,
      sourcePortName: src.name,
      targetPortId: tgt.id,
      targetPortName: tgt.name,
      layer: newLineLayer,
      portsCabled: source.cabled.has(src.name) && target.cabled.has(tgt.name),
    }),
    [newLineLayer, source.cabled, target.cabled],
  );

  const picker = usePortPicker({
    availability,
    visualsOf,
    disabled: connectionsUnknown,
    newLine,
    pairRefusal: NO_REFUSAL,
  });
  const { lines, setLines, armed, dragFrom, freeShown, setErrorMessage, disarm } = picker;

  const handleLayerChange = useCallback(
    (lineId: string, layer: EdgeLayerType) => {
      setLines((prev) => prev.map((c) => (c.id === lineId ? { ...c, layer } : c)));
      setNewLineLayer(layer);
    },
    [setLines],
  );

  const handleConnectOneToOne = useCallback(() => {
    if (connectionsUnknown) return;
    const n = Math.min(freeShown.source.length, freeShown.target.length);
    if (n === 0) {
      setErrorMessage("No free ports left to pair");
      return;
    }
    const added = Array.from({ length: n }, (_, i) => newLine(freeShown.source[i], freeShown.target[i]));
    setLines((prev) => [...prev, ...added]);
    // Whatever was armed may now be part of the batch above. The "nothing to
    // pair" path leaves it: an error should not drop the user's selection.
    disarm(null);
  }, [connectionsUnknown, freeShown, newLine, setLines, setErrorMessage, disarm]);

  const handleConfirm = useCallback(() => {
    if (lines.length === 0 || connectionsUnknown) return;
    onConfirm(lines);
  }, [lines, connectionsUnknown, onConfirm]);

  const hint = dragFrom
    ? "Release on a highlighted port"
    : armed
      ? <><PortName name={armed.port.name} /> selected. Click a target port to connect</>
      : "Drag from a source port to a target port, or click one then the other";

  const confirmLabel =
    lines.length === 0
      ? "Add connections"
      : lines.length === 1
        ? "Add 1 connection"
        : `Add ${lines.length} connections`;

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
          emptyText="No connections yet"
          lineTestId="wiring-line"
          lineStyle={(c) => LAYER_STYLES[c.layer]}
          renderLineControl={(c) =>
            picker.selectedLineId === c.id ? (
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
                  onClick={() => picker.removeLine(c.id)}
                  aria-label={`Delete line ${c.sourcePortName} to ${c.targetPortName}`}
                  className="p-1 rounded text-gray-500 hover:text-red-600 hover:bg-red-50"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ) : (
              <LayerBadge layer={c.layer} onClick={() => picker.selectLine(c.id)} testId={`line-pill-${c.id}`} />
            )
          }
          sideNames={{ source: "source", target: "target" }}
          reviewMarks={(c) => {
            // A line drawn here has no resolved path yet, so this only ever says
            // that a port has no cable, before the line is on the canvas.
            const status = resolveEdgeStroke({ layer: c.layer, portsCabled: c.portsCabled });
            return (
              <>
                <LayerBadge layer={c.layer} strokeOverride={status.stroke} />
                {status.statusLabel && (
                  <span className="text-[10px]" style={{ color: status.stroke }}>
                    {status.statusLabel}
                  </span>
                )}
              </>
            );
          }}
          notes={
            <p data-testid="layer-annotation-note" className="text-[11px] text-gray-500 mt-0.5">
              Layer is recorded on the canvas per line; provisioning derives L2 and L3 from the
              resolved path.
            </p>
          }
          onConnectInOrder={handleConnectOneToOne}
          actions={
            <>
              <Button variant="secondary" size="sm" onClick={onCancel}>
                Cancel
              </Button>
              <Button
                variant="primary"
                size="sm"
                onClick={handleConfirm}
                disabled={lines.length === 0 || connectionsUnknown}
              >
                {confirmLabel}
              </Button>
            </>
          }
        />
      </div>
    </Modal>
  );
}
