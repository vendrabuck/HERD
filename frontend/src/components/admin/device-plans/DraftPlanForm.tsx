import { Link } from "react-router-dom";
import { useTemplates } from "@/api/templates";
import { ModelTextBox, PlanNotice } from "@/components/admin/device-plans/PlanText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import { canBePlanned, isSendable, PLAN_DEVICES_MAX, PLAN_TEXT_MAX } from "@/lib/devicePlans";
import { EMPTY_LAB_TEMPLATES_PATH } from "@/lib/firstRun";
import { isList, loadState } from "@/lib/loadState";
import { isolated } from "@/lib/operatorText";
import type { DevicePlanTopologyType, DraftDevicePlanRequest } from "@/types/devicePlan.types";

const SELECT_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100";

/** What a draft is made from. The page keeps what is typed, so it outlives a look at a plan. */
export function DraftPlanForm({
  draft,
  onChange,
  onDraft,
  isPending,
  failure,
  aiOffReason,
}: {
  draft: DraftDevicePlanRequest;
  onChange: (draft: DraftDevicePlanRequest) => void;
  onDraft: () => void;
  isPending: boolean;
  failure: string | null;
  /** Why no draft can be made while the AI provider is off, or null. */
  aiOffReason: string | null;
}) {
  const templatesQuery = useTemplates("device");
  const loaded = loadState(templatesQuery, undefined, isList) === "loaded";
  const templates = loaded ? (templatesQuery.data ?? []) : [];
  const offered = templates.filter(canBePlanned);
  // A template deleted since it was picked is picked no more.
  const picked = offered.some((template) => template.id === draft.template_id) ? draft.template_id : "";
  const canDraft = picked !== "" && isSendable(draft.text, PLAN_TEXT_MAX) && aiOffReason === null;

  return (
    <Card>
      <CardHeader title="Describe the devices" />
      <div className="p-4 space-y-4">
        <div className="grid sm:grid-cols-2 gap-4">
          <div>
            <label htmlFor="plan-template" className="block text-sm font-medium text-gray-700 mb-1">
              Template
            </label>
            <select
              id="plan-template"
              value={picked}
              disabled={isPending}
              aria-describedby="plan-template-hint"
              onChange={(e) => onChange({ ...draft, template_id: e.target.value })}
              className={SELECT_CLASS}
            >
              <option value="">Select a template...</option>
              <UnreadChoicesOption query={templatesQuery} isValid={isList} />
              {offered.map((template) => (
                <option key={template.id} value={template.id}>
                  {isolated(template.name)}
                </option>
              ))}
            </select>
            <p id="plan-template-hint" className="mt-1 text-xs text-gray-600">
              {loaded && offered.length === 0 ? (
                <>
                  No device template with a known vendor and model yet. Set one up under{" "}
                  <Link to={EMPTY_LAB_TEMPLATES_PATH} className="text-blue-600 hover:underline">
                    Templates
                  </Link>{" "}
                  first.
                </>
              ) : (
                "Device templates with a known vendor and model."
              )}
            </p>
            <ReadFailure what="device templates" query={templatesQuery} isValid={isList} className="mt-2" compact />
          </div>
          <div>
            <label htmlFor="plan-topology-type" className="block text-sm font-medium text-gray-700 mb-1">
              Topology type
            </label>
            <select
              id="plan-topology-type"
              value={draft.topology_type}
              disabled={isPending}
              onChange={(e) => onChange({ ...draft, topology_type: e.target.value as DevicePlanTopologyType })}
              className={SELECT_CLASS}
            >
              <option value="PHYSICAL">Physical</option>
              <option value="CLOUD">Cloud</option>
            </select>
          </div>
        </div>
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
        {failure && <PlanNotice tone="error">{failure}</PlanNotice>}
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
