import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useAIStatus } from "@/api/ai";
import { useDraftDevicePlan, useDraftDevicePlanFromTable, useDraftDevicesOnPlan, usePlanTemplate } from "@/api/devicePlans";
import { DraftPlanForm } from "@/components/admin/device-plans/DraftPlanForm";
import { LostPlans } from "@/components/admin/device-plans/LostAnswers";
import { PlanForDevices } from "@/components/admin/device-plans/PlanForDevices";
import { PlanList } from "@/components/admin/device-plans/PlanList";
import type { HeldText } from "@/components/admin/device-plans/PlanReview";
import { PlanView } from "@/components/admin/device-plans/PlanView";
import { TableForm } from "@/components/admin/device-plans/TableForm";
import { DescribeModel, TemplateForm } from "@/components/admin/device-plans/TemplateForm";
import { AIStatusFailure } from "@/components/ui/AIStatusFailure";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { useLostAnswers } from "@/hooks/useLostAnswers";
import { useNewPlan } from "@/hooks/useNewPlan";
import { useTableDraft } from "@/hooks/useTableDraft";
import { useTemplateDraft } from "@/hooks/useTemplateDraft";
import { aiUnavailableReason } from "@/lib/aiUnavailable";
import { CREATE_WITH_AI_PATH, EMPTY_DRAFT } from "@/lib/devicePlans";
import { tableFailureText } from "@/lib/devicePlanTables";
import { loadState } from "@/lib/loadState";
import type { AIStatusResponse } from "@/types/ai.types";
import type { DevicePlan, DevicePlanTableColumns } from "@/types/devicePlan.types";

/**
 * Administration, Create with AI (ADR 0020, issues #2592, #2608, and #2622; AI-PLAN-18 to
 * AI-PLAN-32, AI-TABLE-14 to AI-TABLE-20): an administrator describes devices or gives a table,
 * plans a new template for them where there is none, reads the stored plan, and confirms it
 * once. The page needs `admin_assistant` of the AI status; opened by its address while that is
 * off, it says so and asks nothing of the plans.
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

/** What the address asks for: one plan, devices for the new template of a plan, a new template, or the description and the list. */
type Screen = "list" | "new-template" | { planId: string } | { onPlanId: string };

function screenOf(params: URLSearchParams): Screen {
  const [planId, onPlanId] = [params.get("plan"), params.get("on")];
  if (planId !== null) return { planId };
  if (onPlanId !== null) return { onPlanId };
  return params.get("new") === "template" ? "new-template" : "list";
}

function DevicePlans({ status }: { status: AIStatusResponse }) {
  const [params, setParams] = useSearchParams();
  const screen = screenOf(params);
  const planId = typeof screen === "object" && "planId" in screen ? screen.planId : null;
  const onPlanId = typeof screen === "object" && "onPlanId" in screen ? screen.onPlanId : null;
  const [draft, setDraft] = useState(EMPTY_DRAFT);
  const [heldText, setHeldText] = useState<HeldText | null>(null);
  const [isTable, setIsTable] = useState(false);
  const table = useTableDraft();
  const template = useTemplateDraft();
  // The columns the last draft was made from: what it was refused for is told beside them alone.
  const [askedOf, setAskedOf] = useState<DevicePlanTableColumns | null>(null);
  // The plan whose template the last draft was for, or null: what it was refused for is told on that form alone.
  const [askedOn, setAskedOn] = useState<string | null>(null);
  // The form of a new template that was last sent, for the same reason.
  const [askedForm, setAskedForm] = useState<number | null>(null);
  const request = useDraftDevicePlan();
  const onPlanRequest = useDraftDevicesOnPlan();
  const tableRequest = useDraftDevicePlanFromTable();
  const templateRequest = usePlanTemplate();
  const aiOffReason = status.enabled ? null : aiUnavailableReason(status, true);

  const openPlan = useCallback(
    (plan: DevicePlan, text: string | null) => {
      setHeldText(text === null ? null : { planId: plan.id, text });
      setParams({ plan: plan.id });
    },
    [setParams],
  );
  // A request that ends while the person is on another screen than the one it was sent from leaves that one there.
  const here = params.toString();
  const screenNow = useRef(here);
  useEffect(() => {
    screenNow.current = here;
  }, [here]);
  const lost = useLostAnswers(planId);
  const isHere = useCallback(() => screenNow.current === here, [here]);
  const drafting = useNewPlan({ kind: "draft", from: onPlanId, lost, onPlan: (plan) => openPlan(plan, draft.text), isHere });
  const tableDrafting = useNewPlan({
    kind: "draft",
    from: onPlanId,
    lost,
    onPlan: (plan) => openPlan(plan, null),
    isHere,
    failureText: tableFailureText,
  });
  // Another template's form stands at the same address, so for a plan of a template being here is being on its form.
  const { formNumber } = template;
  const formNow = useRef(formNumber);
  useEffect(() => {
    formNow.current = formNumber;
  }, [formNumber]);
  const isFormHere = useCallback(() => isHere() && formNow.current === formNumber, [isHere, formNumber]);
  const templatePlanning = useNewPlan({ kind: "template", from: null, lost, onPlan: (plan) => openPlan(plan, null), isHere: isFormHere });
  const isPending = drafting.isPending || tableDrafting.isPending;
  // A confirm can be answered when the plan is no longer on screen, and another draft sent since.
  const isTableOut = useRef(false);
  useEffect(() => {
    isTableOut.current = tableDrafting.isPending;
  }, [tableDrafting.isPending]);
  const tableRefusal = askedOf !== null && askedOf === table.draft.columns ? tableDrafting.refusal : null;
  const { planMade, planWritten, reopen, templateChanged } = table;
  // The columns are read for one template. Before another one's form is drawn, what was read for the last is forgotten.
  const isForm = planId === null && screen !== "new-template";
  const formFor = onPlanId ?? draft.template_id;
  const tableFor = useRef(formFor);
  useLayoutEffect(() => {
    if (!isForm || isPending || tableFor.current === formFor) return;
    tableFor.current = formFor;
    templateChanged();
  }, [isForm, isPending, formFor, templateChanged]);
  const changeMapping = (plan: DevicePlan) => {
    reopen(plan);
    // A later draft can have been refused for another mapping of the same columns.
    setAskedOf(null);
    setIsTable(true);
    setDraft((before) => ({ ...before, topology_type: plan.topology_type ?? before.topology_type }));
    setParams(plan.new_template === undefined || plan.from_plan_id === null ? {} : { on: plan.from_plan_id });
  };
  const back = (
    <Link to={CREATE_WITH_AI_PATH} className="inline-block text-sm text-blue-600 hover:underline">
      Back to all plans
    </Link>
  );

  if (planId !== null) {
    return (
      <>
        {back}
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
          onChangeTemplate={(planned) => {
            template.reopen(planned);
            setParams({ new: "template" });
          }}
        />
      </>
    );
  }
  if (screen === "new-template") {
    return (
      <>
        {back}
        <p className="text-sm text-gray-600">
          Plan a new device template. HERD checks it against the inventory, and you read all of it before anything is created. One plan
          makes one template, and its devices can be added to the plan. Dynamic and port templates are made in the template editor.
        </p>
        <DescribeModel template={template} isHere={isHere} isPlanning={templatePlanning.isPending} aiOffReason={aiOffReason} />
        <TemplateForm
          template={template}
          onPlan={(given) => {
            const form = template.draft;
            setAskedForm(formNumber);
            void templatePlanning.ask(async () => {
              const plan = await templateRequest.request(given);
              template.keep(form);
              return plan;
            });
          }}
          isPlanning={templatePlanning.isPending}
          refusal={askedForm === formNumber ? templatePlanning.refusal : null}
        />
        <LostPlans lost={lost.plans} reading={lost.reading} />
      </>
    );
  }
  const form = (on: DevicePlan | null) => (
    <>
      <p className="text-sm text-gray-600">
        {isTable
          ? "Give a table of devices. HERD copies the values of its columns, checks the list against the inventory, and you read every value before anything is created."
          : "Describe devices in your own words, or paste a list. The AI model turns the text into a plan, HERD checks it against the inventory, and you read every value before anything is created."}
      </p>
      <DraftPlanForm
        on={on}
        draft={draft}
        onChange={setDraft}
        onDraft={() => {
          setAskedOn(onPlanId);
          const { text, topology_type } = draft;
          void drafting.ask(() => (on === null ? request.request(draft) : onPlanRequest.request({ id: on.id, body: { topology_type, text } })));
        }}
        isPending={isPending}
        refusal={askedOn === onPlanId ? drafting.refusal : null}
        aiOffReason={aiOffReason}
        isTable={isTable}
        onKind={setIsTable}
        table={(picked) => (
          <TableForm
            table={table}
            template={picked}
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
    </>
  );
  if (onPlanId !== null) {
    return (
      <>
        {back}
        <PlanForDevices key={onPlanId} id={onPlanId}>
          {form}
        </PlanForDevices>
      </>
    );
  }
  return (
    <>
      {form(null)}
      <PlanList />
    </>
  );
}
