import { useCallback, useEffect, useRef, useState, type MouseEvent as ReactMouseEvent } from "react";
import type { Port } from "@/types/port.types";
import type { Side } from "./PortColumn";
import { useBySide } from "./bySide";

export interface PortSelection {
  side: Side;
  port: Port;
}

/** The port row a drag was released on, as the row's own attributes describe it. */
export interface DropRow {
  side: Side;
  portId: string;
  status: string | null;
}

interface Press extends PortSelection {
  startX: number;
  startY: number;
  moved: boolean;
}

// Pointer movement past this many pixels between mousedown and mouseup turns
// the gesture into a drag; short of that it is a click.
const MOVE_THRESHOLD = 4;

function rowUnder(target: EventTarget | null): DropRow | null {
  const el = (target as HTMLElement | null)?.closest?.("[data-port-id]");
  const portId = el?.getAttribute("data-port-id");
  const side = el?.getAttribute("data-side") as Side | null | undefined;
  if (!el || !portId || !side) return null;
  return { side, portId, status: el.getAttribute("data-status") };
}

/**
 * Tells a click on a port row from a drag that starts on one. A single global
 * mousemove and mouseup pair decides, because a plain click also ends with a
 * mouseup on the row it began on. The press in progress lives in a ref, so it
 * survives the effect subscribing again when a handler changes; `dragFrom` is its
 * reactive half, set only once the pointer has passed the threshold.
 */
export function usePortPress(
  onClick: (side: Side, port: Port) => void,
  onDrop: (from: PortSelection, onto: DropRow | null) => void,
) {
  const [dragFrom, setDragFrom] = useState<PortSelection | null>(null);
  const pressRef = useRef<Press | null>(null);

  const startPress = useCallback((side: Side, port: Port, e: ReactMouseEvent) => {
    pressRef.current = { side, port, startX: e.clientX, startY: e.clientY, moved: false };
  }, []);

  useEffect(() => {
    function onMove(e: MouseEvent) {
      const press = pressRef.current;
      if (!press || press.moved) return;
      if (Math.hypot(e.clientX - press.startX, e.clientY - press.startY) > MOVE_THRESHOLD) {
        press.moved = true;
        setDragFrom({ side: press.side, port: press.port });
      }
    }

    function onUp(e: MouseEvent) {
      const press = pressRef.current;
      if (!press) return;
      pressRef.current = null;
      setDragFrom(null);
      if (press.moved) onDrop({ side: press.side, port: press.port }, rowUnder(e.target));
      else onClick(press.side, press.port);
    }

    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
  }, [onClick, onDrop]);

  return { dragFrom, onPortMouseDown: useBySide(startPress) };
}
