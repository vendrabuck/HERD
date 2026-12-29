import { useCallback, useMemo, useState, type ReactNode } from "react";
import type { Port } from "@/types/port.types";
import type { EdgeLayerType } from "@/types/topology.types";
import type { Side } from "./PortColumn";
import { PortName } from "./PortName";
import { portRefusal, type VisualsById } from "./portRule";
import type { PortAvailabilityResult } from "./usePortAvailability";
import { filterPorts } from "./filterPorts";
import { useBySide } from "./bySide";
import type { LineEnds } from "./useLineGeometry";
import { usePortPress, type DropRow, type PortSelection } from "./usePortPress";

/** A line between two ports, not yet confirmed. What else it holds is the dialog's. */
export interface PickedLine extends LineEnds {
  sourcePortName: string;
  targetPortName: string;
  layer?: EdgeLayerType;
}

export interface PortPickerOptions<Line extends PickedLine> {
  availability: PortAvailabilityResult;
  /** What each port row shows. A port whose status is not `free` takes no line. */
  visualsOf: (lines: Line[]) => Record<Side, VisualsById>;
  /** While true no port can be picked and no drop counts. */
  disabled: boolean;
  newLine: (source: Port, target: Port) => Line;
  /** Why no line may join the two ports, or null. */
  pairRefusal: (source: Port, target: Port) => string | null;
}

function isFree(visuals: VisualsById, port: Port): boolean {
  return visuals.get(port.id)?.status === "free";
}

/** The lines drawn so far, the one whose control is open, and whether they are listed. */
function usePickedLines<Line extends PickedLine>() {
  const [lines, setLines] = useState<Line[]>([]);
  const [selectedLineId, selectLine] = useState<string | null>(null);
  const [reviewOpen, setReviewOpen] = useState(false);
  const removeLine = useCallback((lineId: string) => {
    setLines((prev) => prev.filter((l) => l.id !== lineId));
    selectLine((current) => (current === lineId ? null : current));
  }, []);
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
  visualsOf,
  disabled,
  newLine,
  pairRefusal,
}: PortPickerOptions<Line>) {
  const picked = usePickedLines<Line>();
  const { lines, setLines } = picked;
  const visuals = useMemo(() => visualsOf(lines), [visualsOf, lines]);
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
      const [source, target] = a.side === "source" ? [a.port, b.port] : [b.port, a.port];
      const refusal = pairRefusal(source, target);
      if (!refusal) {
        const line = newLine(source, target);
        setLines((prev) => [...prev, line]);
      }
      disarm(refusal);
    },
    [pairRefusal, newLine, setLines, disarm],
  );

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
        disarm(
          <>
            <PortName name={armed.port.name} /> is no longer available; pick a source port again
          </>,
        );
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
        onto && onto.side !== from.side && onto.status === "free"
          ? availability[onto.side].ports.find((p) => p.id === onto.portId)
          : undefined;
      if (onto && port) complete(from, { side: onto.side, port });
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
    disabled,
    armed,
    dragFrom,
    errorMessage,
    setErrorMessage,
    disarm,
    onPortMouseDown,
    onPortActivate: useBySide(activate),
  };
}

export type PortPickerState<Line extends PickedLine> = ReturnType<typeof usePortPicker<Line>>;
