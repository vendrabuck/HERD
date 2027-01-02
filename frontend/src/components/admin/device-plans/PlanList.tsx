import { useState } from "react";
import { Link } from "react-router-dom";
import { PLANS_PAGE_SIZE, useDevicePlans } from "@/api/devicePlans";
import { PlanName } from "@/components/admin/device-plans/PlanName";
import { Card, CardHeader } from "@/components/ui/Card";
import { EmptyState } from "@/components/ui/EmptyState";
import { Pagination } from "@/components/ui/Pagination";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { CREATE_WITH_AI_PATH, outcomeSummary, STATE_LABELS } from "@/lib/devicePlans";
import { loadState, noItems } from "@/lib/loadState";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlanSummary } from "@/types/devicePlan.types";

/** The person's own plans and every confirmed one, newest first (AI-PLAN-16). */
export function PlanList() {
  const [skip, setSkip] = useState(0);
  const query = useDevicePlans(skip);
  const state = loadState(useHeldFailure(query), noItems);
  const items = state === "loaded" ? (query.data?.items ?? []) : [];
  // An open plan that a newer one came from looks like it and can still be confirmed.
  const replaced = new Set(items.map((plan) => plan.from_plan_id));
  return (
    <Card>
      <CardHeader title="Plans" />
      <p className="px-4 pt-3 text-sm text-gray-600">
        Your own plans and every confirmed one. A plan nobody confirms is deleted 24 hours after it was made.
      </p>
      <ReadFailure what="the plans" query={query} className="m-4" />
      {state === "loading" && <EmptyState>Loading plans...</EmptyState>}
      {state === "empty" && <EmptyState>No plans yet</EmptyState>}
      {state === "loaded" && (
        <div className="overflow-x-auto mt-3">
          <table className="w-full min-w-[800px] text-sm text-left">
            <thead className="bg-gray-50 text-gray-600 uppercase text-xs">
              <tr>
                <th scope="col" className="px-4 py-3">Plan</th>
                <th scope="col" className="px-4 py-3">Topology</th>
                <th scope="col" className="px-4 py-3">State</th>
                <th scope="col" className="px-4 py-3">Result</th>
                <th scope="col" className="px-4 py-3">Made by</th>
                <th scope="col" className="px-4 py-3">Made</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-gray-100">
              {items.map((plan) => (
                <PlanListRow key={plan.id} plan={plan} isReplaced={replaced.has(plan.id)} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {(state === "loaded" || state === "empty") && query.data && (
        <Pagination total={query.data.total} skip={skip} limit={PLANS_PAGE_SIZE} onPageChange={setSkip} />
      )}
    </Card>
  );
}

function PlanListRow({ plan, isReplaced }: { plan: DevicePlanSummary; isReplaced: boolean }) {
  return (
    <tr className="hover:bg-gray-50">
      <td className={`px-4 py-3 ${BREAK_ANYWHERE_CLASS}`}>
        <Link
          to={`${CREATE_WITH_AI_PATH}?plan=${encodeURIComponent(plan.id)}`}
          className="text-blue-600 hover:underline"
        >
          <PlanName plan={plan} isFirst />
        </Link>
      </td>
      <td className="px-4 py-3">
        {plan.topology_type !== null && <TopoBadge type={plan.topology_type} />}
      </td>
      <td className="px-4 py-3">
        <StatusBadge status={`PLAN_${plan.state}`} label={STATE_LABELS[plan.state]} />
        {plan.state === "open" && isReplaced && (
          <span className="block mt-1 text-xs text-gray-600">replaced by a later plan</span>
        )}
      </td>
      <td className="px-4 py-3 text-gray-600">
        {outcomeSummary(plan) || (plan.refused > 0 ? `${plan.refused} left out` : "")}
        {/* The list does not carry what became of the template. */}
        {plan.creates_template === true && plan.state === "done" && <span className="block">Template: open the plan to see</span>}
      </td>
      <td className={`px-4 py-3 text-gray-600 ${BREAK_ANYWHERE_CLASS}`}>
        <bdi>{containedText(plan.person)}</bdi>
      </td>
      <td className="px-4 py-3 text-gray-600">{new Date(plan.created_at).toLocaleString()}</td>
    </tr>
  );
}
