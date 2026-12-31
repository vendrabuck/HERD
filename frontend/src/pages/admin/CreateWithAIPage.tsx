import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useAIStatus } from "@/api/ai";
import { useDraftDevicePlan } from "@/api/devicePlans";
import { DraftPlanForm } from "@/components/admin/device-plans/DraftPlanForm";
import { LostPlans } from "@/components/admin/device-plans/LostAnswers";
import { PlanList } from "@/components/admin/device-plans/PlanList";
import type { HeldText } from "@/components/admin/device-plans/PlanReview";
import { PlanView } from "@/components/admin/device-plans/PlanView";
import { AIStatusFailure } from "@/components/ui/AIStatusFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { useLostAnswers } from "@/hooks/useLostAnswers";
import { useNewPlan } from "@/hooks/useNewPlan";
import { aiUnavailableReason } from "@/lib/aiUnavailable";
import { CREATE_WITH_AI_PATH, EMPTY_DRAFT } from "@/lib/devicePlans";
import { loadState } from "@/lib/loadState";
import type { AIStatusResponse } from "@/types/ai.types";
import type { DevicePlan } from "@/types/devicePlan.types";

/**
 * Administration, Create with AI (ADR 0020, issue #2592; AI-PLAN-18 to AI-PLAN-25): an
 * administrator describes devices, reads the stored plan, and confirms it once. The page
 * needs `admin_assistant` of the AI status; opened by its address while that is off, it
 * says so and asks nothing of the plans.
 */
export function CreateWithAIPage() {
  const status = useAIStatus();
  const state = loadState(useHeldFailure(status));
  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-8 space-y-4">
        <h2 className="text-lg font-semibold text-gray-900">Create with AI</h2>
        <AIStatusFailure query={status} />
        {state === "loading" && <p className="text-sm text-gray-600">Loading...</p>}
        {status.data?.admin_assistant === true && <DevicePlans status={status.data} />}
        {state === "loaded" && status.data?.admin_assistant !== true && (
          <p className="text-sm text-gray-600">
            The AI assistant for administrators is off. To turn it on, set AI_ADMIN_ASSISTANT_ENABLED to true for
            ai-orchestrator; docs/ENV_VARS.md describes it.
          </p>
        )}
      </div>
    </div>
  );
}

/** The description and the list of plans, or the one plan the address names. */
function DevicePlans({ status }: { status: AIStatusResponse }) {
  const [params, setParams] = useSearchParams();
  const planId = params.get("plan");
  const [draft, setDraft] = useState(EMPTY_DRAFT);
  const [heldText, setHeldText] = useState<HeldText | null>(null);
  const request = useDraftDevicePlan();
  const aiOffReason = status.enabled ? null : aiUnavailableReason(status, true);

  const openPlan = useCallback(
    (plan: DevicePlan, text: string | null) => {
      setHeldText(text === null ? null : { planId: plan.id, text });
      setParams({ plan: plan.id });
    },
    [setParams],
  );
  // A draft that ends while the person looks at a plan leaves that plan on screen.
  const planOnScreen = useRef(planId);
  useEffect(() => {
    planOnScreen.current = planId;
  }, [planId]);
  const lost = useLostAnswers(planId);
  const drafting = useNewPlan({
    kind: "draft",
    from: null,
    lost,
    onPlan: (plan) => openPlan(plan, draft.text),
    isHere: useCallback(() => planOnScreen.current === null, []),
  });

  if (planId !== null) {
    return (
      <>
        <Link to={CREATE_WITH_AI_PATH} className="inline-block text-sm text-blue-600 hover:underline">
          Back to all plans
        </Link>
        <PlanView key={planId} id={planId} heldText={heldText} onNewPlan={openPlan} aiOffReason={aiOffReason} lost={lost} />
      </>
    );
  }
  return (
    <>
      <p className="text-sm text-gray-600">
        Describe devices in your own words, or paste a list. The AI model turns the text into a plan, HERD checks it
        against the inventory, and you read every value before anything is created.
      </p>
      <DraftPlanForm
        draft={draft}
        onChange={setDraft}
        onDraft={() => void drafting.ask(() => request.request(draft))}
        isPending={drafting.isPending}
        refusal={drafting.refusal}
        aiOffReason={aiOffReason}
      />
      <LostPlans lost={lost.plans} reading={lost.reading} />
      <PlanList />
    </>
  );
}
