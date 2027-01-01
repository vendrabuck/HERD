import { PlanBasis, usePlannableTemplates } from "@/components/admin/device-plans/PlanBasis";
import { EndNotice, ModelTextBox } from "@/components/admin/device-plans/PlanText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { isSendable, PLAN_DEVICES_MAX, PLAN_TEXT_MAX } from "@/lib/devicePlans";
import type { DraftDevicePlanRequest } from "@/types/devicePlan.types";

/** What a draft is made from. The page keeps what is typed, so it outlives a look at a plan. */
export function DraftPlanForm({
  draft,
  onChange,
  onDraft,
  isPending,
  refusal,
  aiOffReason,
}: {
  draft: DraftDevicePlanRequest;
  onChange: (draft: DraftDevicePlanRequest) => void;
  onDraft: () => void;
  isPending: boolean;
  refusal: string | null;
  /** Why no draft can be made while the AI provider is off, or null. */
  aiOffReason: string | null;
}) {
  const templates = usePlannableTemplates(draft.template_id);
  const canDraft = templates.picked !== null && isSendable(draft.text, PLAN_TEXT_MAX) && aiOffReason === null;

  return (
    <Card>
      <CardHeader title="Describe the devices" />
      <div className="p-4 space-y-4">
        <PlanBasis templates={templates} draft={draft} onChange={onChange} disabled={isPending} />
        <ModelTextBox
          id="plan-text"
          label="Devices"
          hint={`Describe or paste up to ${PLAN_DEVICES_MAX} devices: their names, and the values the template asks for.`}
          value={draft.text}
          onChange={(text) => onChange({ ...draft, text })}
          max={PLAN_TEXT_MAX}
          rows={8}
          disabled={isPending}
        />
        {refusal && <EndNotice>{refusal}</EndNotice>}
        {aiOffReason && <p className="text-sm text-gray-600">{aiOffReason}</p>}
        <div className="flex items-center gap-3">
          <Button onClick={onDraft} disabled={!canDraft || isPending} aria-busy={isPending}>
            {isPending ? "Drafting..." : "Draft plan"}
          </Button>
          <p role="status" className="text-sm text-gray-600">
            {isPending
              ? "The AI model can take several minutes. You can look at another page meanwhile; a plan that is made will be in the list below."
              : "Nothing is created until you confirm the plan."}
          </p>
        </div>
      </div>
    </Card>
  );
}
