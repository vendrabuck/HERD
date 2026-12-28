import { useCallback, useMemo, useState } from "react";
import { Trash2 } from "lucide-react";
import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { BULK_CONNECTION_LIMIT, useDeviceConnections } from "@/api/connections";
import { usePortAvailability } from "@/components/topology-editor/wiring/usePortAvailability";
import type { PortRowVisual, Side } from "@/components/topology-editor/wiring/PortColumn";
import { PortPicker } from "@/components/topology-editor/wiring/PortPicker";
import { usePortPicker } from "@/components/topology-editor/wiring/usePortPicker";
import { DeviceSearchPicker, type PickedDevice } from "./DeviceSearchPicker";
import {
  applyBulkResult,
  buildBulkItems,
  existingPairKeys,
  pairKey,
  portKey,
  type StagedLine,
} from "./bulkStaging";
import { errorDetail } from "@/lib/errors";
import { genId } from "@/lib/id";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type {
  BulkConnectionResult,
  Connection,
  ConnectionCreate,
} from "@/types/connection.types";
import type { Port } from "@/types/port.types";

export interface MultiConnectDialogProps {
  open: boolean;
  /** Submits the batch; resolves with the row-level result (200 even on rejections). */
  onSubmit: (items: ConnectionCreate[]) => Promise<BulkConnectionResult>;
  /** Called only when EVERY row was created, with the created count. */
  onSuccess: (created: number) => void;
  onCancel: () => void;
}

// Module-level stable references: a fresh `[]` or `new Set()` evaluated per
// render would give every memo below a new value on every render. Every "no
// data yet" case must resolve to the SAME object reference.
const NO_CONNECTIONS: Connection[] = [];
const NO_PAIR_KEYS: ReadonlySet<string> = new Set<string>();

// Plain pixel colors, no layer vocabulary: a registered cable carries a
// connection_type string, not an OSI layer.
const LINE_STROKE = "#2563eb";
const LINE_STROKE_DUPLICATE = "#d97706";
const LINE_STROKE_REJECTED = "#dc2626";

function buildVisuals(
  ports: Port[],
  cabled: Set<string>,
  deviceId: string | undefined,
  usedPortKeys: Set<string>,
): Map<string, PortRowVisual> {
  const map = new Map<string, PortRowVisual>();
  for (const port of ports) {
    map.set(port.id, {
      // The ONE hard block: a port already claimed by another line in this
      // staging session. Cabling state never blocks (warn, never block).
      status: usedPortKeys.has(portKey(deviceId, port.id)) ? "session-wired" : "free",
      cabled: cabled.has(port.name),
    });
  }
  return map;
}

function strokeFor(line: StagedLine): string {
  if (line.error) return LINE_STROKE_REJECTED;
  if (line.duplicate) return LINE_STROKE_DUPLICATE;
  return LINE_STROKE;
}

/**
 * Admin multi-connection dialog: pick two devices, stage many cables between
 * them across two virtualized port columns, then register the whole batch in
 * one POST /cabling/connections/bulk.
 *
 * Conflict policy is warn, never block. A port carrying a registered cable and
 * a pair duplicating an existing connection are both flagged and both fully
 * confirmable, because the cabling service deliberately permits duplicates and
 * double-cabled ports. The only hard block is a port already used by another
 * line in the CURRENT staging session.
 *
 * The columns, the gestures, and the drawn lines are the shared `PortPicker` over
 * `usePortPicker`, which the topology editor's WiringDialog uses too.
 */
export function MultiConnectDialog({ open, onSubmit, onSuccess, onCancel }: MultiConnectDialogProps) {
  const [deviceA, setDeviceA] = useState<PickedDevice | null>(null);
  const [deviceB, setDeviceB] = useState<PickedDevice | null>(null);

  const availability = usePortAvailability(deviceA?.id ?? "", deviceB?.id ?? "");
  const { source, target, connectionsUnknown } = availability;

  // Same query key as usePortAvailability's own A-side call, so this is a
  // cache read, not a second request. usePortAvailability reduces connections
  // to cabled port NAMES; duplicate detection needs the raw pairs.
  const { data: deviceAConnections } = useDeviceConnections(deviceA?.id);

  const [lines, setLines] = useState<StagedLine[]>([]);
  const [selectedLineId, setSelectedLineId] = useState<string | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);
  const [summary, setSummary] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [connectionType, setConnectionType] = useState("ethernet");
  const [notes, setNotes] = useState("");

  const existingKeys = useMemo(() => {
    if (!deviceA || !deviceB) return NO_PAIR_KEYS;
    return existingPairKeys(deviceAConnections ?? NO_CONNECTIONS, deviceA.id, deviceB.id);
  }, [deviceAConnections, deviceA, deviceB]);

  // Keyed by device AND port so picking the same device on both sides shares
  // one claimed-port set instead of two independent per-side ones.
  const usedPortKeys = useMemo(() => {
    const keys = new Set<string>();
    for (const line of lines) {
      keys.add(portKey(deviceA?.id, line.sourcePortId));
      keys.add(portKey(deviceB?.id, line.targetPortId));
    }
    return keys;
  }, [lines, deviceA, deviceB]);

  const sourceVisuals = useMemo(
    () => buildVisuals(source.ports, source.cabled, deviceA?.id, usedPortKeys),
    [source.ports, source.cabled, deviceA, usedPortKeys],
  );
  const targetVisuals = useMemo(
    () => buildVisuals(target.ports, target.cabled, deviceB?.id, usedPortKeys),
    [target.ports, target.cabled, deviceB, usedPortKeys],
  );
  const visuals: Record<Side, Map<string, PortRowVisual>> = useMemo(
    () => ({ source: sourceVisuals, target: targetVisuals }),
    [sourceVisuals, targetVisuals],
  );

  const duplicateCount = useMemo(() => lines.filter((l) => l.duplicate).length, [lines]);
  const interactionDisabled = connectionsUnknown || submitting;

  const buildLine = useCallback(
    (src: Port, tgt: Port): StagedLine => ({
      id: genId(),
      sourcePortId: src.id,
      sourcePortName: src.name,
      targetPortId: tgt.id,
      targetPortName: tgt.name,
      duplicate: existingKeys.has(pairKey(src.name, tgt.name)),
      sourceCabled: source.cabled.has(src.name),
      targetCabled: target.cabled.has(tgt.name),
      error: null,
    }),
    [existingKeys, source.cabled, target.cabled],
  );

  const addLine = useCallback(
    (src: Port, tgt: Port) => {
      // Only reachable when the same device is picked on both sides; the
      // backend rejects it with this exact wording, so refuse it up front
      // rather than spending a batch row on a guaranteed rejection.
      if (src.id === tgt.id) return "Cannot connect a port to itself";
      setLines((prev) => [...prev, buildLine(src, tgt)]);
      return null;
    },
    [buildLine],
  );

  const picker = usePortPicker({ availability, visuals, disabled: interactionDisabled, addLine });
  const { armed, dragFrom, freeShown, freeCounts, errorMessage, setErrorMessage, disarm, onFilterChange } =
    picker;

  const handleRemoveLine = useCallback((lineId: string) => {
    setLines((prev) => prev.filter((l) => l.id !== lineId));
    setSelectedLineId((current) => (current === lineId ? null : current));
  }, []);

  const handleConnectOneToOne = useCallback(() => {
    if (interactionDisabled) return;
    if (!deviceA || !deviceB) {
      setErrorMessage("Pick a device on each side first");
      return;
    }
    const added: StagedLine[] = [];
    if (deviceA.id === deviceB.id) {
      // Both columns list the same device's ports (loopback cabling), so
      // index-aligned pairing would connect every port to itself. Instead,
      // intersect the two independently-filtered free-port lists by id (in
      // source-column order) and pair adjacent entries: (p1,p2), (p3,p4), ...
      // An odd port left over stays unpaired, and no port appears twice.
      const freeTargetIds = new Set(freeShown.target.map((p) => p.id));
      const pairable = freeShown.source.filter((p) => freeTargetIds.has(p.id));
      if (pairable.length < 2) {
        setErrorMessage("Need at least two free ports to pair");
        return;
      }
      for (let i = 0; i + 1 < pairable.length; i += 2) {
        added.push(buildLine(pairable[i], pairable[i + 1]));
      }
    } else {
      const n = Math.min(freeShown.source.length, freeShown.target.length);
      if (n === 0) {
        setErrorMessage("No free ports left to pair");
        return;
      }
      for (let i = 0; i < n; i++) {
        added.push(buildLine(freeShown.source[i], freeShown.target[i]));
      }
    }
    setLines((prev) => [...prev, ...added]);
    disarm(null);
  }, [interactionDisabled, deviceA, deviceB, freeShown, buildLine, setErrorMessage, disarm]);

  const handleConfirm = useCallback(async () => {
    if (!deviceA || !deviceB || lines.length === 0 || interactionDisabled) return;
    if (lines.length > BULK_CONNECTION_LIMIT) {
      setErrorMessage(`Batches are capped at ${BULK_CONNECTION_LIMIT} connections; remove some lines`);
      return;
    }
    setSubmitting(true);
    setErrorMessage(null);
    try {
      const items = buildBulkItems(lines, deviceA.id, deviceB.id, connectionType, notes);
      const result = await onSubmit(items);
      const outcome = applyBulkResult(lines, result);
      if (outcome.remaining.length === 0) {
        setLines([]);
        setSummary(null);
        onSuccess(result.created);
        return;
      }
      // Partial success: the created rows drop out of staging (re-submitting
      // them would duplicate real cabling, which the backend permits), the
      // rejected ones stay with their reason so a retry sends only failures.
      setLines(outcome.remaining);
      setSummary(outcome.summary);
      setSelectedLineId(null);
      setReviewOpen(true);
    } catch (err: unknown) {
      setErrorMessage(errorDetail(err, "Failed to create connections"));
    } finally {
      setSubmitting(false);
    }
  }, [deviceA, deviceB, lines, interactionDisabled, connectionType, notes, onSubmit, onSuccess, setErrorMessage]);

  const handleDeviceChange = useCallback(
    (side: Side, device: PickedDevice | null) => {
      if (side === "source") setDeviceA(device);
      else setDeviceB(device);
      setSelectedLineId(null);
      setSummary(null);
      onFilterChange[side]("");
      disarm(lines.length > 0 ? "Staged connections were cleared because the device changed" : null);
      setLines([]);
    },
    [lines.length, onFilterChange, disarm],
  );

  const selectSourceDevice = useCallback(
    (device: PickedDevice) => handleDeviceChange("source", device),
    [handleDeviceChange],
  );
  const clearSourceDevice = useCallback(() => handleDeviceChange("source", null), [handleDeviceChange]);
  const selectTargetDevice = useCallback(
    (device: PickedDevice) => handleDeviceChange("target", device),
    [handleDeviceChange],
  );
  const clearTargetDevice = useCallback(() => handleDeviceChange("target", null), [handleDeviceChange]);

  const hint = !deviceA || !deviceB
    ? "Pick a device on each side to list its ports"
    : dragFrom
      ? "Release on a highlighted port"
      : armed
        ? <><bdi className={BREAK_ANYWHERE_CLASS}>{containedText(armed.port.name)}</bdi> selected. Click a port on the other side to connect</>
        : "Drag from one port to another, or click one then the other";

  const confirmLabel = submitting
    ? "Creating..."
    : lines.length === 0
      ? "Create connections"
      : lines.length === 1
        ? "Create 1 connection"
        : `Create ${lines.length} connections`;

  return (
    <Modal
      open={open}
      onClose={onCancel}
      title="Create multiple connections"
      className="max-w-[880px]"
      bodyClassName="p-0"
    >
      <div className="flex flex-col max-h-[calc(96vh-56px)]">
        <div className="flex items-center bg-gray-50 border-b border-gray-200">
          <div className="w-[240px] shrink-0 px-2 py-2">
            <DeviceSearchPicker
              label="Device A"
              device={deviceA}
              onSelect={selectSourceDevice}
              onClear={clearSourceDevice}
            />
          </div>
          <div className="flex-1 min-w-[240px] px-3 py-2 border-x border-gray-200">
            <p className="text-[11px] text-gray-500">
              Register many cables between two devices in one batch
            </p>
          </div>
          <div className="w-[240px] shrink-0 px-2 py-2">
            <DeviceSearchPicker
              label="Device B"
              device={deviceB}
              onSelect={selectTargetDevice}
              onClear={clearTargetDevice}
            />
          </div>
        </div>

        <PortPicker
          picker={picker}
          devices={{ source: deviceA, target: deviceB }}
          header={<span className="text-xs font-medium text-gray-600">Staged connections</span>}
          hint={hint}
          lines={lines}
          emptyText="No connections staged"
          lineTestId="staged-line"
          lineStyle={(line) => ({
            stroke: strokeFor(line),
            strokeDasharray: line.duplicate || line.error ? "4 3" : undefined,
          })}
          onAreaClick={() => setSelectedLineId(null)}
          renderLineControl={(line) =>
            selectedLineId === line.id ? (
              <div className="flex items-center gap-1 bg-white border border-gray-200 rounded-md shadow-xl px-2 py-1">
                <span className="font-mono text-[11px] text-gray-700">
                  <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(line.sourcePortName)}</bdi> to <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(line.targetPortName)}</bdi>
                </span>
                <button
                  type="button"
                  onClick={() => handleRemoveLine(line.id)}
                  aria-label={`Delete line ${line.sourcePortName} to ${line.targetPortName}`}
                  className="p-1 rounded text-gray-500 hover:text-red-600 hover:bg-red-50"
                >
                  <Trash2 className="w-3.5 h-3.5" />
                </button>
              </div>
            ) : (
              <button
                type="button"
                data-testid={`line-pill-${line.id}`}
                aria-label={`Select line ${line.sourcePortName} to ${line.targetPortName}`}
                onClick={() => setSelectedLineId(line.id)}
                className="rounded border bg-white px-1 py-0.5 text-[10px] font-medium leading-none"
                style={{ borderColor: strokeFor(line), color: strokeFor(line) }}
              >
                {line.error ? (
                  "REJECTED"
                ) : line.duplicate ? (
                  "DUPLICATE"
                ) : (
                  <span
                    className="inline-block w-1.5 h-1.5 rounded-full align-middle"
                    style={{ background: strokeFor(line) }}
                  />
                )}
              </button>
            )
          }
        />

        {reviewOpen && (
          <div
            data-testid="review-strip"
            className="bg-gray-50 border-t border-gray-200 max-h-[168px] overflow-y-auto"
          >
            {lines.length === 0 && (
              <p className="px-3 py-2 text-xs text-gray-400">No connections staged</p>
            )}
            {lines.map((line) => (
              <div
                key={line.id}
                className="flex items-center gap-2 px-3 py-1 text-xs border-b border-gray-100 last:border-b-0"
              >
                <span className="font-mono">{line.sourcePortName}</span>
                <span className="text-gray-400">to</span>
                <span className="font-mono">{line.targetPortName}</span>
                {line.duplicate && (
                  <span className="text-[10px] uppercase text-amber-700">duplicate</span>
                )}
                {line.error && <span className="text-[11px] text-red-600">{line.error}</span>}
                <button
                  type="button"
                  onClick={() => handleRemoveLine(line.id)}
                  aria-label={`Remove ${line.sourcePortName} to ${line.targetPortName}`}
                  className="ml-auto text-gray-400 hover:text-gray-600"
                >
                  &times;
                </button>
              </div>
            ))}
          </div>
        )}

        <div className="flex items-end gap-3 px-4 py-3 border-t border-gray-200">
          <div className="w-[180px]">
            <label
              htmlFor="multi-connect-type"
              className="block text-xs font-medium text-gray-700 mb-1"
            >
              Connection type
            </label>
            <input
              id="multi-connect-type"
              type="text"
              value={connectionType}
              onChange={(e) => setConnectionType(e.target.value)}
              className="w-full border border-gray-300 rounded-md px-2 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <div className="flex-1 min-w-0">
            <label
              htmlFor="multi-connect-notes"
              className="block text-xs font-medium text-gray-700 mb-1"
            >
              Notes
            </label>
            <input
              id="multi-connect-notes"
              type="text"
              value={notes}
              onChange={(e) => setNotes(e.target.value)}
              className="w-full border border-gray-300 rounded-md px-2 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
          </div>
          <p className="text-[11px] text-gray-500 pb-2">Applied to every staged connection</p>
        </div>

        <div className="flex items-center gap-3 px-4 py-3 border-t border-gray-200">
          <div className="flex-1 min-w-0">
            <p className="text-xs text-gray-500">
              Free ports: {freeCounts.source} on A, {freeCounts.target} on B
            </p>
            {duplicateCount > 0 && (
              <p data-testid="duplicate-notice" className="text-[11px] text-amber-700 mt-0.5">
                {duplicateCount === 1
                  ? "1 staged pair duplicates an existing connection"
                  : `${duplicateCount} staged pairs duplicate an existing connection`}
              </p>
            )}
            {summary && (
              <p data-testid="submit-summary" className="text-xs text-red-600 mt-0.5">
                {summary}
              </p>
            )}
            {errorMessage && <p className="text-xs text-red-600 mt-0.5">{errorMessage}</p>}
          </div>
          <Button variant="ghost" size="sm" onClick={() => setReviewOpen((v) => !v)}>
            Review ({lines.length})
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={handleConnectOneToOne}
            disabled={interactionDisabled}
          >
            Connect 1:1 in order
          </Button>
          <Button variant="secondary" size="sm" onClick={onCancel}>
            Cancel
          </Button>
          <Button
            variant="primary"
            size="sm"
            onClick={handleConfirm}
            disabled={lines.length === 0 || interactionDisabled || !deviceA || !deviceB}
          >
            {confirmLabel}
          </Button>
        </div>
      </div>
    </Modal>
  );
}
