import type { MouseEvent, ReactNode, RefObject } from "react";
import type { TopologyType } from "@/types/device.types";
import { PortColumn, type Side } from "./PortColumn";
import type { PortPickerState } from "./usePortPicker";
import { useLineGeometry, type LineEnds, type LineGeom } from "./useLineGeometry";

export interface PickerDevice {
  name: string;
  topologyType: TopologyType;
}

export interface LineStyle {
  stroke: string;
  strokeDasharray?: string;
}

interface LineAreaProps<Line extends LineEnds> {
  lines: Line[];
  /** What the area says while there is no line. */
  emptyText: string;
  /** Each drawn line's test id is this, a hyphen, and the line's id. */
  lineTestId: string;
  lineStyle: (line: Line) => LineStyle;
  /** The control at the middle of a line. */
  renderLineControl: (line: Line) => ReactNode;
  /** A click on the area itself, not on a line's control. */
  onAreaClick: () => void;
}

export interface PortPickerProps<Line extends LineEnds> extends LineAreaProps<Line> {
  picker: PortPickerState;
  /** The device of each column; null shows a column with no device selected. */
  devices: Record<Side, PickerDevice | null>;
  /** The row above the hint, in the header between the two columns. */
  header: ReactNode;
  hint: ReactNode;
}

function EmptyColumn({ side }: { side: Side }) {
  return (
    <div className="flex flex-col w-[240px] shrink-0" data-testid={`port-column-${side}-empty`}>
      <div className="h-[94px] shrink-0 bg-gray-50 border-b border-gray-200" />
      <p className="text-xs text-gray-400 p-2">No device selected</p>
    </div>
  );
}

function LineArea<Line extends LineEnds>({
  areaRef,
  areaWidth,
  geomById,
  lines,
  emptyText,
  lineTestId,
  lineStyle,
  renderLineControl,
  onAreaClick,
}: LineAreaProps<Line> & {
  areaRef: RefObject<HTMLDivElement | null>;
  areaWidth: number;
  geomById: Map<string, LineGeom>;
}) {
  const midX = areaWidth / 2;
  const handleClick = (e: MouseEvent) => {
    if (e.target === e.currentTarget) onAreaClick();
  };
  return (
    <div
      ref={areaRef}
      onClick={handleClick}
      className="relative flex-1 min-h-[220px] overflow-hidden bg-white"
    >
      {lines.length === 0 ? (
        <p className="absolute inset-0 flex items-center justify-center text-xs text-gray-400">
          {emptyText}
        </p>
      ) : (
        <svg className="absolute inset-0 w-full h-full pointer-events-none" aria-hidden="true">
          {lines.map((line) => {
            const geom = geomById.get(line.id);
            if (!geom) return null;
            const { stroke, strokeDasharray } = lineStyle(line);
            return (
              <path
                key={line.id}
                data-testid={`${lineTestId}-${line.id}`}
                d={`M 0 ${geom.y1} C ${midX} ${geom.y1}, ${midX} ${geom.y2}, ${areaWidth} ${geom.y2}`}
                stroke={stroke}
                strokeWidth={2}
                strokeDasharray={strokeDasharray}
                fill="none"
                opacity={geom.clamped ? 0.35 : 1}
              />
            );
          })}
        </svg>
      )}

      {lines.map((line) => {
        const geom = geomById.get(line.id);
        const midY = geom ? (geom.y1 + geom.y2) / 2 : 0;
        return (
          <div
            key={line.id}
            style={{ position: "absolute", left: "50%", top: midY, transform: "translate(-50%, -50%)" }}
            className="pointer-events-auto"
          >
            {renderLineControl(line)}
          </div>
        );
      })}
    </div>
  );
}

/**
 * Two columns of ports with the lines between them: the shared body of the
 * topology editor's wiring dialog and the admin multi-connection dialog, over the
 * state of `usePortPicker`. What a line is, how it is drawn, and its control are
 * the dialog's.
 */
export function PortPicker<Line extends LineEnds>({
  picker,
  devices,
  header,
  hint,
  ...area
}: PortPickerProps<Line>) {
  const { availability, armed, dragFrom } = picker;
  const { areaRef, areaWidth, geomById, registerRow, onScroll } = useLineGeometry(
    area.lines,
    availability.source.ports,
    availability.target.ports,
    picker.filter,
  );
  // The other side is where the next port goes; an armed port decides before the
  // drag. Each side marks its own picked port, so a drag that starts across from
  // the armed port marks both.
  const pickedSide = (armed ?? dragFrom)?.side;
  const pickedPortId = (side: Side) => [armed, dragFrom].find((p) => p?.side === side)?.port.id ?? null;

  function renderColumn(side: Side) {
    const device = devices[side];
    if (!device) return <EmptyColumn side={side} />;
    const data = availability[side];
    return (
      <PortColumn
        side={side}
        deviceName={device.name}
        topologyType={device.topologyType}
        ports={picker.shownPorts[side]}
        totalCount={data.ports.length}
        isLoading={data.isLoading}
        loadError={data.loadError}
        visuals={picker.visuals[side]}
        cabledCount={data.cabled.size}
        filter={picker.filter[side]}
        onFilterChange={picker.onFilterChange[side]}
        armedPortId={pickedPortId(side)}
        highlightFree={pickedSide !== undefined && pickedSide !== side}
        interactionDisabled={picker.disabled}
        onPortMouseDown={picker.onPortMouseDown[side]}
        onPortActivate={picker.onPortActivate[side]}
        registerRowRef={registerRow[side]}
        onScroll={onScroll[side]}
      />
    );
  }

  return (
    <div className="flex flex-1 min-h-0">
      {renderColumn("source")}
      <div className="flex-1 flex flex-col border-x border-gray-200 min-w-[240px]">
        <div className="h-[94px] shrink-0 bg-gray-50 border-b border-gray-200 px-3 py-2 flex flex-col gap-2">
          {header}
          <p className="text-[11px] text-gray-500">{hint}</p>
        </div>
        <LineArea areaRef={areaRef} areaWidth={areaWidth} geomById={geomById} {...area} />
      </div>
      {renderColumn("target")}
    </div>
  );
}
