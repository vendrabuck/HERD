import { useDevicePlan } from "@/api/devicePlans";
import { ReadAgainNote } from "@/components/admin/device-plans/LostAnswers";
import { EndNotice } from "@/components/admin/device-plans/PlanText";
import { PlanReview, type HeldTable, type HeldText } from "@/components/admin/device-plans/PlanReview";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import type { LostAnswers } from "@/hooks/useLostAnswers";
import { planGoneText, planInFlightSince } from "@/lib/devicePlans";
import { loadState } from "@/lib/loadState";
import type { DevicePlan, PlannedTemplate } from "@/types/devicePlan.types";

/** The plan the address names, as the service has it now. Mounted once for each plan. */
export function PlanView({
  id,
  heldText,
  onNewPlan,
  aiOffReason,
  lost,
  heldTable,
  onChangeTemplate,
}: {
  id: string;
  heldText: HeldText | null;
  onNewPlan: (plan: DevicePlan, text: string | null) => void;
  aiOffReason: string | null;
  lost: LostAnswers;
  heldTable: HeldTable;
  onChangeTemplate: (template: PlannedTemplate) => void;
}) {
  const confirmLostAt = lost.confirms.get(id) ?? null;
  const { query, isGone } = useDevicePlan(id, confirmLostAt);
  const state = loadState(useHeldFailure(query));
  // Read before, so it was there. One that never was is told in the service's words below.
  if (isGone && query.data !== undefined) return <EndNotice>{planGoneText(query.data)}</EndNotice>;
  return (
    <div className="space-y-4">
      <ReadFailure what="the plan" query={query} />
      {!isGone && planInFlightSince(query.data, confirmLostAt) !== null && <ReadAgainNote reading={query} />}
      {state === "loading" && <p className="text-sm text-gray-600">Loading the plan...</p>}
      {state === "loaded" && query.data && (
        <PlanReview
          plan={query.data}
          heldText={heldText}
          onNewPlan={onNewPlan}
          aiOffReason={aiOffReason}
          lost={lost}
          heldTable={heldTable}
          onChangeTemplate={onChangeTemplate}
          onLookAgain={() => void query.refetch()}
          isReading={query.isFetching}
        />
      )}
    </div>
  );
}
