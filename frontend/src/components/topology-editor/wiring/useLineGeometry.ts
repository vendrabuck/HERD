import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type UIEvent } from "react";
import type { Port } from "@/types/port.types";
import { ROW_HEIGHT, type Side } from "./PortColumn";
import { useBySide } from "./bySide";

/** The two ports a drawn line joins. */
export interface LineEnds {
  id: string;
  sourcePortId: string;
  targetPortId: string;
}

export interface LineGeom {
  y1: number;
  y2: number;
  /** True when an end has no row on screen, so its height is an edge of the area. */
  clamped: boolean;
}

function indexById(ports: Port[]): Map<string, number> {
  return new Map(ports.map((p, i) => [p.id, i]));
}

/**
 * Where each line starts and ends in the area between the two port columns, in
 * pixels from the area's top, measured from the mounted port rows. A port that is
 * scrolled or filtered out of view has no row: its end takes the edge of the area
 * that its estimated position (index * ROW_HEIGHT - scroll offset) falls past.
 *
 * The component that calls this must not make `lines` or a port list anew on each
 * render: the measuring effect would run on every render, and it sets this
 * component's state, which loops without end. A fresh one from the parent only
 * measures once more, because that state does not render the parent.
 */
export function useLineGeometry(
  lines: LineEnds[],
  sourcePorts: Port[],
  targetPorts: Port[],
) {
  const [geomById, setGeomById] = useState<Map<string, LineGeom>>(() => new Map());
  // A number of pixels, not "100%": an SVG path's `d` takes no percentage, and
  // only a real browser shows that such a path paints nothing.
  const [areaWidth, setAreaWidth] = useState(0);
  // Counts what moves the rows without a render of its own: a scroll of either
  // column, a resize of the area, and a row that comes or goes. A filter only takes
  // rows out and brings them back, and react-window mounts the ones it brings back a
  // render later, so it is the rows that say when to measure.
  const [layoutTick, setLayoutTick] = useState(0);
  const areaRef = useRef<HTMLDivElement>(null);
  const rowRefs = useRef<Record<Side, Map<string, HTMLDivElement>>>({
    source: new Map(),
    target: new Map(),
  });
  const scrollTopRef = useRef<Record<Side, number>>({ source: 0, target: 0 });
  const sourceIndex = useMemo(() => indexById(sourcePorts), [sourcePorts]);
  const targetIndex = useMemo(() => indexById(targetPorts), [targetPorts]);

  const registerRow = useCallback((side: Side, portId: string, el: HTMLDivElement | null) => {
    if (el) rowRefs.current[side].set(portId, el);
    else rowRefs.current[side].delete(portId);
    // Rows that come and go in one commit measure once. This cannot loop: a
    // measurement sets the state of the lines only, which mounts no row.
    setLayoutTick((t) => t + 1);
  }, []);

  const handleScroll = useCallback((side: Side, e: UIEvent<HTMLDivElement>) => {
    scrollTopRef.current[side] = e.currentTarget.scrollTop;
    setLayoutTick((t) => t + 1);
  }, []);

  useLayoutEffect(() => {
    const area = areaRef.current;
    if (!area) return;
    const areaRect = area.getBoundingClientRect();

    function end(side: Side, index: Map<string, number>, portId: string) {
      const el = rowRefs.current[side].get(portId);
      if (el) {
        const r = el.getBoundingClientRect();
        return { y: r.top + r.height / 2 - areaRect.top, clamped: false };
      }
      const estimatedTop = (index.get(portId) ?? 0) * ROW_HEIGHT - scrollTopRef.current[side];
      return { y: estimatedTop < 0 ? 0 : areaRect.height, clamped: true };
    }

    const geoms = new Map<string, LineGeom>();
    for (const line of lines) {
      const s = end("source", sourceIndex, line.sourcePortId);
      const t = end("target", targetIndex, line.targetPortId);
      geoms.set(line.id, { y1: s.y, y2: t.y, clamped: s.clamped || t.clamped });
    }
    setAreaWidth(areaRect.width);
    setGeomById(geoms);
  }, [lines, layoutTick, sourceIndex, targetIndex]);

  // The review strip and the window both resize the area without a render here.
  useEffect(() => {
    const area = areaRef.current;
    if (!area || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => setLayoutTick((t) => t + 1));
    observer.observe(area);
    return () => observer.disconnect();
  }, []);

  return {
    areaRef,
    areaWidth,
    geomById,
    registerRow: useBySide(registerRow),
    onScroll: useBySide(handleScroll),
  };
}
