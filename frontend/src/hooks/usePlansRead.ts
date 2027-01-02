import { useCallback, useEffect, useRef } from "react";
import { useQueryClient, type Query } from "@tanstack/react-query";
import { EARLIER_PLANS_KEY, DEVICE_PLANS_KEY } from "@/api/devicePlans";
import type { EarlierPlans } from "@/lib/devicePlans";
import type { DevicePlan, DevicePlanPage } from "@/types/devicePlan.types";

const isPlansQuery = ({ queryKey: [area, what] }: Pick<Query, "queryKey">) =>
  area === "ai" && (what === DEVICE_PLANS_KEY[1] || what === EARLIER_PLANS_KEY[1]);

const idsIn = (data: DevicePlanPage | DevicePlan | EarlierPlans): string[] =>
  "items" in data ? data.items.map((plan) => plan.id) : "plans" in data ? [...data.plans, ...(data.base === undefined ? [] : [data.base])].map((plan) => plan.id) : [data.id];

/**
 * Every plan this page has read or was answered, in a page of the list, alone, or as one that
 * a plan came from. They are kept as long as the page is there: the query cache drops a read
 * that nothing shows after five minutes, and a page of the list with its next read.
 */
export function usePlansRead(): () => ReadonlySet<string> {
  const cache = useQueryClient().getQueryCache();
  const read = useRef(new Set<string>());
  const keep = useCallback((query: Query) => {
    if (!isPlansQuery(query) || query.state.data === undefined) return;
    for (const id of idsIn(query.state.data as DevicePlanPage | DevicePlan | EarlierPlans)) read.current.add(id);
  }, []);
  useEffect(() => {
    cache.getAll().forEach((query) => keep(query));
    return cache.subscribe((event) => {
      if (event.type === "updated" && event.action.type === "success") keep(event.query);
    });
  }, [cache, keep]);
  return useCallback(() => new Set(read.current), []);
}
