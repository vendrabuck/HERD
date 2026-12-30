import type { MouseEvent, ReactNode, RefObject } from "react";
import { Button } from "@/components/ui/Button";
import type { TopologyType } from "@/types/device.types";
import { PortColumn, type Side } from "./PortColumn";
import { Announcement } from "./Announcement";
import { PortName } from "./PortName";
import type { PickedLine } from "./portRule";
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

export interface PortPickerProps<Line extends PickedLine>
  extends Omit<LineAreaProps<Line>, "lines" | "onAreaClick"> {
  picker: PortPickerState<Line>;
  /** The device of each column; null shows a column with no device selected. */
  devices: Record<Side, PickerDevice | null>;
  /** The row above the hint, in the header between the two columns. */
  header: ReactNode;
  /** How the count of free ports names each side: "source", "on A". */
  sideNames: Record<Side, string>;
  /** What the review strip says of a line after its two ports. */
  reviewMarks: (line: Line) => ReactNode;
  /** A row of the dialog's own above the buttons. */
  details?: ReactNode;
  /** What the dialog says under the count of free ports. */
  notes?: ReactNode;
  /** The dialog's own buttons, after the picker's. */
  actions: ReactNode;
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
 * One row for each line not yet confirmed. A port's name may be 255 characters
 * long, so it breaks inside the row and the Remove button keeps its place.
 */
function ReviewStrip<Line extends PickedLine>({
  lines,
  emptyText,
  reviewMarks,
  busy,
  onRemove,
}: Pick<PortPickerProps<Line>, "emptyText" | "reviewMarks"> & {
  lines: Line[];
  busy: boolean;
  onRemove: (lineId: string) => void;
}) {
  return (
    <div
      data-testid="review-strip"
      className="bg-gray-50 border-t border-gray-200 max-h-[168px] overflow-y-auto"
    >
      {lines.length === 0 && <p className="px-3 py-2 text-xs text-gray-400">{emptyText}</p>}
      {lines.map((line) => (
        <div
          key={line.id}
          className="flex items-center gap-2 px-3 py-1 text-xs border-b border-gray-100 last:border-b-0"
        >
          <span className="min-w-0">
            <PortName name={line.sourcePortName} className="font-mono" />{" "}
            <span className="text-gray-400">to</span>{" "}
            <PortName name={line.targetPortName} className="font-mono" />
          </span>
          {reviewMarks(line)}
          <button
            type="button"
            onClick={() => onRemove(line.id)}
            disabled={busy}
            aria-label={`Remove ${line.sourcePortName} to ${line.targetPortName}`}
            className="ml-auto shrink-0 text-gray-400 hover:text-gray-600 disabled:opacity-50"
          >
            &times;
          </button>
        </div>
      ))}
    </div>
  );
}

/**
 * The shared body of the topology editor's wiring dialog and the admin
 * multi-connection dialog, over the state of `usePortPicker`: two columns of ports
 * with the lines between them, the review strip, and the row of buttons with the
 * message about the last action. What a line is, how it is drawn, its control, and
 * what is done with the lines are the dialog's.
 */
export function PortPicker<Line extends PickedLine>({
  picker,
  devices,
  header,
  sideNames,
  reviewMarks,
  details,
  notes,
  actions,
  ...area
}: PortPickerProps<Line>) {
  const { availability, armed, dragFrom, lines, freeCounts, reviewOpen, setReviewOpen } =
    picker;
  const { areaRef, areaWidth, geomById, registerRow, onScroll } = useLineGeometry(
    lines,
    availability.source.ports,
    availability.target.ports,
  );
  // The other side is where the next port goes; an armed port decides before the
  // drag. Each side marks its own picked port, so a drag that starts across from
  // the armed port marks both.
  const pickedSide = (armed ?? dragFrom)?.side;
  const pickedPortId = (side: Side) => [armed, dragFrom].find((p) => p?.side === side)?.port.id ?? null;

  // The port picked, where the other column shows the same device's ports: no line
  // joins a port to itself, so that row is not where the next port goes.
  const { source, target } = availability;
  const pickedName = source.deviceId === target.deviceId ? (armed ?? dragFrom)?.port.name : undefined;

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
        refreshError={data.refreshError}
        visuals={picker.visuals[side]}
        cabledCount={data.cabled.size}
        filter={picker.filter[side]}
        onFilterChange={picker.onFilterChange[side]}
        armedPortId={pickedPortId(side)}
        highlightFree={pickedSide !== undefined && pickedSide !== side}
        highlightSkips={pickedName}
        interactionDisabled={picker.disabled}
        onPortMouseDown={picker.onPortMouseDown[side]}
        onPortActivate={picker.onPortActivate[side]}
        registerRowRef={registerRow[side]}
        onScroll={onScroll[side]}
      />
    );
  }

  return (
    <>
      <div className="flex flex-1 min-h-0">
        {renderColumn("source")}
        <div className="flex-1 flex flex-col border-x border-gray-200 min-w-[240px]">
          <div className="h-[94px] shrink-0 bg-gray-50 border-b border-gray-200 px-3 py-2 flex flex-col gap-2">
            {header}
            <p className="text-[11px] text-gray-500">{picker.hint}</p>
          </div>
          <LineArea
            areaRef={areaRef}
            areaWidth={areaWidth}
            geomById={geomById}
            lines={lines}
            onAreaClick={() => picker.selectLine(null)}
            {...area}
          />
        </div>
        {renderColumn("target")}
      </div>

      {reviewOpen && (
        <ReviewStrip
          lines={lines}
          emptyText={area.emptyText}
          reviewMarks={reviewMarks}
          busy={picker.busy}
          onRemove={picker.removeLine}
        />
      )}
      {details}

      <div className="flex items-center gap-3 px-4 py-3 border-t border-gray-200">
        <div className="flex-1 min-w-0">
          <p className="text-xs text-gray-500">
            Free ports:{" "}
            {availability.portsUnknown
              ? "not known"
              : `${freeCounts.source} ${sideNames.source}, ${freeCounts.target} ${sideNames.target}`}
          </p>
          {notes}
          <Announcement said={picker.message} />
        </div>
        <Button variant="ghost" size="sm" onClick={() => setReviewOpen(!reviewOpen)}>
          Review ({lines.length})
        </Button>
        <Button variant="outline" size="sm" onClick={picker.connectInOrder} disabled={picker.disabled}>
          Connect 1:1 in order
        </Button>
        {actions}
      </div>
    </>
  );
}
