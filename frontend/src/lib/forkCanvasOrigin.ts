import type { ForkCanvasOrigin } from "@/types/reservation.types";

// What the canvas on screen was made from, for each reservation's fork this tab has opened.
// Kept here and not in the editor, like the order of its writes: a draft that is sent as the
// editor closes needs it too.
const origins = new Map<string, ForkCanvasOrigin>();

/**
 * The editor put a canvas it read from the server on screen, which was made from `version`.
 * It gets an id of its own, and the server keeps that id with each version committed from it,
 * so a Commit whose answer was lost is known as the person's own (TOPO-ORDER-4). A browser
 * that offers no `randomUUID` names the version alone.
 */
export function forkCanvasOpened(reservationId: string, version: number): void {
  origins.set(reservationId, { version, canvas_id: self.crypto?.randomUUID?.() });
}

/** The person has the wiring of `version` in view: their Commit stored it, or they restored
 * it. An older one takes nothing from what they saw before. */
export function forkVersionSeen(reservationId: string, version: number): void {
  const origin = origins.get(reservationId);
  if (origin && version > origin.version) origins.set(reservationId, { ...origin, version });
}

/** What a draft, a Commit, and a restore say of the canvas. `over` is the newer version the
 * person was shown and chose to replace, for that one Commit. */
export function forkCanvasOrigin(reservationId: string, over?: number): ForkCanvasOrigin | undefined {
  const origin = origins.get(reservationId);
  return origin && over !== undefined ? { ...origin, version: over } : origin;
}
