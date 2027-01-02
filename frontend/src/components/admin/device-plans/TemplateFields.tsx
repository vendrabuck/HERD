import { useRef, useState } from "react";
import { flushSync } from "react-dom";
import { Note, Notes, StoredText } from "@/components/admin/device-plans/StoredText";
import { Button } from "@/components/ui/Button";
import { MARK_LABELS } from "@/lib/devicePlans";
import { containedText } from "@/lib/operatorText";
import {
  choicesOf,
  fieldFaults,
  hasValueBoxes,
  hintOf,
  isAsked,
  isAssistants,
  KIND_LABELS,
  markedChoices,
  withAnswer,
  withField,
  withKind,
  withNewField,
  withNewSection,
  withoutField,
  withoutSection,
  withSection,
  type FieldDraft,
  type FieldKind,
  type SectionDraft,
  type TemplateDraft,
} from "@/lib/templateDrafts";

export const INPUT_CLASS =
  "w-full border border-gray-300 rounded-lg px-3 py-2 text-sm bg-white focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:bg-gray-100";
export const LABEL_CLASS = "block text-sm font-medium text-gray-700 mb-1";

const HINT_TEXT = {
  kind: "The assistant proposed this field as a password.",
  name: "The name of this field is one that passwords often have.",
};

const PRESET_TEXT = "HERD set this answer; change it if it is wrong.";

type Change = (change: (draft: TemplateDraft) => TemplateDraft) => void;

/** The sections of a new template and their fields, each with the question only the person answers (AI-PLAN-27). */
export function TemplateSections({ draft, onChange }: { draft: TemplateDraft; onChange: Change }) {
  // What the person just added takes the focus; what a proposal brings does not.
  const [added, setAdded] = useState<number | null>(null);
  const addSection = useRef<HTMLButtonElement>(null);
  return (
    <div className="space-y-4">
      {draft.sections.map((section, index) => (
        <Section
          key={section.id}
          section={section}
          number={index + 1}
          added={added}
          onChange={onChange}
          onAddField={() => {
            setAdded(draft.nextId);
            onChange((before) => withNewField(before, section.id));
          }}
          onRemove={() => {
            flushSync(() => onChange((before) => withoutSection(before, section.id)));
            addSection.current?.focus();
          }}
        />
      ))}
      <Button
        ref={addSection}
        variant="outline"
        onClick={() => {
          setAdded(draft.nextId);
          onChange(withNewSection);
        }}
      >
        Add a section
      </Button>
    </div>
  );
}

function Section({
  section,
  number,
  added,
  onChange,
  onAddField,
  onRemove,
}: {
  section: SectionDraft;
  number: number;
  added: number | null;
  onChange: Change;
  onAddField: () => void;
  onRemove: () => void;
}) {
  const addField = useRef<HTMLButtonElement>(null);
  return (
    <fieldset className="rounded-lg border border-gray-200 p-4 space-y-4 min-w-0">
      <legend className="px-1 text-sm font-semibold text-gray-900">Section {number}</legend>
      <div className="flex flex-wrap items-end gap-3">
        <div className="grow max-w-md">
          <label htmlFor={`section-${section.id}-name`} className={LABEL_CLASS}>
            Name of section {number}
          </label>
          <input
            id={`section-${section.id}-name`}
            type="text"
            autoComplete="off"
            autoFocus={section.id === added}
            value={section.name}
            onChange={(e) => onChange((before) => withSection(before, section.id, (each) => ({ ...each, name: e.target.value })))}
            className={INPUT_CLASS}
          />
        </div>
        <Button variant="ghost" size="sm" onClick={onRemove}>
          Remove section {number}
        </Button>
      </div>
      {section.fields.map((field, index) => (
        <Field
          key={field.id}
          field={field}
          name={`${number}.${index + 1}`}
          isAdded={field.id === added}
          onChange={(change) => onChange((before) => withField(before, field.id, change))}
          onRemove={() => {
            flushSync(() => onChange((before) => withoutField(before, field.id)));
            addField.current?.focus();
          }}
        />
      ))}
      <Button ref={addField} variant="outline" size="sm" onClick={onAddField}>
        Add a field to section {number}
      </Button>
    </fieldset>
  );
}

function Field({
  field,
  name,
  isAdded,
  onChange,
  onRemove,
}: {
  field: FieldDraft;
  /** Section and place, which tell two fields of one label apart. */
  name: string;
  isAdded: boolean;
  onChange: (change: (field: FieldDraft) => FieldDraft) => void;
  onRemove: () => void;
}) {
  const id = `field-${field.id}`;
  const faults = fieldFaults(field);
  return (
    <fieldset className="border-t border-gray-200 pt-4 space-y-3 min-w-0">
      <legend className="sr-only">Field {name}</legend>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-sm text-gray-900">
          Field {name}
          {isAssistants(field) && <span className="text-xs text-gray-600"> Key, label, and kind are the assistant&apos;s words.</span>}
        </p>
        <Button variant="ghost" size="sm" onClick={onRemove}>
          Remove field {name}
        </Button>
      </div>
      <div className="grid sm:grid-cols-2 lg:grid-cols-4 gap-4">
        <div>
          <label htmlFor={`${id}-label`} className={LABEL_CLASS}>
            Label
          </label>
          <input
            id={`${id}-label`}
            type="text"
            autoComplete="off"
            autoFocus={isAdded}
            value={field.label}
            onChange={(e) => onChange((before) => ({ ...before, label: e.target.value }))}
            className={INPUT_CLASS}
          />
        </div>
        <div>
          <label htmlFor={`${id}-key`} className={LABEL_CLASS}>
            Key
          </label>
          <input
            id={`${id}-key`}
            type="text"
            autoComplete="off"
            spellCheck={false}
            value={field.key}
            onChange={(e) => onChange((before) => ({ ...before, key: e.target.value }))}
            className={`${INPUT_CLASS} font-mono`}
          />
        </div>
        <div>
          <label htmlFor={`${id}-kind`} className={LABEL_CLASS}>
            Kind
          </label>
          <select
            id={`${id}-kind`}
            value={field.type}
            onChange={(e) => onChange((before) => withKind(before, e.target.value as FieldKind))}
            className={INPUT_CLASS}
          >
            {Object.entries(KIND_LABELS).map(([kind, label]) => (
              <option key={kind} value={kind}>
                {label}
              </option>
            ))}
          </select>
        </div>
        <label className="flex items-center gap-2 text-sm text-gray-700 sm:pt-7">
          <input
            type="checkbox"
            checked={field.required}
            onChange={(e) => onChange((before) => ({ ...before, required: e.target.checked }))}
          />
          Required
        </label>
      </div>
      {isAsked(field) && <SecretQuestion field={field} id={id} onChange={onChange} />}
      {hasValueBoxes(field) && <ValueBoxes field={field} id={id} onChange={onChange} />}
      {faults.length > 0 && (
        <ul role="list" aria-label={`Open in field ${name}`} className="text-sm text-amber-800">
          {faults.map((fault) => (
            <li key={fault}>{fault}</li>
          ))}
        </ul>
      )}
    </fieldset>
  );
}

/** A "yes" that the page set beforehand says so, and why; a "no" is the person's alone (AI-PLAN-27). */
function SecretQuestion({ field, id, onChange }: { field: FieldDraft; id: string; onChange: (change: (field: FieldDraft) => FieldDraft) => void }) {
  const hint = hintOf(field);
  const named = field.label.trim() || field.key.trim();
  return (
    <fieldset aria-describedby={`${id}-secret-notes`} className="min-w-0">
      <legend className="text-sm font-medium text-gray-700">
        Does {named === "" ? "this field" : <bdi>{containedText(named)}</bdi>} hold a password or another secret?
      </legend>
      <div className="mt-1 flex gap-6 text-sm text-gray-700">
        {([true, false] as const).map((answer) => (
          <label key={String(answer)} className="flex items-center gap-2 py-1">
            <input
              type="radio"
              name={`${id}-secret`}
              checked={field.secret === answer}
              onChange={() => onChange((before) => withAnswer(before, answer))}
            />
            {answer ? "Yes" : "No"}
          </label>
        ))}
      </div>
      <div id={`${id}-secret-notes`} className="text-xs text-gray-600">
        {(field.isPreset || hint !== null) && (
          <Notes>
            <Note tone="look">
              {[...(field.isPreset ? [PRESET_TEXT] : []), ...(hint === null ? [] : [HINT_TEXT[hint]])].join(" ")}
            </Note>
          </Notes>
        )}
        {field.secret === true && (
          <p className="mt-1">
            Stored as a password field, with no default.{" "}
            {field.required
              ? "You type it in the review of the devices."
              : "As it is not required, a plan leaves it empty, and you set it on the device later."}
          </p>
        )}
      </div>
    </fieldset>
  );
}

/** The choices and the default of a field that holds no secret. The assistant proposes no default. */
function ValueBoxes({ field, id, onChange }: { field: FieldDraft; id: string; onChange: (change: (field: FieldDraft) => FieldDraft) => void }) {
  const setDefault = (defaultText: string) => onChange((before) => ({ ...before, defaultText }));
  const marked = markedChoices(field);
  return (
    <div className="grid sm:grid-cols-2 gap-4">
      {field.type === "dropdown" && (
        <div>
          <label htmlFor={`${id}-choices`} className={LABEL_CLASS}>
            Choices, one on each line
          </label>
          <textarea
            id={`${id}-choices`}
            rows={3}
            spellCheck={false}
            autoComplete="off"
            value={field.choices}
            onChange={(e) => onChange((before) => ({ ...before, choices: e.target.value }))}
            className={INPUT_CLASS}
          />
          <Notes>
            {marked.map(({ choice, marks }, index) => (
              <Note key={index} tone="look">
                <StoredText>{choice}</StoredText> {marks.map((mark) => MARK_LABELS[mark]).join(", ")}
              </Note>
            ))}
          </Notes>
        </div>
      )}
      <div>
        <label htmlFor={`${id}-default`} className={LABEL_CLASS}>
          Default
        </label>
        {field.type === "boolean" || field.type === "dropdown" ? (
          <select
            id={`${id}-default`}
            value={field.type === "dropdown" && !choicesOf(field).includes(field.defaultText) ? "" : field.defaultText}
            onChange={(e) => setDefault(e.target.value)}
            className={INPUT_CLASS}
          >
            <option value="">No default</option>
            {(field.type === "boolean"
              ? [["true", "Yes"], ["false", "No"]]
              : [...new Set(choicesOf(field))].map((choice) => [choice, choice])
            ).map(([value, label]) => (
              <option key={value} value={value}>
                {label}
              </option>
            ))}
          </select>
        ) : (
          <input
            id={`${id}-default`}
            type="text"
            inputMode={field.type === "number" ? "decimal" : undefined}
            placeholder="No default"
            autoComplete="off"
            value={field.defaultText}
            onChange={(e) => setDefault(e.target.value)}
            className={INPUT_CLASS}
          />
        )}
      </div>
    </div>
  );
}
