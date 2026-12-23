import { isAdminRole } from "@/lib/roles";
import { summarizeBulk } from "@/lib/reservationBulk";
import type { BulkOutcome } from "@/lib/reservationBulk";
import type { TopologyListItem } from "@/types/topology.types";

/**
 * Pure logic behind the Topologies page's delete gate and multi-select Delete
 * (issue #958). The settled-result folding (`applySettled`) and the summary
 * (`summarizeBulk`) are imported from reservationBulk.ts as is; only the
 * topology-specific gate and wording live here.
 */

type Caller = { id: string; role?: string | null } | null | undefined;

/**
 * Who may delete a topology: its creator, or role admin or superadmin. This is
 * exactly cabling's `delete_topology` rule (403 otherwise), never stricter and
 * never looser, and it is the ONE gate behind both the row's Delete button and
 * the bulk action.
 */
export function canDeleteTopologyAs(
  topology: Pick<TopologyListItem, "created_by">,
  user: Caller,
): boolean {
  if (!user) return false;
  return user.id === topology.created_by || isAdminRole(user.role);
}

export interface TopologyPartition {
  eligible: TopologyListItem[];
  /** Every skipped row is skipped for one reason: the caller may not delete it. */
  notYours: TopologyListItem[];
}

/** Split a selection per row, never per batch, through canDeleteTopologyAs. */
export function partitionTopologies(
  selected: readonly TopologyListItem[],
  user: Caller,
): TopologyPartition {
  const eligible: TopologyListItem[] = [];
  const notYours: TopologyListItem[] = [];
  for (const topology of selected) {
    if (canDeleteTopologyAs(topology, user)) eligible.push(topology);
    else notYours.push(topology);
  }
  return { eligible, notYours };
}

/**
 * Whether the list's current answer (`items`, undefined when there is none)
 * still has every topology of `eligible`. The confirmation deletes only then
 * (issue #2252): an answer can replace the one the dialog was drawn from
 * before the page draws again, and a topology that left the answer must not be
 * deleted, nor another set than the one the dialog names.
 */
export function allStillListed(
  eligible: readonly Pick<TopologyListItem, "id">[],
  items: readonly Pick<TopologyListItem, "id">[] | undefined,
): boolean {
  const listed = new Set((items ?? []).map((t) => t.id));
  return eligible.every((t) => listed.has(t.id));
}

function plural(n: number): string {
  return `${n} topolog${n === 1 ? "y" : "ies"}`;
}

function consequence(n: number): string {
  return n === 1
    ? "This permanently deletes it and its canvas data and cannot be undone."
    : "This permanently deletes them and their canvas data and cannot be undone.";
}

export const BULK_DELETE_TITLE = "Delete Topologies";
export const BULK_DELETE_KEEP_LABEL = "Keep topologies";

export function bulkDeleteConfirmLabel(partition: TopologyPartition): string {
  return `Delete ${plural(partition.eligible.length)}`;
}

/**
 * How many will be deleted, how many skipped and why. Never called with
 * nothing eligible (the action is disabled then).
 */
export function bulkDeleteDescription(partition: TopologyPartition): string {
  const { eligible, notYours } = partition;
  const effect = consequence(eligible.length);
  if (notYours.length === 0) return `Delete ${plural(eligible.length)}? ${effect}`;
  const total = eligible.length + notYours.length;
  return (
    `Delete ${eligible.length} of the ${total} selected topologies? ${effect} ` +
    `${notYours.length} will be skipped: not yours.`
  );
}

/** Why Delete selected is disabled when no selected row is eligible. */
export function noneDeletableMessage(partition: TopologyPartition): string {
  return `None of the selected topologies can be deleted: ${partition.notYours.length} not yours.`;
}

/**
 * The toast sentence: "Deleted 3 topologies", "Deleted 2, failed 1: reason",
 * and the lost-answer sentence for rows that got no usable answer
 * (`summarizeBulk`).
 */
export function summarizeDelete(outcome: BulkOutcome): string {
  return summarizeBulk(outcome, "Deleted", plural);
}
