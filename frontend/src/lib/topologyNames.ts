// How the Reservations list names a row's topology (issue #2140, RES-LIST-15).

/** Shown while the page's names read is out. */
export const TOPOLOGY_NAME_LOADING = "Loading";
/** Shown for a topology id the names read answered without: no such topology now. */
export const TOPOLOGY_DELETED = "Deleted topology";
/** Shown when the names read failed, so whether the topology exists is not known. */
export const TOPOLOGY_NAME_UNAVAILABLE = "Name not available";
/** Shown for a topology stored with an empty name (cabling refuses one; defensive). */
export const UNNAMED_TOPOLOGY = "Unnamed topology";

/** A topology's name (operator text, the caller isolates it) or the words in its place. */
export type TopologyNameText = { name: string } | { words: string };

/** The part of a names query this reads: its answer, if any, and whether it failed. */
export interface TopologyNamesRead {
  data?: ReadonlyMap<string, string>;
  isError: boolean;
}

/**
 * The cell text for a row's topology: `null` when the row has no topology (the
 * cell shows `-`), the name when the read holds it, and otherwise words, never
 * the id. An answer that already arrived wins over a later failed re-read, as
 * `loadState` decides for a page (CONVENTIONS, Load failures).
 */
export function topologyNameText(
  topologyId: string | null | undefined,
  read: TopologyNamesRead,
): TopologyNameText | null {
  if (!topologyId) return null;
  if (read.data) {
    const name = read.data.get(topologyId);
    if (name === undefined) return { words: TOPOLOGY_DELETED };
    return name === "" ? { words: UNNAMED_TOPOLOGY } : { name };
  }
  return { words: read.isError ? TOPOLOGY_NAME_UNAVAILABLE : TOPOLOGY_NAME_LOADING };
}
