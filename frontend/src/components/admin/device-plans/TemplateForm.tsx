import { useEffect, useRef } from "react";
import { Link } from "react-router-dom";
import { useDrivers } from "@/api/drivers";
import { useTemplates } from "@/api/templates";
import { EndNotice, MaskedLines, ModelTextBox } from "@/components/admin/device-plans/PlanText";
import { Note, Notes, StoredText } from "@/components/admin/device-plans/StoredText";
import { INPUT_CLASS, LABEL_CLASS, TemplateSections } from "@/components/admin/device-plans/TemplateFields";
import { Button } from "@/components/ui/Button";
import { Card, CardHeader } from "@/components/ui/Card";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import type { TemplateDrafting } from "@/hooks/useTemplateDraft";
import { cn } from "@/lib/cn";
import { isSendable, MARK_LABELS, PLAN_TEXT_MAX } from "@/lib/devicePlans";
import { EMPTY_LAB_DRIVERS_PATH } from "@/lib/firstRun";
import { isList, loadState } from "@/lib/loadState";
import { BREAK_ANYWHERE_CLASS, isolated } from "@/lib/operatorText";
import {
  HYPERVISOR_DRIVER,
  IDENTITY_LABELS,
  IDENTITY_PARTS,
  isStarted,
  keysOfDriver,
  marksOf,
  presetFields,
  templateRequest,
  whatIsOpen,
  type IdentityPart,
  type TemplateDraft,
} from "@/lib/templateDrafts";
import type { PlanTemplateRequest } from "@/types/devicePlan.types";

const PROPOSAL_SECRETS_TEXT =
  "Do not paste passwords, keys, or other secrets: this text goes to the AI model, and HERD cannot recognize every secret to hide it.";

/** A description the assistant turns into a structure. It is a help: the form below works without it. */
export function DescribeModel({
  template,
  isHere,
  isPlanning,
  aiOffReason,
}: {
  template: TemplateDrafting;
  /** Whether this form is on screen, asked when the answer comes. */
  isHere: () => boolean;
  isPlanning: boolean;
  aiOffReason: string | null;
}) {
  const { text, isProposing } = template;
  return (
    <Card>
      <CardHeader title="Describe the device model" />
      <div className="p-4 space-y-4">
        <ModelTextBox
          id="template-text"
          label="Device model"
          hint="Say what the device is and which fields every device of the model needs. The assistant proposes a structure, and you correct it below. You can also fill in the form yourself."
          warning={PROPOSAL_SECRETS_TEXT}
          value={text}
          onChange={template.setText}
          max={PLAN_TEXT_MAX}
          rows={6}
          disabled={isProposing}
        />
        {template.refusal && <EndNotice key={template.refusal}>{template.refusal}</EndNotice>}
        {aiOffReason && <p className="text-sm text-gray-600">{aiOffReason}</p>}
        <div className="flex items-center gap-3">
          <Button
            variant="outline"
            disabled={isProposing || isPlanning || aiOffReason !== null || !isSendable(text, PLAN_TEXT_MAX)}
            aria-busy={isProposing}
            onClick={() => void template.propose(isHere)}
          >
            {isProposing ? "Proposing..." : "Propose the fields"}
          </Button>
          <p role="status" className="text-sm text-gray-600">
            {isProposing
              ? "The AI model can take several minutes. Stay under Create with AI: HERD keeps no proposal, so one that comes after you left is lost."
              : isStarted(template.draft)
                ? "A proposal replaces the texts, sections, and fields of the form. The driver and Exclusive stay."
                : "A proposal is not stored, and nothing is created."}
          </p>
        </div>
      </div>
    </Card>
  );
}

/** What of the driver the form needs: the ones that can be picked, and whether the picked one is still among them. */
function useDeviceDrivers(driverId: string) {
  const query = useDrivers();
  const isLoaded = loadState(query, undefined, isList) === "loaded";
  const offered = (isLoaded ? (query.data ?? []) : []).filter((driver) => driver.connection_type !== HYPERVISOR_DRIVER);
  return { query, isLoaded, offered, isPicked: offered.some((driver) => driver.id === driverId) };
}

/** The whole template as the person gives it. Nothing is planned while a question is open (AI-PLAN-26, AI-PLAN-27). */
export function TemplateForm({
  template,
  onPlan,
  isPlanning,
  refusal,
}: {
  template: TemplateDrafting;
  onPlan: (request: PlanTemplateRequest) => void;
  isPlanning: boolean;
  refusal: string | null;
}) {
  const { draft, notes, change, takeFocus } = template;
  const drivers = useDeviceDrivers(draft.driverId);
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (takeFocus()) heading.current?.focus();
  }, [notes, takeFocus]);
  const open = whatIsOpen(draft, drivers.isPicked);
  const request = templateRequest(draft, drivers.isPicked);
  return (
    <section aria-labelledby="template-form" className="bg-white rounded-lg border border-gray-200 shadow-sm">
      <div className="px-4 py-3 border-b border-gray-200">
        <h3 id="template-form" ref={heading} tabIndex={-1} className="text-sm font-semibold text-gray-900 focus:outline-none">
          The new template
        </h3>
      </div>
      <fieldset disabled={isPlanning || template.isProposing} className="p-4 space-y-4 min-w-0">
        <legend className="sr-only">The new template</legend>
        {notes !== null && <WhatTheAssistantWrote notes={notes} />}
        <Identity draft={draft} onChange={change} />
        <DriverPicker draft={draft} drivers={drivers} onChange={change} />
        <label className="flex items-center gap-2 text-sm text-gray-700">
          <input
            type="checkbox"
            checked={draft.exclusive}
            onChange={(e) => change((before) => ({ ...before, exclusive: e.target.checked }))}
          />
          Exclusive (single reservation at a time)
        </label>
        <p className="text-sm text-gray-700">
          Say of each field whether it holds a password or another secret. HERD hides only those. Everyone who may see a device reads
          its other values, and every signed-in user can read the defaults and choices of a template.
        </p>
        <TemplateSections draft={draft} onChange={change} />
        {open.length > 0 && (
          <div className="text-sm text-gray-700">
            <p>Before the template can be planned:</p>
            <ul role="list" className="mt-1 list-disc pl-5">
              {open.map((each) => (
                <li key={each}>{each}</li>
              ))}
            </ul>
          </div>
        )}
        <PresetAnswers draft={draft} />
        {refusal && <EndNotice key={refusal}>{refusal}</EndNotice>}
        <div className="flex flex-wrap items-center gap-3">
          <Button disabled={request === null} aria-busy={isPlanning} onClick={() => request !== null && onPlan(request)}>
            {isPlanning ? "Checking..." : "Plan the template"}
          </Button>
          <Button variant="ghost" onClick={template.startOver}>
            Start over
          </Button>
          <p role="status" className="text-sm text-gray-600">
            {isPlanning ? "HERD checks the template against the inventory." : "Nothing is created until you confirm the plan."}
          </p>
        </div>
      </fieldset>
    </section>
  );
}

/** Which answers are not the person's own: the plan does not say it any more (AI-PLAN-27). */
function PresetAnswers({ draft }: { draft: TemplateDraft }) {
  const preset = presetFields(draft);
  if (preset.length === 0) return null;
  return (
    <p className={cn("text-sm text-gray-700", BREAK_ANYWHERE_CLASS)}>
      HERD answered &quot;Yes, a secret&quot; for {preset.length === 1 ? "this field" : `these ${preset.length} fields`}, and you did not
      change it:{" "}
      {preset.map((field, index) => (
        <span key={field.id}>
          {index > 0 && ", "}
          <StoredText>{field.label.trim() || field.key.trim()}</StoredText>
        </span>
      ))}
      .
    </p>
  );
}

function WhatTheAssistantWrote({ notes }: { notes: NonNullable<TemplateDrafting["notes"]> }) {
  return (
    <>
      <MaskedLines lines={notes.maskedLines} text={notes.text} of="the form" />
      {notes.explanation !== "" && (
        <div className="rounded-lg border border-gray-200 p-4">
          <p className="text-sm font-semibold text-gray-900">What the assistant wrote</p>
          <p className={cn("mt-1 text-sm text-gray-700 whitespace-pre-wrap", BREAK_ANYWHERE_CLASS)}>
            <bdi>{notes.explanation}</bdi>
          </p>
        </div>
      )}
    </>
  );
}

type Change = TemplateDrafting["change"];

function Identity({ draft, onChange }: { draft: TemplateDraft; onChange: Change }) {
  return (
    <>
      <div className="grid sm:grid-cols-2 gap-4">
        {IDENTITY_PARTS.map((part) => (
          <IdentityBox key={part} part={part} draft={draft} onChange={onChange} />
        ))}
      </div>
      <div>
        <label htmlFor="template-description" className={LABEL_CLASS}>
          Description (optional)
        </label>
        <textarea
          id="template-description"
          rows={2}
          value={draft.description}
          onChange={(e) => onChange((before) => ({ ...before, description: e.target.value }))}
          className={INPUT_CLASS}
        />
      </div>
    </>
  );
}

function IdentityBox({ part, draft, onChange }: { part: IdentityPart; draft: TemplateDraft; onChange: Change }) {
  return (
    <div>
      <label htmlFor={`template-${part}`} className={LABEL_CLASS}>
        {IDENTITY_LABELS[part]}
        {part === "part_number" && " (optional)"}
      </label>
      <input
        id={`template-${part}`}
        type="text"
        autoComplete="off"
        aria-describedby={`template-${part}-marks`}
        value={draft[part]}
        onChange={(e) => onChange((before) => ({ ...before, [part]: e.target.value }))}
        className={INPUT_CLASS}
      />
      <div id={`template-${part}-marks`}>
        <Notes>
          {marksOf(draft, part).map((mark) => (
            <Note key={mark} tone="look">
              {MARK_LABELS[mark]}
            </Note>
          ))}
        </Notes>
      </div>
    </div>
  );
}

/** The person picks the driver by its name. The assistant proposes none, since HERD runs it for every device of the template. */
function DriverPicker({
  draft,
  drivers: { query, isLoaded, offered, isPicked },
  onChange,
}: {
  draft: TemplateDraft;
  drivers: ReturnType<typeof useDeviceDrivers>;
  onChange: Change;
}) {
  return (
    <div>
      <label htmlFor="template-driver" className={LABEL_CLASS}>
        Driver
      </label>
      <select
        id="template-driver"
        value={isPicked ? draft.driverId : ""}
        aria-describedby="template-driver-hint"
        onChange={(e) => onChange((before) => ({ ...before, driverId: e.target.value }))}
        className={INPUT_CLASS}
      >
        <option value="">Select a driver...</option>
        <UnreadChoicesOption query={query} isValid={isList} />
        {offered.map((driver) => (
          <option key={driver.id} value={driver.id}>
            {isolated(driver.name)}
          </option>
        ))}
      </select>
      <div id="template-driver-hint" className="mt-1 space-y-1 text-xs text-gray-600">
        {isLoaded && offered.length === 0 ? (
          <p>
            No driver for a device yet. Upload one under{" "}
            <Link to={EMPTY_LAB_DRIVERS_PATH} className="text-blue-600 hover:underline">
              Drivers
            </Link>{" "}
            first.
          </p>
        ) : (
          <p>The program HERD runs for every device of this template. The assistant proposes none.</p>
        )}
        {isPicked && <DriverKeys draft={draft} />}
      </div>
      <ReadFailure what="the drivers" query={query} isValid={isList} className="mt-2" compact />
    </div>
  );
}

/** Nothing compares a template's fields with what its driver reads, so the page points at what other templates of it have. */
function DriverKeys({ draft }: { draft: TemplateDraft }) {
  const query = useTemplates("device");
  if (loadState(query, undefined, isList) !== "loaded") {
    return <ReadFailure what="the templates of this driver" query={query} isValid={isList} compact />;
  }
  const { templates, missing } = keysOfDriver(draft, query.data ?? []);
  if (missing.length === 0) return null;
  return (
    <p className={BREAK_ANYWHERE_CLASS}>
      {templates === 1 ? "A template" : `${templates} templates`} with this driver {templates === 1 ? "has" : "have"} fields that this
      one lacks:{" "}
      {missing.map((key, index) => (
        <span key={key}>
          {index > 0 && ", "}
          <StoredText>{key}</StoredText>
        </span>
      ))}
      . The driver may read them by these keys, and HERD does not check that.
    </p>
  );
}
