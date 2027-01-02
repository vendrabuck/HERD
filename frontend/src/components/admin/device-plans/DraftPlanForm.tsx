import type { ReactNode } from "react";
import { PlanBasis } from "@/components/admin/device-plans/PlanBasis";
import { EndNotice, ModelTextBox } from "@/components/admin/device-plans/PlanText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { usePlannableTemplates } from "@/hooks/usePlannableTemplates";
import { isSendable, PLAN_DEVICES_MAX, PLAN_TEXT_MAX } from "@/lib/devicePlans";
import type { DevicePlan, DraftDevicePlanRequest } from "@/types/devicePlan.types";
import { templateOfPlan, type DraftTemplate } from "@/lib/devicePlanTables";

/**
 * What a draft is made from: a text, or a table (`table`, in place of the text). The page keeps
 * what is typed, so it outlives a look at a plan. Nothing of it changes while a draft is out.
 * With `on` the devices go on the template that plan creates, and no stored one is picked.
 */
export function DraftPlanForm({
  on = null,
  draft,
  onChange,
  onDraft,
  isPending,
  refusal,
  aiOffReason,
  isTable,
  onKind,
  table,
}: {
  on?: DevicePlan | null;
  draft: DraftDevicePlanRequest;
  onChange: (draft: DraftDevicePlanRequest) => void;
  onDraft: () => void;
  isPending: boolean;
  refusal: string | null;
  /** Why no draft can be made while the AI provider is off, or null. */
  aiOffReason: string | null;
  isTable: boolean;
  onKind: (isTable: boolean) => void;
  /** The form of a table for the template picked. */
  table: (template: DraftTemplate | null) => ReactNode;
}) {
  const templates = usePlannableTemplates(draft.template_id);
  const picked: DraftTemplate | null = on === null ? templates.picked : templateOfPlan(on);
  const canDraft = picked !== null && isSendable(draft.text, PLAN_TEXT_MAX) && aiOffReason === null;

  return (
    <Card>
      <CardHeader title={isTable ? "Give a table of devices" : "Describe the devices"} />
      <div className="p-4 space-y-4">
        <fieldset className="flex flex-wrap gap-x-6 gap-y-2 text-sm text-gray-700">
          <legend className="sr-only">How you give the devices</legend>
          <Kind label="In your own words" isPicked={!isTable} disabled={isPending} onPick={() => onKind(false)} />
          <Kind label="As a table or a CSV file" isPicked={isTable} disabled={isPending} onPick={() => onKind(true)} />
        </fieldset>
        <PlanBasis on={on} templates={templates} draft={draft} onChange={onChange} disabled={isPending} />
        {isTable ? (
          table(picked)
        ) : (
          <>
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
          </>
        )}
      </div>
    </Card>
  );
}

function Kind({ label, isPicked, disabled, onPick }: { label: string; isPicked: boolean; disabled: boolean; onPick: () => void }) {
  return (
    <label className="flex items-center gap-2">
      <input type="radio" name="plan-kind" checked={isPicked} disabled={disabled} onChange={onPick} />
      {label}
    </label>
  );
}
