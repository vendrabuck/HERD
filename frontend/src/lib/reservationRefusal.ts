import { UNKNOWN_DEVICE_LABEL, UNKNOWN_TEMPLATE_LABEL } from "@/lib/canvasValues";
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import {
  hasFields,
  isListOf,
  isString,
  structuredDetail,
  type DeviceNameLookup,
} from "@/lib/errors";
import { isolated } from "@/lib/operatorText";

/**
 * A refused reservation create (422) or edit (400) that names things by id in
 * its sentence, for machine readers, answers the same ids beside `detail`
 * (issue #2152, RES-CREATE-23). The page writes its own text from them.
 */
interface RefusedIds {
  missing_device_ids?: string[];
  missing_template_ids?: string[];
  unreachable_edges?: {
    source_device_id: string | null;
    target_device_id: string | null;
    reason: string;
  }[];
  /** `reservation` when the refused lines are of the reservation's own wiring, its fork,
   * and not of the topology (RES-PATCH-8). */
  wiring_of?: string;
}

const isId = (value: unknown) => value === null || typeof value === "string";

function refusedIds(err: unknown): RefusedIds | null {
  const response = (err as { response?: { status?: unknown; data?: unknown } } | null | undefined)
    ?.response;
  if (response?.status !== 422 && response?.status !== 400) return null;
  const body = response.data;
  const nonEmpty = (entry: (value: unknown) => boolean) => (list: unknown) =>
    isListOf(list, entry) && list.length > 0;
  if (
    hasFields(body, { missing_device_ids: nonEmpty(isString) }) ||
    hasFields(body, { missing_template_ids: nonEmpty(isString) }) ||
    hasFields(body, {
      unreachable_edges: nonEmpty((edge) =>
        hasFields(edge, { source_device_id: isId, target_device_id: isId, reason: isString }),
      ),
    })
  ) {
    return body as RefusedIds;
  }
  return null;
}

/** Whether a refusal names lines of the reservation's own wiring that cannot be wired:
 * its last committed canvas holds them, so a live edit is where they are put right. */
export function refusesLinesOfTheReservation(err: unknown): boolean {
  const ids = refusedIds(err);
  return ids?.unreachable_edges !== undefined && ids.wiring_of === "reservation";
}

/** How many refused lines a toast lists before "and N more". */
export const REFUSED_LINE_LIMIT = 5;

/** A heading, then the lines, bounded. */
export function listed(heading: string, lines: string[]): string {
  const rest = lines.length - REFUSED_LINE_LIMIT;
  return [
    heading,
    ...lines.slice(0, REFUSED_LINE_LIMIT),
    ...(rest > 0 ? [`and ${rest} more`] : []),
  ].join("\n");
}

/** A device's name, isolated, or the words for one the lookup cannot name. */
export function deviceText(id: string | null, nameOf: DeviceNameLookup): string {
  const name = id === null ? undefined : nameOf(id);
  return name === undefined ? UNKNOWN_DEVICE_LABEL : isolated(name);
}

/**
 * The toast text of such a refusal, or null for any other failure, whose
 * sentence the caller shows through `errorDetail`. `refused` opens it
 * (`Reservation refused`, `Update refused`). A name the lookup answers is
 * operator text and goes through `isolated`; without one the words stand, never
 * an id. A device or template that was not found may be deleted or hidden from
 * the person: the server does not say which, so neither does the text.
 */
export function refusedByNameText(
  err: unknown,
  refused: string,
  deviceNameOf: DeviceNameLookup,
  templateNameOf: DeviceNameLookup = () => undefined,
): string | null {
  const ids = refusedIds(err);
  if (ids === null) return null;
  const device = (id: string | null) => deviceText(id, deviceNameOf);
  const notFound = (count: number, noun: string) =>
    count === 1
      ? `${refused}: 1 ${noun} was not found. It was deleted, or you cannot see it.`
      : `${refused}: ${count} ${noun}s were not found. Each was deleted, or you cannot see it.`;
  if (ids.missing_device_ids) {
    return listed(notFound(ids.missing_device_ids.length, "device"), ids.missing_device_ids.map(device));
  }
  if (ids.missing_template_ids) {
    return listed(
      notFound(ids.missing_template_ids.length, "template"),
      ids.missing_template_ids.map((id) => {
        const name = templateNameOf(id);
        return name === undefined ? UNKNOWN_TEMPLATE_LABEL : isolated(name);
      }),
    );
  }
  const edges = ids.unreachable_edges ?? [];
  const drawnOn = ids.wiring_of === "reservation" ? "the reservation's wiring" : "the topology";
  return listed(
    `${refused}: ${edges.length === 1 ? "1 line" : `${edges.length} lines`} of ${drawnOn} cannot be wired`,
    edges.map(
      (edge) =>
        `${device(edge.source_device_id)} to ${device(edge.target_device_id)}: ${invalidEdgeReasonText(edge.reason)}`,
    ),
  );
}

/**
 * The toast text of an edit (400) refused because the topology that judges it draws a
 * device the reservation would not hold (`topology_device_not_member`, RES-PATCH-8), or
 * null for any other failure. That is a reservation whose wiring is still to be copied
 * from the topology: a pending one, or an active one with no fork yet (issue #2240).
 */
export function topologyKeepsDeviceText(err: unknown, nameOf: DeviceNameLookup): string | null {
  const refusal = structuredDetail<{ device_ids: string[] }>(
    err,
    400,
    (d) =>
      d.error === "topology_device_not_member" &&
      isListOf(d.device_ids, isString) &&
      d.device_ids.length > 0,
  );
  if (refusal === null) return null;
  const one = refusal.device_ids.length === 1;
  const heading = `Update refused: the topology draws ${
    one ? "1 device" : `${refusal.device_ids.length} devices`
  } this reservation would not hold`;
  const nextStep = one
    ? "Keep it on the reservation, or take it off the topology first."
    : "Keep them on the reservation, or take them off the topology first.";
  return `${listed(heading, refusal.device_ids.map((id) => deviceText(id, nameOf)))}\n${nextStep}`;
}
