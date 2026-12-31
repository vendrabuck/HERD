import { useCallback, useMemo, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { DEVICE_PLANS_KEY, useNewestPlans } from "@/api/devicePlans";
import { withFoundPlans, type LostPlan, type NewPlanKind } from "@/lib/devicePlans";
import type { DevicePlan, DevicePlanPage } from "@/types/devicePlan.types";

/**
 * The requests of this page whose answer was lost, a draft, a refinement, a plan of the rest,
 * or a confirm, until it is known how each ended or the page is left (AI-PLAN-25). It lives
 * with the page, not with the screen that sent the request, so a person who looks at
 * another plan meanwhile still finds out. One read runs at a time: the list while the
 * list is on screen (`planId` null), and the open plan, by `useDevicePlan`, while that is.
 */
export function useLostAnswers(planId: string | null) {
  const queryClient = useQueryClient();
  const [plans, setPlans] = useState<readonly LostPlan[]>([]);
  const [confirms, setConfirms] = useState<ReadonlyMap<string, number>>(new Map());

  const waiting = plans.filter((each) => each.found === null);
  const reading = useNewestPlans(planId === null && waiting.length > 0 ? Math.max(...waiting.map((each) => each.at)) : null);

  // Opened by now, a found plan needs no pointing at.
  const unopened = planId !== null && plans.some((each) => each.found?.id === planId) ? plans.filter((each) => each.found?.id !== planId) : plans;
  const after = reading.data === undefined ? unopened : withFoundPlans(unopened, reading.data.items);
  if (after !== plans) setPlans(after);

  /** Every plan this page has read or was answered, before a request is sent. */
  const knownPlans = useCallback((): ReadonlySet<string> => {
    const read = queryClient.getQueriesData<DevicePlan | DevicePlanPage>({ queryKey: DEVICE_PLANS_KEY });
    return new Set(read.flatMap(([, data]) => (data === undefined ? [] : "items" in data ? data.items.map((item) => item.id) : [data.id])));
  }, [queryClient]);

  const planLost = useCallback(
    (kind: NewPlanKind, from: string | null, known: ReadonlySet<string>) =>
      setPlans((before) => [...before, { kind, from, at: Date.now(), known, found: null }]),
    [],
  );
  /** A request that was answered made this plan, so it is no lost one's. */
  const planAnswered = useCallback(
    (id: string) => setPlans((before) => before.map((each) => ({ ...each, known: new Set([...each.known, id]) }))),
    [],
  );
  const confirmLost = useCallback((id: string) => setConfirms((before) => new Map(before).set(id, Date.now())), []);

  return useMemo(
    () => ({ plans, confirms, reading, knownPlans, planLost, planAnswered, confirmLost }),
    [plans, confirms, reading, knownPlans, planLost, planAnswered, confirmLost],
  );
}

export type LostAnswers = ReturnType<typeof useLostAnswers>;
