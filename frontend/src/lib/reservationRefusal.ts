import { UNKNOWN_DEVICE_LABEL, UNKNOWN_TEMPLATE_LABEL } from "@/lib/canvasValues";
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import { hasFields, isListOf, isString, type DeviceNameLookup } from "@/lib/errors";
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
  const device = (id: string | null) => {
    const name = id === null ? undefined : deviceNameOf(id);
    return name === undefined ? UNKNOWN_DEVICE_LABEL : isolated(name);
  };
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
  return listed(
    edges.length === 1
      ? `${refused}: 1 line of the topology cannot be wired`
      : `${refused}: ${edges.length} lines of the topology cannot be wired`,
    edges.map(
      (edge) =>
        `${device(edge.source_device_id)} to ${device(edge.target_device_id)}: ${invalidEdgeReasonText(edge.reason)}`,
    ),
  );
}
