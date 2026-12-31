import { useCallback, useMemo, useRef, useState } from "react";
import { readPlansBeforeARequest, useNewestPlans } from "@/api/devicePlans";
import { usePlansRead } from "@/hooks/usePlansRead";
import { EMPTY_LEDGER, listReadBackTo, lostPlans, withFoundPlans, withRead, type NewPlanKind, type PlanRequest } from "@/lib/lostPlans";

/**
 * The requests of this page whose answer was lost, a draft, a refinement, a plan of the rest,
 * or a confirm, until it is known how each ended or the page is left (AI-PLAN-25). It lives
 * with the page, not with the screen that sent the request, so a person who looks at
 * another plan meanwhile still finds out. One read runs at a time: the list while the
 * list is on screen (`planId` null), and the open plan, by `useDevicePlan`, while that is.
 */
export function useLostAnswers(planId: string | null) {
  const plansRead = usePlansRead();
  const [ledger, setLedger] = useState(EMPTY_LEDGER);
  const [confirms, setConfirms] = useState<ReadonlyMap<string, number>>(new Map());
  const sent = useRef(0);

  const waitingSince = ledger.requests.flatMap((each) => (each.lostAt === null || each.found !== null ? [] : [each.lostAt]));
  const reading = useNewestPlans(planId === null && waitingSince.length > 0 ? Math.max(...waitingSince) : null);

  // What the list held is of use only while a request is followed.
  const isRead = reading.data !== undefined && ledger.requests.length > 0;
  let after = withFoundPlans(isRead ? withRead(ledger, reading.data.items) : ledger);
  // Opened by now, a found plan needs no pointing at.
  if (planId !== null && after.requests.some((each) => each.found?.id === planId)) {
    after = { ...after, requests: after.requests.filter((each) => each.found?.id !== planId) };
  }
  if (after !== ledger) setLedger(after);

  /**
   * To be awaited just before a request for a new plan is sent: reads the list, so that a
   * plan made before the request is never taken for its own. A read that fails holds nothing up.
   */
  const planAsked = useCallback(
    async (kind: NewPlanKind, from: string | null): Promise<number> => {
      const list = await readPlansBeforeARequest();
      const items = list?.items ?? [];
      const request: PlanRequest = {
        id: (sent.current += 1),
        kind,
        from,
        known: new Set([...plansRead(), ...items.map((item) => item.id)]),
        readBackTo: list === null ? null : listReadBackTo(list),
        lostAt: null,
        found: null,
      };
      setLedger((before) => {
        const { read, requests } = withRead(before, items);
        return { read, requests: [...requests, request] };
      });
      return request.id;
    },
    [plansRead],
  );
  const planLost = useCallback(
    (id: number) =>
      setLedger((before) => ({
        ...before,
        requests: before.requests.map((each) => (each.id === id ? { ...each, lostAt: Date.now() } : each)),
      })),
    [],
  );
  /** The request was answered: with the plan `madeId`, which is no other request's, or with a refusal, and made none. */
  const planEnded = useCallback(
    (id: number, madeId: string | null) =>
      setLedger((before) => ({
        ...before,
        requests: before.requests
          .filter((each) => each.id !== id)
          .map((each) => (madeId === null ? each : { ...each, known: new Set([...each.known, madeId]) })),
      })),
    [],
  );
  const confirmLost = useCallback((id: string) => setConfirms((before) => new Map(before).set(id, Date.now())), []);

  const plans = useMemo(() => lostPlans(ledger), [ledger]);
  return useMemo(
    () => ({ plans, confirms, reading, planAsked, planLost, planEnded, confirmLost }),
    [plans, confirms, reading, planAsked, planLost, planEnded, confirmLost],
  );
}

export type LostAnswers = ReturnType<typeof useLostAnswers>;
