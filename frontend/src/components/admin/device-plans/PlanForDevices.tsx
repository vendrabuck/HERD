import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { useDevicePlan } from "@/api/devicePlans";
import { PlanNotice } from "@/components/admin/device-plans/PlanText";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { CREATE_WITH_AI_PATH } from "@/lib/devicePlans";
import { loadState } from "@/lib/loadState";
import type { DevicePlan } from "@/types/devicePlan.types";

/** The form for devices on the template that the plan `id` creates, while devices can be drafted on it (AI-NEW-19). */
export function PlanForDevices({ id, children }: { id: string; children: (plan: DevicePlan) => ReactNode }) {
  const { query } = useDevicePlan(id, null);
  const state = loadState(useHeldFailure(query));
  const plan = state === "loaded" ? query.data : undefined;
  return (
    <div className="space-y-4">
      <ReadFailure what="the plan of the template" query={query} />
      {state === "loading" && <p className="text-sm text-gray-600">Loading the plan...</p>}
      {plan !== undefined && (canTakeDevices(plan) ? children(plan) : <NoDevices plan={plan} />)}
    </div>
  );
}

const canTakeDevices = (plan: DevicePlan) => plan.mine && plan.state === "open" && plan.new_template !== undefined;

function NoDevices({ plan }: { plan: DevicePlan }) {
  return (
    <PlanNotice tone="warning">
      {plan.new_template === undefined
        ? "This plan creates no template, so no devices are drafted on it."
        : "This plan was confirmed, or it is another person's, so no devices are drafted on it."}{" "}
      <Link to={`${CREATE_WITH_AI_PATH}?plan=${encodeURIComponent(plan.id)}`} className="font-medium underline hover:no-underline">
        Open the plan
      </Link>
    </PlanNotice>
  );
}
