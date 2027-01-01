import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useAIStatus } from "@/api/ai";
import { useDraftDevicePlan, useDraftDevicePlanFromTable } from "@/api/devicePlans";
import { DraftPlanForm } from "@/components/admin/device-plans/DraftPlanForm";
import { LostPlans } from "@/components/admin/device-plans/LostAnswers";
import { PlanList } from "@/components/admin/device-plans/PlanList";
import type { HeldText } from "@/components/admin/device-plans/PlanReview";
import { PlanView } from "@/components/admin/device-plans/PlanView";
import { TableForm } from "@/components/admin/device-plans/TableForm";
import { AIStatusFailure } from "@/components/ui/AIStatusFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { useLostAnswers } from "@/hooks/useLostAnswers";
import { useNewPlan } from "@/hooks/useNewPlan";
import { useTableDraft } from "@/hooks/useTableDraft";
import { aiUnavailableReason } from "@/lib/aiUnavailable";
import { CREATE_WITH_AI_PATH, EMPTY_DRAFT } from "@/lib/devicePlans";
import { tableFailureText } from "@/lib/devicePlanTables";
import { loadState } from "@/lib/loadState";
import type { AIStatusResponse } from "@/types/ai.types";
import type { DevicePlan, DevicePlanTableColumns } from "@/types/devicePlan.types";

/**
 * Administration, Create with AI (ADR 0020, issue #2592; AI-PLAN-18 to AI-PLAN-25,
 * AI-TABLE-14 to AI-TABLE-20): an administrator describes devices or gives a table, reads the stored plan, and confirms it once. The page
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
  const [isTable, setIsTable] = useState(false);
  const table = useTableDraft();
  // The columns the last draft was made from: what it was refused for is told beside them alone.
  const [askedOf, setAskedOf] = useState<DevicePlanTableColumns | null>(null);
  const request = useDraftDevicePlan();
  const tableRequest = useDraftDevicePlanFromTable();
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
  const isHere = useCallback(() => planOnScreen.current === null, []);
  const drafting = useNewPlan({ kind: "draft", from: null, lost, onPlan: (plan) => openPlan(plan, draft.text), isHere });
  const tableDrafting = useNewPlan({
    kind: "draft",
    from: null,
    lost,
    onPlan: (plan) => openPlan(plan, null),
    isHere,
    failureText: tableFailureText,
  });
  const isPending = drafting.isPending || tableDrafting.isPending;
  // A confirm can be answered when the plan is no longer on screen, and another draft sent since.
  const isTableOut = useRef(false);
  useEffect(() => {
    isTableOut.current = tableDrafting.isPending;
  }, [tableDrafting.isPending]);
  const tableRefusal = askedOf !== null && askedOf === table.draft.columns ? tableDrafting.refusal : null;
  const { planMade, planWritten, reopen } = table;
  const changeMapping = (plan: DevicePlan) => {
    reopen(plan);
    // A later draft can have been refused for another mapping of the same columns.
    setAskedOf(null);
    setIsTable(true);
    setDraft((before) => ({ ...before, topology_type: plan.topology_type }));
    setParams({});
  };

  if (planId !== null) {
    return (
      <>
        <Link to={CREATE_WITH_AI_PATH} className="inline-block text-sm text-blue-600 hover:underline">
          Back to all plans
        </Link>
        <PlanView
          key={planId}
          id={planId}
          heldText={heldText}
          onNewPlan={openPlan}
          aiOffReason={aiOffReason}
          lost={lost}
          heldTable={{
            isOf: table.draft.plans.has(planId),
            isBusy: isPending,
            onChange: changeMapping,
            onWritten: () => planWritten(planId, isTableOut.current),
          }}
        />
      </>
    );
  }
  return (
    <>
      <p className="text-sm text-gray-600">
        {isTable
          ? "Give a table of devices. HERD copies the values of its columns, checks the list against the inventory, and you read every value before anything is created."
          : "Describe devices in your own words, or paste a list. The AI model turns the text into a plan, HERD checks it against the inventory, and you read every value before anything is created."}
      </p>
      <DraftPlanForm
        draft={draft}
        onChange={(changed) => {
          if (changed.template_id !== draft.template_id) table.templateChanged();
          setDraft(changed);
        }}
        onDraft={() => void drafting.ask(() => request.request(draft))}
        isPending={isPending}
        refusal={drafting.refusal}
        aiOffReason={aiOffReason}
        isTable={isTable}
        onKind={setIsTable}
        table={(template) => (
          <TableForm
            table={table}
            template={template}
            topologyType={draft.topology_type}
            onDraft={(asked) => {
              setAskedOf(table.draft.columns);
              void tableDrafting.ask(async () => {
                const plan = await tableRequest.request(asked);
                planMade(plan.id);
                return plan;
              });
            }}
            isPending={isPending}
            refusal={tableRefusal}
            aiOffReason={aiOffReason}
          />
        )}
      />
      <LostPlans lost={lost.plans} reading={lost.reading} />
      <PlanList />
    </>
  );
}
