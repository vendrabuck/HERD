import { useState } from "react";
import { useDevicePlan } from "@/api/devicePlans";
import { PlanReview, type HeldText } from "@/components/admin/device-plans/PlanReview";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { isDevicePlan } from "@/lib/devicePlans";
import { loadState } from "@/lib/loadState";
import type { DevicePlan } from "@/types/devicePlan.types";

/** The plan the address names, as the service has it now. Mounted once for each plan. */
export function PlanView({
  id,
  heldText,
  onNewPlan,
  aiOffReason,
}: {
  id: string;
  heldText: HeldText | null;
  onNewPlan: (plan: DevicePlan, text: string | null) => void;
  aiOffReason: string | null;
}) {
  const [confirmLostAt, setConfirmLostAt] = useState<number | null>(null);
  const query = useDevicePlan(id, confirmLostAt);
  const state = loadState(useHeldFailure(query, isDevicePlan), undefined, isDevicePlan);
  return (
    <div className="space-y-4">
      <ReadFailure what="the plan" query={query} isValid={isDevicePlan} />
      {state === "loading" && <p className="text-sm text-gray-600">Loading the plan...</p>}
      {state === "loaded" && query.data && (
        <PlanReview
          plan={query.data}
          heldText={heldText}
          onNewPlan={onNewPlan}
          aiOffReason={aiOffReason}
          confirmLost={confirmLostAt !== null}
          onConfirmLost={(lost) => setConfirmLostAt(lost ? Date.now() : null)}
          onLookAgain={() => void query.refetch()}
          isReading={query.isFetching}
        />
      )}
    </div>
  );
}
