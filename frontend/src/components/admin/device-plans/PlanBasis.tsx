import { Link } from "react-router-dom";
import { useTemplates } from "@/api/templates";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import { canBePlanned } from "@/lib/devicePlans";
import { EMPTY_LAB_TEMPLATES_PATH } from "@/lib/firstRun";
import { isList, loadState } from "@/lib/loadState";
import { isolated } from "@/lib/operatorText";
import type { DevicePlanTopologyType, DraftDevicePlanRequest } from "@/types/devicePlan.types";

const SELECT_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100";

/** The templates a plan can be made of, and the one picked; one deleted since it was picked is picked no more. */
export function usePlannableTemplates(templateId: string) {
  const query = useTemplates("device");
  const isLoaded = loadState(query, undefined, isList) === "loaded";
  const offered = (isLoaded ? (query.data ?? []) : []).filter(canBePlanned);
  return { query, isLoaded, offered, picked: offered.find((template) => template.id === templateId) ?? null };
}

/** What every draft needs, from a text or from a table: the template and the topology type. */
export function PlanBasis({
  templates: { query, isLoaded, offered, picked },
  draft,
  onChange,
  disabled,
}: {
  templates: ReturnType<typeof usePlannableTemplates>;
  draft: DraftDevicePlanRequest;
  onChange: (draft: DraftDevicePlanRequest) => void;
  disabled: boolean;
}) {
  return (
    <div className="grid sm:grid-cols-2 gap-4">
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
        <ReadFailure what="device templates" query={query} isValid={isList} className="mt-2" compact />
      </div>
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
