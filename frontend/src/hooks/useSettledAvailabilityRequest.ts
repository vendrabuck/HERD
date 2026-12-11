import { useEffect, useState } from "react";
import { hashKey } from "@tanstack/react-query";
import type { AvailabilityRequest } from "@/types/reservation.types";

/**
 * How long a typed window must stay unchanged before it is asked about (issue
 * #1968), the pause the list pages' search boxes wait. A `datetime-local`
 * input reports a new value as each segment changes, so typing a year digit
 * by digit passes through windows the user never meant (the years 2, 20, and
 * 202, each longer than the duration cap).
 */
export const AVAILABILITY_SETTLE_MS = 300;

/**
 * The question to ask for `request` (issue #1968): the request the component
 * mounted with at once, and every later one once it has stayed unchanged for
 * AVAILABILITY_SETTLE_MS, a change to null (nothing to ask) included. Two
 * requests are the same question when their query keys hash alike. `pending`
 * is true while `request` names a question not asked yet, so the caller shows
 * neither the previous question's answer nor its failure meanwhile.
 */
export function useSettledAvailabilityRequest(request: AvailabilityRequest | null): {
  settled: AvailabilityRequest | null;
  pending: boolean;
} {
  const [settled, setSettled] = useState(request);
  const key = hashKey([request]);
  const settledKey = hashKey([settled]);
  useEffect(() => {
    if (key === settledKey) return;
    const timer = setTimeout(() => setSettled(request), AVAILABILITY_SETTLE_MS);
    return () => clearTimeout(timer);
    // Keyed on the question's hash, not the object: a parent that rebuilds an
    // equal request on a render must not restart the pause.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key, settledKey]);
  return { settled, pending: request !== null && key !== settledKey };
}
