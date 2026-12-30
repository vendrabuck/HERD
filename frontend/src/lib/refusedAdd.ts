import { detailText, errorDetail, responseDetail } from "@/lib/errors";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import { toastWriteFailure } from "@/lib/removalOutcome";

const UUID = /\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b/gi;

/** An item a page offers to add: its id and the name its list shows. */
interface NamedItem {
  id: string;
  label: string;
}

/**
 * The toast of an add to a group that failed. With no usable answer the items may have
 * been added, and `lostText` says so (issue #2489). A refusal (issue #2333) names what
 * it refused by id in its sentence (`Devices not found: <ids>`, INV-GRP-7; `Users
 * not found: <ids>`, IAM-GROUP-13), for machine readers, and the page's list shows
 * names, so each id of an item in `offered` (what the list offered when the add was
 * sent) is written as that item's name. Names are put in before the length bound
 * and in one pass, so a name that itself holds an id is not read again. An id the
 * page cannot name stays, and a failure that names none of them reads as
 * `errorDetail` words it.
 */
export function toastFailedAdd(
  err: unknown,
  offered: readonly NamedItem[],
  lostText: string,
  fallback: string,
): void {
  // A name is operator text: it may be one long unbroken word.
  toastWriteFailure(err, lostText, (refusal) => refusedAddText(refusal, offered, fallback), undefined, {
    className: BREAK_ANYWHERE_CLASS,
  });
}

function refusedAddText(err: unknown, offered: readonly NamedItem[], fallback: string): string {
  const detail = responseDetail(err);
  if (typeof detail !== "string") return errorDetail(err, fallback);
  const labels = new Map(offered.map((item) => [item.id.toLowerCase(), item.label]));
  const named = detail.replace(UUID, (id) => {
    const label = labels.get(id.toLowerCase());
    return label === undefined ? id : isolated(label);
  });
  return detailText(named, fallback);
}
