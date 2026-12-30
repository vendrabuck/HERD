import { useState } from "react";
import { Link } from "react-router-dom";
import { useDevicePlans } from "@/api/devicePlans";
import { Card, CardHeader } from "@/components/ui/Card";
import { EmptyState } from "@/components/ui/EmptyState";
import { Pagination } from "@/components/ui/Pagination";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { CREATE_WITH_AI_PATH, countedDevices, isDevicePlanPage, outcomeSummary, STATE_LABELS } from "@/lib/devicePlans";
import { loadState, noItems } from "@/lib/loadState";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import type { DevicePlanSummary } from "@/types/devicePlan.types";

const PAGE_SIZE = 20;

/** The person's own plans and every confirmed one, newest first (AI-PLAN-16). */
export function PlanList() {
  const [skip, setSkip] = useState(0);
  const query = useDevicePlans(skip, PAGE_SIZE);
  const state = loadState(useHeldFailure(query, isDevicePlanPage), noItems, isDevicePlanPage);
  return (
    <Card>
      <CardHeader title="Plans" />
      <p className="px-4 pt-3 text-sm text-gray-600">
        Your own plans and every confirmed one. A plan nobody confirms is deleted 24 hours after it was made.
      </p>
      <ReadFailure what="the plans" query={query} isValid={isDevicePlanPage} className="m-4" />
      {state === "loading" && <EmptyState>Loading plans...</EmptyState>}
      {state === "empty" && <EmptyState>No plans yet</EmptyState>}
      {state === "loaded" && query.data && (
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
              {query.data.items.map((plan) => (
                <PlanListRow key={plan.id} plan={plan} />
              ))}
            </tbody>
          </table>
        </div>
      )}
      {(state === "loaded" || state === "empty") && query.data && (
        <Pagination total={query.data.total} skip={skip} limit={PAGE_SIZE} onPageChange={setSkip} />
      )}
    </Card>
  );
}

function PlanListRow({ plan }: { plan: DevicePlanSummary }) {
  return (
    <tr className="hover:bg-gray-50">
      <td className={`px-4 py-3 ${BREAK_ANYWHERE_CLASS}`}>
        <Link
          to={`${CREATE_WITH_AI_PATH}?plan=${encodeURIComponent(plan.id)}`}
          className="text-blue-600 hover:underline"
        >
          {countedDevices(plan.devices)} from <bdi>{containedText(plan.template_name)}</bdi>
        </Link>
      </td>
      <td className="px-4 py-3">
        <TopoBadge type={plan.topology_type} />
      </td>
      <td className="px-4 py-3">
        <StatusBadge status={`PLAN_${plan.state}`} label={STATE_LABELS[plan.state]} />
      </td>
      <td className="px-4 py-3 text-gray-600">
        {outcomeSummary(plan) || (plan.refused > 0 ? `${plan.refused} left out` : "")}
      </td>
      <td className={`px-4 py-3 text-gray-600 ${BREAK_ANYWHERE_CLASS}`}>
        <bdi>{containedText(plan.person)}</bdi>
      </td>
      <td className="px-4 py-3 text-gray-600">{new Date(plan.created_at).toLocaleString()}</td>
    </tr>
  );
}
