import { Link } from "react-router-dom";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import { EMPTY_LAB_TEMPLATES_PATH } from "@/lib/firstRun";
import type { usePlannableTemplates } from "@/hooks/usePlannableTemplates";
import { isList } from "@/lib/loadState";
import { CREATE_WITH_AI_PATH } from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import type { DevicePlan, DevicePlanTopologyType, DraftDevicePlanRequest } from "@/types/devicePlan.types";

const SELECT_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100";

/** What every draft needs, from a text or from a table: the template and the topology type. */
export function PlanBasis({
  on,
  templates,
  draft,
  onChange,
  disabled,
}: {
  /** The plan whose new template the devices go on, in place of a stored one. */
  on: DevicePlan | null;
  templates: ReturnType<typeof usePlannableTemplates>;
  draft: DraftDevicePlanRequest;
  onChange: (draft: DraftDevicePlanRequest) => void;
  disabled: boolean;
}) {
  return (
    <div className="grid sm:grid-cols-2 gap-4">
      {on === null ? <StoredTemplate templates={templates} draft={draft} onChange={onChange} disabled={disabled} /> : <PlannedTemplate plan={on} />}
      <div>
        <label htmlFor="plan-topology-type" className="block text-sm font-medium text-gray-700 mb-1">
          Topology type
        </label>
        <select
          id="plan-topology-type"
          value={draft.topology_type}
          disabled={disabled}
          onChange={(e) => onChange({ ...draft, topology_type: e.target.value as DevicePlanTopologyType })}
          className={SELECT_CLASS}
        >
          <option value="PHYSICAL">Physical</option>
          <option value="CLOUD">Cloud</option>
        </select>
      </div>
    </div>
  );
}

/** The template that `plan` creates: it is not picked here, and is changed by planning it again. */
function PlannedTemplate({ plan }: { plan: DevicePlan }) {
  return (
    <div className="text-sm">
      <p className="font-medium text-gray-700 mb-1">Template</p>
      <p className={`py-2 text-gray-900 ${BREAK_ANYWHERE_CLASS}`}>
        New template <bdi>{containedText(plan.template_name)}</bdi>
      </p>
      <p className="text-xs text-gray-600">Not created yet. The plan you draft here creates it with its devices.</p>
    </div>
  );
}

function StoredTemplate({
  templates: { query, isLoaded, offered, picked },
  draft,
  onChange,
  disabled,
}: Omit<Parameters<typeof PlanBasis>[0], "on">) {
  return (
    <div>
      <label htmlFor="plan-template" className="block text-sm font-medium text-gray-700 mb-1">
        Template
      </label>
      <select
        id="plan-template"
        value={picked?.id ?? ""}
        disabled={disabled}
        aria-describedby="plan-template-hint"
        onChange={(e) => onChange({ ...draft, template_id: e.target.value })}
        className={SELECT_CLASS}
      >
        <option value="">Select a template...</option>
        <UnreadChoicesOption query={query} isValid={isList} />
        {offered.map((template) => (
          <option key={template.id} value={template.id}>
            {isolated(template.name)}
          </option>
        ))}
      </select>
      <p id="plan-template-hint" className="mt-1 text-xs text-gray-600">
        {isLoaded && offered.length === 0 ? (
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
      <p className="mt-1 text-xs text-gray-600">
        No template for these devices?{" "}
        <Link to={`${CREATE_WITH_AI_PATH}?new=template`} className="text-blue-600 hover:underline">
          Plan a new template
        </Link>
      </p>
      <ReadFailure what="device templates" query={query} isValid={isList} className="mt-2" compact />
    </div>
  );
}
