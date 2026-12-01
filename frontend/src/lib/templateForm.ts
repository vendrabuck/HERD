import type { DeviceTemplate, SectionDefinition } from "@/types/template.types";

export type TemplateType = "device" | "port" | "dynamic";

/** Every value the device template editor's form holds (`TemplateEditorPage.tsx`). */
export interface TemplateFormValues {
  name: string;
  templateType: TemplateType;
  driverId: string | null;
  hypervisorId: string | null;
  exclusive: boolean;
  description: string;
  icon: string | null;
  vendor: string;
  model: string;
  partNumber: string;
  /** Blank = inherit / none; a numeric string = the default for new devices. */
  pollInterval: string;
  sections: SectionDefinition[];
}

export const DEFAULT_SECTIONS: SectionDefinition[] = [
  { name: "Primary Values", fields: [] },
  { name: "Secondary Values", fields: [] },
];

/** The form of a template not yet created (`/templates/new`). */
export const NEW_TEMPLATE_FORM: TemplateFormValues = {
  name: "",
  templateType: "device",
  driverId: null,
  hypervisorId: null,
  exclusive: true,
  description: "",
  icon: null,
  vendor: "",
  model: "",
  partNumber: "",
  pollInterval: "",
  sections: DEFAULT_SECTIONS,
};

/**
 * The form showing a stored template: what the editor loads on open and puts
 * back on Cancel. The server's `unknown` vendor and model read as blank.
 */
export function templateFormFrom(template: DeviceTemplate): TemplateFormValues {
  return {
    name: template.name,
    templateType: template.template_type as TemplateType,
    driverId: template.driver_id,
    hypervisorId: template.hypervisor_id,
    exclusive: template.exclusive,
    description: template.description ?? "",
    icon: template.icon,
    vendor: template.vendor === "unknown" ? "" : template.vendor,
    model: template.model === "unknown" ? "" : template.model,
    partNumber: template.part_number ?? "",
    pollInterval:
      template.poll_interval_seconds !== null ? String(template.poll_interval_seconds) : "",
    sections: template.sections,
  };
}

const FORM_KEYS = Object.keys(NEW_TEMPLATE_FORM) as (keyof TemplateFormValues)[];

/**
 * Whether the form differs from `baseline` in any value, sections and their
 * fields compared by value and order (issue #1342: the template editor's
 * unsaved changes). Typing a value and then typing the old one back is no
 * change.
 */
export function templateFormChanged(
  baseline: TemplateFormValues,
  current: TemplateFormValues,
): boolean {
  return FORM_KEYS.some((key) =>
    key === "sections"
      ? JSON.stringify(baseline.sections) !== JSON.stringify(current.sections)
      : baseline[key] !== current[key],
  );
}
