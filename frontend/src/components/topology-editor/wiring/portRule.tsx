import type { ReactNode } from "react";
import type { EdgeLayerType } from "@/types/topology.types";
import type { PortSideData } from "./usePortAvailability";
import { PortName } from "./PortName";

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

/** One port of one device, whichever column it is shown in. */
export function portKey(deviceId: string, portId: string): string {
  return JSON.stringify([deviceId, portId]);
}

export interface PortBlocks {
  /** The ports a line of this session uses, by `portKey`, with the line's layer if it has one. */
  taken: ReadonlyMap<string, EdgeLayerType | undefined>;
  /** The ids of the ports a line on the canvas uses. */
  canvasWired: ReadonlySet<string>;
  /** Whether a backbone port is refused: for a drawn line, not for a registered cable. */
  refusesBackbone: boolean;
}

/** The status of each port of one side. */
export function portVisuals(side: PortSideData, blocks: PortBlocks): VisualsById {
  const statusOf = (id: string, name: string): PortStatus => {
    if (blocks.taken.has(portKey(side.deviceId, id))) return "session-wired";
    if (blocks.refusesBackbone && side.backbone.has(name)) return "backbone";
    return blocks.canvasWired.has(id) ? "canvas-wired" : "free";
  };
  return new Map(
    side.ports.map((port) => [
      port.id,
      {
        status: statusOf(port.id, port.name),
        layer: blocks.taken.get(portKey(side.deviceId, port.id)),
        cabled: side.cabled.has(port.name),
      },
    ]),
  );
}

/** Why this port takes no line, or null when it takes one. */
export function portRefusal(name: string, visual: PortVisual | undefined): ReactNode {
  if (!visual || visual.status === "free") return null;
  return (
    <>
      <PortName name={name} /> {STATUS_WORDS[visual.status].refusal}
    </>
  );
}
