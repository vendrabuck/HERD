import type { PlannedTemplate, ProposedTemplate } from "@/types/devicePlan.types";
import { DRIVER } from "./devicePlans";

/** Templates of every kind of field and many names, the same ones each run, for what has to hold of each. */

/** A small generator of its own: `Math.random` would make another table each time. */
export function numbers(seed: number) {
  let state = seed;
  return (below: number) => {
    state = (Math.imul(state, 1103515245) + 12345) & 0x7fffffff;
    return state % below;
  };
}

const KINDS = ["string", "number", "boolean", "dropdown", "password"] as const;
const LABELS = ["IP address", "Password", "SNMP community", "Site code", "<b>Token</b>", "missing", "Yes", "constructor", " API key", "ключ", "No default"];
const TEXTS = ["Arista", "7280SR3", "<script>alert(1)</script>", "not set", "Created", "a  b"];

export function generatedProposal(seed: number): ProposedTemplate {
  const next = numbers(seed * 7919 + 1);
  const textOrNull = () => (next(4) === 0 ? null : TEXTS[next(TEXTS.length)]);
  let made = 0;
  return {
    name: textOrNull(),
    vendor: textOrNull(),
    model: textOrNull(),
    part_number: textOrNull(),
    description: textOrNull(),
    marks: { name: next(2) ? ["not_in_text"] : [], vendor: [], model: next(2) ? ["outer_space", "hidden_characters"] : [], part_number: [] },
    sections: Array.from({ length: 1 + next(3) }, (_each, section) => ({
      name: `Section ${section}`,
      fields: Array.from({ length: 1 + next(4) }, () => {
        const type = KINDS[next(KINDS.length)];
        const label = LABELS[next(LABELS.length)];
        return {
          key: `field_${made++}`,
          label,
          type,
          required: next(2) === 0,
          options: type === "dropdown" ? [{ value: "10G", marks: [] }, { value: "a, b", marks: ["not_in_text" as const] }] : null,
          secret: type === "password" || /pass|token|key|community/i.test(label) ? (true as const) : null,
        };
      }),
    })),
    explanation: "",
    masked_lines: [],
  };
}

/** A template as the service plans it, of any of the same parts. */
export function generatedTemplate(seed: number): PlannedTemplate {
  const next = numbers(seed * 104729 + 3);
  const proposed = generatedProposal(seed);
  const defaultOf = { string: "root", number: 22.5, boolean: false, dropdown: "a, b", password: null };
  return {
    name: proposed.name ?? "A template",
    vendor: proposed.vendor ?? "Acme",
    model: proposed.model ?? "X1",
    part_number: proposed.part_number,
    description: proposed.description,
    driver_id: DRIVER,
    driver_name: "eos-ssh",
    exclusive: next(2) === 0,
    sections: proposed.sections.map(({ name, fields }) => ({
      name,
      fields: fields.map(({ key, label, type, required }) => ({
        key,
        label,
        type,
        required,
        default: next(2) === 0 ? null : defaultOf[type],
        options: type === "dropdown" ? ["10G", "a, b"] : null,
        warning: type !== "password" && type !== "boolean" && next(3) === 0 ? "Everyone who may see the device will read this value." : null,
      })),
    })),
    result: null,
    reason: null,
    template_id: null,
  };
}
