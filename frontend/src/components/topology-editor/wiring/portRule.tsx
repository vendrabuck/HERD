import type { ReactNode } from "react";
import type { Port } from "@/types/port.types";
import type { EdgeLayerType, LayerEdgeData } from "@/types/topology.types";
import { isAnnotationEdge } from "../edges/groupEdgesForRender";
import type { LineEnds } from "./useLineGeometry";
import type { PortSideData } from "./usePortAvailability";
import type { Side } from "./PortColumn";
import { PortName } from "./PortName";

/**
 * THE rule of the port picker, for every dialog that picks a port or a pair of
 * ports: which ports take a line, which pairs may be joined, and the words for a
 * port or a pair that is refused (TOPO-WIRE-9). A dialog says what kind of line it
 * draws and which ports are in use; it decides none of this itself.
 */

/** A line between two ports, not yet confirmed. What else it holds is the dialog's. */
export interface PickedLine extends LineEnds {
  sourcePortName: string;
  targetPortName: string;
  layer?: EdgeLayerType;
}

/**
 * Whether a port takes a line. `free` does; the others do not:
 *
 * - `session-wired`: a line of this dialog session uses it;
 * - `canvas-wired`: a line on the canvas uses it (issue #517 review item 8);
 * - `backbone`: a shared connection between switches uses it (ADR 0019
 *   BB-PROT-6).
 *
 * A registered cable decides nothing here: a cabled port takes a line like any
 * other and carries a tag (issue #517 review item 1).
 */
export type PortStatus = "free" | "session-wired" | "canvas-wired" | "backbone";

export interface PortVisual {
  status: PortStatus;
  layer?: EdgeLayerType;
  cabled: boolean;
}

export type VisualsById = Map<string, PortVisual>;

interface StatusWords {
  /** The row's title, which is also its accessible description. */
  title: string;
  /** After the port's name, when a click on it is refused. */
  refusal: string;
  /** After the port's name in a list that takes text only. */
  option: string;
}

/** What each status that takes no line is called, wherever a port is shown. */
export const STATUS_WORDS: Record<Exclude<PortStatus, "free">, StatusWords> = {
  "session-wired": {
    title: "Already has a line in this session",
    refusal: "already has a line in this session",
    option: "(already picked)",
  },
  "canvas-wired": {
    title: "already connected on the canvas",
    refusal: "is already connected on the canvas",
    option: "(already connected)",
  },
  backbone: {
    title: "A backbone port: a shared link between switches uses it, so no drawn link can end on it",
    refusal:
      "is a backbone port: a shared link between switches uses it, so a drawn link cannot end on it",
    option: "(backbone)",
  },
};

/** After the name of a port that left the list between two steps of a gesture. */
export const GONE_REFUSAL = "is no longer available; pick a port again";

/**
 * What a line is. `line` is drawn on a canvas; `cable` is a connection an admin
 * registers. Cabling takes a second cable on a port and one beside a shared
 * connection (TOPO-CONN-4), so a cable is refused only a port that another line of
 * the session uses; a drawn line is also refused a backbone port and one that a
 * line on the canvas uses.
 */
export type LinkKind = "line" | "cable";

/**
 * One port, whichever column it is shown in: its device and its name. That is how
 * cabling knows a port (TOPO-CONN-3), and inventory lets two ports of a device
 * share a name (INV-PORT-9), so two such rows are one port here.
 */
export function portKey(deviceId: string, name: string): string {
  return JSON.stringify([deviceId, name]);
}

/** The ports in use, by `portKey`, with the layer of the line that uses each, if it has one. */
export type TakenPorts = ReadonlyMap<string, EdgeLayerType | undefined>;

/** The ports the lines of a session use, on either side. */
export function takenPorts(lines: PickedLine[], deviceIds: Record<Side, string>): TakenPorts {
  return new Map(
    lines.flatMap((line) => [
      [portKey(deviceIds.source, line.sourcePortName), line.layer],
      [portKey(deviceIds.target, line.targetPortName), line.layer],
    ]),
  );
}

/** What the rule reads of a line on the canvas. */
interface CanvasLine {
  source: string;
  target: string;
  data?: LayerEdgeData;
}

/**
 * The ports of one canvas node that a line on the canvas uses, whoever is at its other
 * end: the port's name, which is all a line from a CSV import holds and all that cabling
 * reads, and its id, which finds a port renamed since its line was drawn.
 */
export function wiredPortsOf(nodeId: string, lines: readonly CanvasLine[]): ReadonlySet<string> {
  const wired = new Set<string>();
  const add = (port: unknown) => {
    if (typeof port === "string" && port) wired.add(port);
  };
  for (const { source, target, data } of lines) {
    if (!data || isAnnotationEdge(data)) continue;
    if (source === nodeId) [data.source_port_id, data.source_port_name].forEach(add);
    if (target === nodeId) [data.target_port_id, data.target_port_name].forEach(add);
  }
  return wired;
}

/** The status of each port of one side. `canvasWired` holds ids and names (`wiredPortsOf`). */
export function portVisuals(
  side: PortSideData,
  link: LinkKind,
  taken: TakenPorts,
  canvasWired: ReadonlySet<string>,
): VisualsById {
  const isWired = (port: Port) => canvasWired.has(port.id) || canvasWired.has(port.name);
  const wiredNames = new Set(side.ports.filter(isWired).map((p) => p.name));
  const statusOf = (name: string): PortStatus => {
    if (taken.has(portKey(side.deviceId, name))) return "session-wired";
    if (link === "cable") return "free";
    if (side.backbone.has(name)) return "backbone";
    return wiredNames.has(name) ? "canvas-wired" : "free";
  };
  return new Map(
    side.ports.map((port) => [
      port.id,
      {
        status: statusOf(port.name),
        layer: taken.get(portKey(side.deviceId, port.name)),
        cabled: side.cabled.has(port.name),
      },
    ]),
  );
}

/** Why this port takes no line, or null when it takes one. No visual: it left the list. */
export function portRefusal(name: string, visual: PortVisual | undefined): ReactNode {
  if (visual?.status === "free") return null;
  return (
    <>
      <PortName name={name} /> {visual ? STATUS_WORDS[visual.status].refusal : GONE_REFUSAL}
    </>
  );
}

/**
 * Why no line may join these two ports, each of which takes a line, or null. The
 * words are cabling's own for a cable (TOPO-CONN-3). A canvas with such a line is
 * stored, but there is nothing to wire for it, and it would use its port twice.
 */
export function pairRefusal(
  deviceIds: Record<Side, string>,
  sourcePort: string,
  targetPort: string,
): string | null {
  const samePort = portKey(deviceIds.source, sourcePort) === portKey(deviceIds.target, targetPort);
  return samePort ? "Cannot connect a port to itself" : null;
}

function firstOfEachName(ports: Port[]): Port[] {
  const names = new Set<string>();
  return ports.filter((p) => !names.has(p.name) && names.add(p.name));
}

/**
 * The lines `Connect 1:1 in order` draws between the free ports each column shows,
 * or why it draws none. Two devices pair row by row. One device on both sides shows
 * the same ports twice, so the ports both columns show pair as neighbours, (1, 2),
 * (3, 4), and an odd one is left.
 */
export function pairsInOrder(
  deviceIds: Record<Side, string>,
  shown: Record<Side, Port[]>,
): { pairs: [Port, Port][] } | { refusal: string } {
  if (!deviceIds.source || !deviceIds.target) return { refusal: "Pick a device on each side first" };
  const source = firstOfEachName(shown.source);
  const target = firstOfEachName(shown.target);
  if (deviceIds.source !== deviceIds.target) {
    const count = Math.min(source.length, target.length);
    if (count === 0) return { refusal: "No free ports left to pair" };
    return { pairs: source.slice(0, count).map((port, i) => [port, target[i]]) };
  }
  const targetNames = new Set(target.map((p) => p.name));
  const both = source.filter((p) => targetNames.has(p.name));
  if (both.length < 2) return { refusal: "Need at least two free ports to pair" };
  return {
    pairs: Array.from({ length: Math.floor(both.length / 2) }, (_, i) => [both[2 * i], both[2 * i + 1]]),
  };
}
