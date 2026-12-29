import { useCallback, useMemo, useState, type ReactNode } from "react";
import type { Port } from "@/types/port.types";
import type { Side } from "./PortColumn";
import { PortName } from "./PortName";
import { EMPTY_ID_SET } from "./portAvailability";
import {
  pairRefusal,
  pairsInOrder,
  portRefusal,
  portVisuals,
  takenPorts,
  type LinkKind,
  type PickedLine,
  type VisualsById,
} from "./portRule";
import type { PortAvailabilityResult } from "./usePortAvailability";
import { filterPorts } from "./filterPorts";
import { useBySide } from "./bySide";
import { usePortPress, type DropRow, type PortSelection } from "./usePortPress";

export interface PortPickerOptions<Line extends PickedLine> {
  availability: PortAvailabilityResult;
  link: LinkKind;
  /** The ids of each side's ports that a line on the canvas uses. */
  canvasWired?: Record<Side, ReadonlySet<string>>;
  /** While true, what was picked is out for an answer: nothing is picked, dropped, or removed. */
  busy?: boolean;
  /** The line between two ports the rule lets be joined. */
  newLine: (source: Port, target: Port) => Line;
}

const NOTHING_WIRED: Record<Side, ReadonlySet<string>> = { source: EMPTY_ID_SET, target: EMPTY_ID_SET };

function isFree(visuals: VisualsById, port: Port): boolean {
  return visuals.get(port.id)?.status === "free";
}

/** What the person may do next. It names no side: a line may be drawn from either column. */
function hintOf(
  deviceIds: Record<Side, string>,
  armed: PortSelection | null,
  dragFrom: PortSelection | null,
): ReactNode {
  if (!deviceIds.source || !deviceIds.target) return "Pick a device on each side to list its ports";
  if (dragFrom) return "Release on a highlighted port";
  if (!armed) return "Drag from one port to another, or click one then the other";
  return (
    <>
      <PortName name={armed.port.name} /> selected. Click a port on the other side to connect
    </>
  );
}

/** The lines drawn so far, the one whose control is open, and whether they are listed. */
function usePickedLines<Line extends PickedLine>(busy: boolean) {
  const [lines, setLines] = useState<Line[]>([]);
  const [selectedLineId, selectLine] = useState<string | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);
  const removeLine = useCallback(
    (lineId: string) => {
      if (busy) return;
      setLines((prev) => prev.filter((l) => l.id !== lineId));
      selectLine((current) => (current === lineId ? null : current));
    },
    [busy],
  );
  return { lines, setLines, selectedLineId, selectLine, reviewOpen, setReviewOpen, removeLine };
}

/** The port lists as the user sees them: a filter per side and what it leaves. */
function usePortLists(
  sourcePorts: Port[],
  targetPorts: Port[],
  visuals: Record<Side, VisualsById>,
) {
  const [filter, setFilter] = useState<Record<Side, string>>({ source: "", target: "" });
  const changeFilter = useCallback(
    (side: Side, value: string) => setFilter((f) => ({ ...f, [side]: value })),
    [],
  );
  const sourceShown = useMemo(() => filterPorts(sourcePorts, filter.source), [sourcePorts, filter.source]);
  const targetShown = useMemo(() => filterPorts(targetPorts, filter.target), [targetPorts, filter.target]);
  const freeCounts = useMemo(
    () => ({
      source: sourcePorts.filter((p) => isFree(visuals.source, p)).length,
      target: targetPorts.filter((p) => isFree(visuals.target, p)).length,
    }),
    [sourcePorts, targetPorts, visuals],
  );
  // "Connect 1:1 in order" pairs from these, never reaching past a filter.
  const freeShown = useMemo(
    () => ({
      source: sourceShown.filter((p) => isFree(visuals.source, p)),
      target: targetShown.filter((p) => isFree(visuals.target, p)),
    }),
    [sourceShown, targetShown, visuals],
  );
  return {
    filter,
    onFilterChange: useBySide(changeFilter),
    shownPorts: { source: sourceShown, target: targetShown },
    freeShown,
    freeCounts,
  };
}

/**
 * The state of a two-column port picker, shared by the topology editor's wiring
 * dialog and the admin multi-connection dialog: the lines drawn, the filters, the
 * port armed by a click, the drag in progress, and the message about the last
 * action. A line is drawn by two clicks (or Enter or Space on two rows) or by a
 * drag from a port to a free port on the other side. What a line is belongs to the
 * dialog. `PortPicker` renders it.
 */
export function usePortPicker<Line extends PickedLine>({
  availability,
  link,
  canvasWired = NOTHING_WIRED,
  busy = false,
  newLine,
}: PortPickerOptions<Line>) {
  const picked = usePickedLines<Line>(busy);
  const { lines, setLines } = picked;
  const disabled = busy || availability.connectionsUnknown;
  const { source, target } = availability;
  const deviceIds = useMemo(
    () => ({ source: source.deviceId, target: target.deviceId }),
    [source.deviceId, target.deviceId],
  );
  const visuals = useMemo(() => {
    const taken = takenPorts(lines, deviceIds);
    return {
      source: portVisuals(source, link, taken, canvasWired.source),
      target: portVisuals(target, link, taken, canvasWired.target),
    };
  }, [source, target, link, canvasWired, lines, deviceIds]);
  const lists = usePortLists(availability.source.ports, availability.target.ports, visuals);
  const [armed, setArmed] = useState<PortSelection | null>(null);
  // A message naming a port holds the name in its own <bdi> (issue #1854).
  const [errorMessage, setErrorMessage] = useState<ReactNode>(null);

  const arm = useCallback((selection: PortSelection | null) => {
    setArmed(selection);
    setErrorMessage(null);
  }, []);
  const disarm = useCallback((message: ReactNode) => {
    setArmed(null);
    setErrorMessage(message);
  }, []);

  const complete = useCallback(
    (a: PortSelection, b: PortSelection) => {
      const [from, to] = a.side === "source" ? [a.port, b.port] : [b.port, a.port];
      const refusal = pairRefusal(deviceIds, from.name, to.name);
      if (!refusal) {
        const line = newLine(from, to);
        setLines((prev) => [...prev, line]);
      }
      disarm(refusal);
    },
    [deviceIds, newLine, setLines, disarm],
  );

  const { freeShown } = lists;
  const connectInOrder = useCallback(() => {
    if (disabled) return;
    const answer = pairsInOrder(deviceIds, freeShown);
    if ("refusal" in answer) {
      // The armed port stays: a refusal does not drop what the person picked.
      setErrorMessage(answer.refusal);
      return;
    }
    const added = answer.pairs.map(([from, to]) => newLine(from, to));
    setLines((prev) => [...prev, ...added]);
    // Whatever was armed may now be part of these lines.
    disarm(null);
  }, [disabled, deviceIds, freeShown, newLine, setLines, disarm]);

  // The one way a port is picked, by a click and by the keyboard.
  const activate = useCallback(
    (side: Side, port: Port) => {
      if (disabled) return;
      const refusal = portRefusal(port.name, visuals[side].get(port.id));
      if (refusal) {
        setErrorMessage(refusal);
        return;
      }
      if (!armed) {
        arm({ side, port });
        return;
      }
      if (armed.side === side) {
        arm(armed.port.id === port.id ? null : { side, port });
        return;
      }
      // The armed port can have been used or removed since it was armed.
      if (!isFree(visuals[armed.side], armed.port)) {
        disarm(portRefusal(armed.port.name, undefined));
        return;
      }
      complete(armed, { side, port });
    },
    [disabled, visuals, armed, arm, disarm, complete],
  );

  const drop = useCallback(
    (from: PortSelection, onto: DropRow | null) => {
      if (disabled || !isFree(visuals[from.side], from.port)) return;
      const port =
        onto && onto.side !== from.side
          ? availability[onto.side].ports.find((p) => p.id === onto.portId)
          : undefined;
      if (onto && port && isFree(visuals[onto.side], port)) complete(from, { side: onto.side, port });
      // A drop anywhere else also drops the port armed before the drag.
      else setArmed(null);
    },
    [disabled, visuals, availability, complete],
  );

  const { dragFrom, onPortMouseDown } = usePortPress(activate, drop);

  return {
    ...lists,
    ...picked,
    availability,
    visuals,
    busy,
    disabled,
    canConfirm: lines.length > 0 && !disabled,
    armed,
    dragFrom,
    hint: hintOf(deviceIds, armed, dragFrom),
    errorMessage,
    setErrorMessage,
    disarm,
    connectInOrder,
    onPortMouseDown,
    onPortActivate: useBySide(activate),
  };
}

export type PortPickerState<Line extends PickedLine> = ReturnType<typeof usePortPicker<Line>>;
