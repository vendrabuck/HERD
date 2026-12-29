import { useMemo, useState } from "react";
import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { usePortAvailability } from "./wiring/usePortAvailability";
import { EMPTY_ID_SET } from "./wiring/portAvailability";
import { portVisuals } from "./wiring/portRule";
import { PortSelect } from "./wiring/PortSelect";
import { LayerSegmentedControl } from "./wiring/LayerSegmentedControl";
import type { EdgeLayerType, LayerEdgeData } from "@/types/topology.types";

const NOTHING_TAKEN: ReadonlyMap<string, undefined> = new Map();

export interface QuickConnectPopoverProps {
  open: boolean;
  sourceDeviceId: string;
  sourceDeviceName: string;
  targetDeviceId: string;
  targetDeviceName: string;
  defaultLayer: EdgeLayerType;
  // Ports already wired to the counterpart device by an EXISTING canvas edge
  // (issue #517 review item 8): disabled here exactly like the dialog's
  // WIRED rows, so the same port pair cannot be drawn twice.
  existingWiredSourcePortIds?: ReadonlySet<string>;
  existingWiredTargetPortIds?: ReadonlySet<string>;
  onConfirm: (data: LayerEdgeData) => void;
  onCancel: () => void;
  onEscalate: () => void;
}

/**
 * Compact quick path (issue #517 addendum decision 1): the fast single-line
 * flow that survives from the original ConnectionModal, plus an escalation
 * link into the full WiringDialog for the same device pair.
 *
 * Cabling semantics (review item 1, restored to the OLD ConnectionModal
 * behavior exactly): a port with ANY registered physical connection is
 * selectable and marks the edge portsCabled true; an uncabled port stays
 * selectable too, with the "(no cable)" suffix, and lands portsCabled false
 * (the existing soft canvas warning). Nothing is blocked by cabling state.
 *
 * A device's name in a field label sits in its own <bdi>; a port's name in an
 * option's label, which takes text only, goes through `isolated`, while the
 * option's value stays the port's id (issue #1854).
 */
export function QuickConnectPopover({
  open,
  sourceDeviceId,
  sourceDeviceName,
  targetDeviceId,
  targetDeviceName,
  defaultLayer,
  existingWiredSourcePortIds = EMPTY_ID_SET,
  existingWiredTargetPortIds = EMPTY_ID_SET,
  onConfirm,
  onCancel,
  onEscalate,
}: QuickConnectPopoverProps) {
  const [layer, setLayer] = useState<EdgeLayerType>(defaultLayer);
  const [sourcePortId, setSourcePortId] = useState("");
  const [targetPortId, setTargetPortId] = useState("");

  const { source, target, connectionsUnknown } = usePortAvailability(sourceDeviceId, targetDeviceId);

  const visuals = useMemo(() => {
    const blocks = { taken: NOTHING_TAKEN, refusesBackbone: true };
    return {
      source: portVisuals(source, { ...blocks, canvasWired: existingWiredSourcePortIds }),
      target: portVisuals(target, { ...blocks, canvasWired: existingWiredTargetPortIds }),
    };
  }, [source, target, existingWiredSourcePortIds, existingWiredTargetPortIds]);
  const sourcePort = source.ports.find((p) => p.id === sourcePortId);
  const targetPort = target.ports.find((p) => p.id === targetPortId);
  const sourceVisual = visuals.source.get(sourcePortId);
  const targetVisual = visuals.target.get(targetPortId);

  // Never compute selectability/portsCabled against a still-empty connections
  // list (issue #517 review item 6): while either side's cabling fetch is in
  // flight, the whole popover is inert.
  // A backbone port (ADR 0019 BB-PROT-6) is never an end, even when a value
  // reaches the select some other way than its disabled option.
  const backbonePicked = sourceVisual?.status === "backbone" || targetVisual?.status === "backbone";
  const canConnect =
    sourcePortId !== "" && targetPortId !== "" && !connectionsUnknown && !backbonePicked;

  const handleConfirm = () => {
    onConfirm({
      layer,
      source_port_id: sourcePortId,
      source_port_name: sourcePort?.name,
      target_port_id: targetPortId,
      target_port_name: targetPort?.name,
      portsCabled: !!sourceVisual?.cabled && !!targetVisual?.cabled,
    });
  };

  return (
    <Modal open={open} onClose={onCancel} title="New connection" className="max-w-sm">
      <div className="flex flex-col gap-4">
        <div>
          <label className="block text-sm font-medium text-gray-700 mb-2">Layer</label>
          <LayerSegmentedControl value={layer} onChange={setLayer} size="md" />
        </div>

        <PortSelect
          label="Source port"
          deviceName={sourceDeviceName}
          data={source}
          visuals={visuals.source}
          value={sourcePortId}
          onChange={setSourcePortId}
          disabled={connectionsUnknown}
        />
        <PortSelect
          label="Target port"
          deviceName={targetDeviceName}
          data={target}
          visuals={visuals.target}
          value={targetPortId}
          onChange={setTargetPortId}
          disabled={connectionsUnknown}
        />

        <div className="flex justify-between items-center pt-2">
          <Button variant="ghost" size="sm" onClick={onEscalate} className="px-0">
            Open wiring dialog
          </Button>
          <div className="flex gap-2">
            <Button variant="secondary" onClick={onCancel}>
              Cancel
            </Button>
            <Button variant="primary" onClick={handleConfirm} disabled={!canConnect}>
              Connect
            </Button>
          </div>
        </div>
      </div>
    </Modal>
  );
}
