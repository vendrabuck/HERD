import { useMemo } from "react";
import { useEarlierDevicePlans } from "@/api/devicePlans";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { planChanges } from "@/lib/devicePlans";
import { loadState } from "@/lib/loadState";
import type { DevicePlan } from "@/types/devicePlan.types";

/**
 * What a plan changed, by the plans it came from; asked only for one its person can still
 * change (`isAsked`). `isLoading` until that is known or could not be read: a read that failed
 * stays failed, so a Retry holds nothing again.
 */
export function useEarlierPlans(plan: DevicePlan, isAsked: boolean) {
  const from = isAsked ? plan.from_plan_id : null;
  const query = useEarlierDevicePlans(from);
  const state = loadState(useHeldFailure(query));
  const earlier = from !== null && state === "loaded" ? (query.data ?? null) : null;
  const changes = useMemo(() => (earlier === null || earlier.plans.length === 0 ? null : planChanges(earlier.plans, plan)), [earlier, plan]);
  return {
    query,
    earlier,
    isLoading: from !== null && state === "loading",
    changes,
  };
}
