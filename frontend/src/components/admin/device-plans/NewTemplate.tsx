import { Fragment, type ReactNode } from "react";
import { Link } from "react-router-dom";
import { Note, Notes, StoredText } from "@/components/admin/device-plans/StoredText";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { cn } from "@/lib/cn";
import { CREATE_WITH_AI_PATH, isPasswordField, PAGE_WORDS, TEMPLATE_OUTCOME_LABELS } from "@/lib/devicePlans";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { KIND_LABELS } from "@/lib/templateDrafts";
import type { DevicePlan, PlannedTemplate, PlannedTemplateField, PlannedTemplateSection } from "@/types/devicePlan.types";

/**
 * The template a plan creates, above its devices since it is written first: every part of it as
 * it will be stored, the driver by its name, and for each field the person's answer. Under its
 * title what became of it, in the service's own words (AI-PLAN-29, AI-PLAN-31).
 */
export function NewTemplate({ plan, template }: { plan: DevicePlan; template: PlannedTemplate }) {
  return (
    <Card className="overflow-visible">
      <CardHeader title="New template" action={<TemplateBadge plan={plan} template={template} />} />
      {template.reason !== null && (
        <p className={cn("px-4 py-3 border-b border-gray-200 text-sm text-gray-900", BREAK_ANYWHERE_CLASS)}>
          <bdi>{containedText(template.reason)}</bdi>
        </p>
      )}
      {plan.state === "open" && (
        <p className="px-4 py-3 border-b border-gray-200 text-sm text-gray-700">
          Read every part: this is what HERD stores. HERD does not check whether the driver finds the fields it reads, and plans no
          default for a password field. An icon and a health-poll interval are set in the template editor afterwards.
        </p>
      )}
      <dl className="px-4 py-3 grid sm:grid-cols-2 lg:grid-cols-3 gap-x-6 gap-y-3 text-sm">
        <Part label="Name">{template.name}</Part>
        <Part label="Vendor">{template.vendor}</Part>
        <Part label="Model">{template.model}</Part>
        <Part label="Part number">{template.part_number}</Part>
        <Part label="Driver">{template.driver_name}</Part>
        <div>
          <dt className="text-gray-600">Exclusive</dt>
          <dd className="text-gray-900">{template.exclusive ? "Yes: one reservation at a time" : "No: reservations can share a device"}</dd>
        </div>
        <div className="sm:col-span-2 lg:col-span-3">
          <dt className="text-gray-600">Description</dt>
          <dd>
            <Stored text={template.description} />
          </dd>
        </div>
      </dl>
      {template.sections.map((section, index) => (
        <Section key={index} section={section} number={index + 1} />
      ))}
    </Card>
  );
}

function TemplateBadge({ plan, template }: { plan: DevicePlan; template: PlannedTemplate }) {
  if (template.result !== null) {
    return <StatusBadge status={`PLAN_ROW_${template.result}`} label={TEMPLATE_OUTCOME_LABELS[template.result]} />;
  }
  return <StatusBadge status="PLAN_ROW_waiting" label={plan.state === "confirmed" ? PAGE_WORDS.beingCreated : PAGE_WORDS.accepted} />;
}

function Stored({ text }: { text: string | null }) {
  return text === null ? <span className="text-gray-600">{PAGE_WORDS.notSet}</span> : <StoredText>{text}</StoredText>;
}

function Part({ label, children }: { label: string; children: string | null }) {
  return (
    <div>
      <dt className="text-gray-600">{label}</dt>
      <dd>
        <Stored text={children} />
      </dd>
    </div>
  );
}

const HEADINGS = ["Label", "Key", "Kind", "Required", "Secret", "Default"] as const;

/** One section, as a table that is never wider than the page: its texts wrap. */
function Section({ section, number }: { section: PlannedTemplateSection; number: number }) {
  return (
    <section aria-labelledby={`new-template-section-${number}`} className="border-t border-gray-200">
      <h4 id={`new-template-section-${number}`} className="px-4 py-3 text-sm text-gray-700">
        Section {number}: <StoredText>{section.name}</StoredText>
      </h4>
      {section.fields.length === 0 ? (
        <p className="px-4 pb-3 text-sm text-gray-600">This section has no field.</p>
      ) : (
        <table aria-labelledby={`new-template-section-${number}`} className="w-full table-fixed text-sm text-left">
          <thead className="bg-gray-50 text-gray-600 text-xs uppercase">
            <tr>
              {HEADINGS.map((heading) => (
                <th key={heading} scope="col" className={cn("px-4 py-3", heading === "Required" && "w-28")}>
                  {heading}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-gray-200">
            {section.fields.map((field, index) => (
              <FieldLine key={index} field={field} />
            ))}
          </tbody>
        </table>
      )}
    </section>
  );
}

function FieldLine({ field }: { field: PlannedTemplateField }) {
  const isSecret = isPasswordField(field);
  return (
    <tr className="align-top">
      <th scope="row" className="px-4 py-3 font-medium">
        <StoredText>{field.label}</StoredText>
      </th>
      <td className="px-4 py-3">
        <StoredText>{field.key}</StoredText>
      </td>
      <td className="px-4 py-3 text-gray-700">
        {KIND_LABELS[field.type]}
        {field.options !== null && (
          <ul role="list" aria-label="Choices" className="mt-1 space-y-1">
            {field.options.map((option, index) => (
              <li key={index}>
                <StoredText>{option}</StoredText>
              </li>
            ))}
          </ul>
        )}
      </td>
      <td className="px-4 py-3 text-gray-700">{field.required ? PAGE_WORDS.yes : PAGE_WORDS.no}</td>
      <td className="px-4 py-3 text-gray-700">
        {isSecret ? PAGE_WORDS.yes : field.type === "boolean" ? PAGE_WORDS.notAsked : PAGE_WORDS.no}
        {field.warning !== null && (
          <Notes>
            <Note tone="look">{field.warning}</Note>
          </Notes>
        )}
      </td>
      <td className="px-4 py-3 text-gray-700">
        <FieldDefault field={field} />
      </td>
    </tr>
  );
}

function FieldDefault({ field }: { field: PlannedTemplateField }): ReactNode {
  if (field.default === null) return <span className="text-gray-600">{PAGE_WORDS.notSet}</span>;
  return <StoredText>{String(field.default)}</StoredText>;
}

/**
 * What a person can do with an open plan that creates a template beside confirming it: draft
 * its devices, or go back to the form. `devicesOn` is the plan of the template alone that other
 * devices are drafted on, or null where the page does not know one that is still open.
 */
export function TemplateSteps({
  plan,
  devicesOn,
  isBusy,
  onChange,
}: {
  plan: DevicePlan;
  devicesOn: string | null;
  isBusy: boolean;
  onChange: () => void;
}) {
  const isAlone = plan.devices === 0;
  return (
    <Card>
      <CardHeader title={isAlone ? "Add devices, or change the template" : "Other devices, or another template"} />
      <div className="p-4 space-y-3 text-sm text-gray-700">
        {isAlone && (
          <p>
            You can create the template alone, or draft its devices first: then one confirm creates the template and the devices on it.
          </p>
        )}
        {!isAlone && devicesOn !== null && <p>Draft another list on the same template, from a text or from a table.</p>}
        <p>
          Changing the template makes another plan, which has no devices until you draft them again. This plan stays in the list, not
          confirmed.
        </p>
        <div className="flex flex-wrap items-center gap-3">
          {devicesOn !== null && (
            <Link
              to={`${CREATE_WITH_AI_PATH}?on=${encodeURIComponent(devicesOn)}`}
              className="text-sm font-medium px-3.5 py-2 rounded-lg bg-white text-gray-700 border border-gray-300 hover:bg-gray-50 transition-colors focus:outline-none focus:ring-2 focus:ring-blue-500"
            >
              {isAlone ? "Add devices" : "Draft other devices"}
            </Link>
          )}
          <Button variant="outline" disabled={isBusy} onClick={onChange}>
            Change the template
          </Button>
        </div>
      </div>
    </Card>
  );
}

/** Beside the button of a plan that creates a template: the order of the writes, and who sees the result. */
export function WriteOrder({ plan }: { plan: DevicePlan }) {
  const hasDevices = plan.devices > 0;
  return (
    <p className="text-sm text-gray-600">
      {hasDevices ? (
        <Fragment>
          HERD creates the template first and the devices only when it has found the template stored as you read it here. Nothing is
          rolled back. Each new device joins the device group No Pool, so only administrators and people with access to that group
          see it until you put it in another group on the Device Groups page.
        </Fragment>
      ) : (
        "The plan creates this template and no device."
      )}
    </p>
  );
}
