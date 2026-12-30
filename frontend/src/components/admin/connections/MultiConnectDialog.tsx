import { useCallback, useMemo, useState } from "react";
import { Trash2 } from "lucide-react";
import { Modal } from "@/components/ui/Modal";
import { Button } from "@/components/ui/Button";
import { BULK_CONNECTION_LIMIT } from "@/api/connections";
import { usePortAvailability } from "@/components/topology-editor/wiring/usePortAvailability";
import type { Side } from "@/components/topology-editor/wiring/PortColumn";
import { PortName } from "@/components/topology-editor/wiring/PortName";
import { Announcement } from "@/components/topology-editor/wiring/Announcement";
import { useAnnouncement } from "@/components/topology-editor/wiring/useAnnouncement";
import { PortPicker } from "@/components/topology-editor/wiring/PortPicker";
import { usePortPicker } from "@/components/topology-editor/wiring/usePortPicker";
import { CablesUnreadNotice } from "./CablesUnreadNotice";
import { useCablesReadAgain } from "./useCablesReadAgain";
import { DeviceSearchPicker, type PickedDevice } from "./DeviceSearchPicker";
import {
  applyBulkResult,
  buildBulkItems,
  cablesPerPair,
  lateRefusalText,
  markStored,
  pairKey,
  storedText,
  type StagedLine,
} from "./bulkStaging";
import { createAnswerLostText } from "@/lib/connectionSharing";
import { REFUSES_WITH_4XX_OR_503, toastWriteFailure } from "@/lib/removalOutcome";
import { errorDetail } from "@/lib/errors";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import { useOneSend } from "@/hooks/useOneSend";
import { genId } from "@/lib/id";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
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
  /** Reads a device's connections again, after a batch with no usable answer. */
  onReadAgain: (deviceId: string) => Promise<Connection[]>;
  /**
   * Called only when EVERY row was created, with the created count, also after the
   * dialog was closed. It says so; closing is `onCancel`.
   */
  onSuccess: (created: number) => void;
  /** Closes the dialog. */
  onCancel: () => void;
}

// A stable reference: a fresh Map per render would give the memo below a new value
// on every render.
const NO_CABLES: ReadonlyMap<string, number> = new Map<string, number>();

// Plain pixel colors, no layer vocabulary: a registered cable carries a
// connection_type string, not an OSI layer.
const LINE_STROKE = "#2563eb";
const LINE_STROKE_DUPLICATE = "#d97706";
const LINE_STROKE_REJECTED = "#dc2626";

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
export function MultiConnectDialog({
  open,
  onSubmit,
  onReadAgain,
  onSuccess,
  onCancel,
}: MultiConnectDialogProps) {
  const [deviceA, setDeviceA] = useState<PickedDevice | null>(null);
  const [deviceB, setDeviceB] = useState<PickedDevice | null>(null);

  const availability = usePortAvailability(deviceA?.id ?? "", deviceB?.id ?? "");
  const { source, target } = availability;

  const [summary, saySummary] = useAnnouncement();
  const [submitting, setSubmitting] = useState(false);
  const [connectionType, setConnectionType] = useState("ethernet");
  const [notes, setNotes] = useState("");

  const existing = useMemo(() => {
    if (!deviceA || !deviceB) return NO_CABLES;
    return cablesPerPair(source.connections, deviceA.id, deviceB.id);
  }, [source.connections, deviceA, deviceB]);
  const oneSend = useOneSend();
  const check = useCablesReadAgain(onReadAgain);
  const { readAgain, forget } = check;
  const [lostCount, setLostCount] = useState(0);

  const buildLine = useCallback(
    (src: Port, tgt: Port): StagedLine => ({
      id: genId(),
      sourcePortId: src.id,
      sourcePortName: src.name,
      targetPortId: tgt.id,
      targetPortName: tgt.name,
      duplicate: existing.has(pairKey(src.name, tgt.name)),
      sourceCabled: source.cabled.has(src.name),
      targetCabled: target.cabled.has(tgt.name),
      error: null,
    }),
    [existing, source.cabled, target.cabled],
  );

  const picker = usePortPicker({ availability, link: "cable", busy: submitting, newLine: buildLine });
  const { lines, setLines, selectLine, setReviewOpen, canConfirm } = picker;
  const { say, disarm, onFilterChange } = picker;
  const duplicateCount = useMemo(() => lines.filter((l) => l.duplicate).length, [lines]);

  // The batch may be stored: its lines wait until the connections were read again.
  const readWhatWasStored = (a: PickedDevice, b: PickedDevice, sent: StagedLine[]) => {
    const before = existing;
    setLostCount(sent.length);
    void readAgain(a.id, (cables) => {
      const now = cablesPerPair(cables, a.id, b.id);
      setLines((staged) => markStored(staged, before, now));
      saySummary(storedText(markStored(sent, before, now)));
      setReviewOpen(true);
    });
  };

  const sendBatch = async (a: PickedDevice, b: PickedDevice, isShown: () => boolean) => {
    try {
      const result = await onSubmit(buildBulkItems(lines, a.id, b.id, connectionType, notes));
      const outcome = applyBulkResult(lines, result);
      if (outcome.remaining.length === 0) {
        onSuccess(result.created);
        if (!isShown()) return;
        setLines([]);
        onCancel();
      } else if (isShown()) {
        // The created rows drop out of staging (sending them again would duplicate real
        // cabling, which the backend permits), and the rejected ones stay with their
        // reason, so a retry sends only failures.
        setLines(outcome.remaining);
        saySummary(outcome.summary);
        selectLine(null);
        setReviewOpen(true);
      } else {
        toastErrorUntilDismissed(lateRefusalText(outcome, lines.length), {
          className: BREAK_ANYWHERE_CLASS,
        });
      }
    } catch (err: unknown) {
      const lost = REFUSES_WITH_4XX_OR_503(err);
      if (lost || !isShown()) {
        toastWriteFailure(err, createAnswerLostText(lines.length), "Failed to create connections");
      } else say(errorDetail(err, "Failed to create connections"));
      if (lost && isShown()) readWhatWasStored(a, b, lines);
    }
  };

  const handleConfirm = () => {
    if (!deviceA || !deviceB || !canConfirm || check.isUnread) return;
    if (lines.length > BULK_CONNECTION_LIMIT) {
      say(`Batches are capped at ${BULK_CONNECTION_LIMIT} connections; remove some lines`);
      return;
    }
    void oneSend(async (isShown) => {
      setSubmitting(true);
      say(null);
      saySummary(null);
      await sendBatch(deviceA, deviceB, isShown);
      setSubmitting(false);
    });
  };

  const handleDeviceChange = useCallback(
    (side: Side, device: PickedDevice | null) => {
      if (side === "source") setDeviceA(device);
      else setDeviceB(device);
      selectLine(null);
      saySummary(null);
      forget();
      onFilterChange[side]("");
      disarm(lines.length > 0 ? "Staged connections were cleared because the device changed" : null);
      setLines([]);
    },
    [lines.length, onFilterChange, setLines, selectLine, saySummary, forget, disarm],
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
              disabled={submitting}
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
              disabled={submitting}
            />
          </div>
        </div>

        <PortPicker
          picker={picker}
          devices={{ source: deviceA, target: deviceB }}
          header={<span className="text-xs font-medium text-gray-600">Staged connections</span>}
          emptyText="No connections staged"
          lineTestId="staged-line"
          lineStyle={(line) => ({
            stroke: strokeFor(line),
            strokeDasharray: line.duplicate || line.error ? "4 3" : undefined,
          })}
          renderLineControl={(line) =>
            picker.selectedLineId === line.id ? (
              <div className="flex items-center gap-1 bg-white border border-gray-200 rounded-md shadow-xl px-2 py-1">
                <span className="font-mono text-[11px] text-gray-700">
                  <PortName name={line.sourcePortName} /> to <PortName name={line.targetPortName} />
                </span>
                <button
                  type="button"
                  onClick={() => picker.removeLine(line.id)}
                  disabled={picker.busy}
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
                onClick={() => selectLine(line.id)}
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
          sideNames={{ source: "on A", target: "on B" }}
          reviewMarks={(line) => (
            <>
              {line.duplicate && (
                <span className="shrink-0 text-[10px] uppercase text-amber-700">
                  {line.stored ? "stored now" : "duplicate"}
                </span>
              )}
              {line.error && (
                <span className={`min-w-0 text-[11px] text-red-600 ${BREAK_ANYWHERE_CLASS}`}>{line.error}</span>
              )}
            </>
          )}
          details={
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
          }
          notes={
            <>
              {duplicateCount > 0 && (
                <p data-testid="duplicate-notice" className="text-[11px] text-amber-700 mt-0.5">
                  {duplicateCount === 1
                    ? "1 staged pair duplicates an existing connection"
                    : `${duplicateCount} staged pairs duplicate an existing connection`}
                </p>
              )}
              <Announcement said={summary} testId="submit-summary" />
              <CablesUnreadNotice check={check} count={lostCount} />
            </>
          }
          actions={
            <>
              <Button variant="secondary" size="sm" onClick={onCancel}>
                Cancel
              </Button>
              <Button
                variant="primary"
                size="sm"
                onClick={handleConfirm}
                disabled={!canConfirm || !deviceA || !deviceB || check.isUnread}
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
