import { useCallback, useMemo, useState, type ReactNode } from "react";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { Port } from "@/types/port.types";
import type { PortRowVisual, Side } from "./PortColumn";
import type { PortAvailabilityResult } from "./usePortAvailability";
import { filterPorts } from "./filterPorts";
import { useBySide } from "./bySide";
import { usePortPress, type DropRow, type PortSelection } from "./usePortPress";

type VisualsById = Map<string, PortRowVisual>;

export interface PortPickerOptions {
  availability: PortAvailabilityResult;
  /** What each port row shows. A port whose status is not `free` takes no line. */
  visuals: Record<Side, VisualsById>;
  /** While true no port can be picked and no drop counts. */
  disabled: boolean;
  /** Adds a line between the two ports, or returns why it refuses the pair. */
  addLine: (source: Port, target: Port) => string | null;
}

function isFree(visuals: VisualsById, port: Port): boolean {
  return visuals.get(port.id)?.status === "free";
}

/** Why a click on this port is refused, or null when the port may be picked. */
function refusalOf(port: Port, visual: PortRowVisual | undefined): ReactNode {
  const name = <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(port.name)}</bdi>;
  switch (visual?.status) {
    case "session-wired":
      return <>{name} already has a line in this session</>;
    case "backbone":
      return (
        <>
          {name} is a backbone port: a shared link between switches uses it, so a drawn link cannot
          end on it
        </>
      );
    case "canvas-wired":
      return <>{name} is already connected on the canvas</>;
    default:
      return null;
  }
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
 * dialog and the admin multi-connection dialog: the filters, the port armed by a
 * click, the drag in progress, and the message about the last action. A line is
 * asked for through `addLine` by two clicks (or Enter or Space on two rows) or by
 * a drag from a port to a free port on the other side; the lines themselves, and
 * which ports they use, belong to the dialog. `PortPicker` renders it.
 */
export function usePortPicker({ availability, visuals, disabled, addLine }: PortPickerOptions) {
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
    (a: PortSelection, b: PortSelection) =>
      disarm(a.side === "source" ? addLine(a.port, b.port) : addLine(b.port, a.port)),
    [addLine, disarm],
  );

  // The one way a port is picked, by a click and by the keyboard.
  const activate = useCallback(
    (side: Side, port: Port) => {
      if (disabled) return;
      const refusal = refusalOf(port, visuals[side].get(port.id));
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
            <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(armed.port.name)}</bdi> is no longer available; pick a source port again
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

export type PortPickerState = ReturnType<typeof usePortPicker>;
