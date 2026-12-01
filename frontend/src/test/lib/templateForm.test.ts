import { describe, expect, it } from "vitest";
import {
  NEW_TEMPLATE_FORM,
  templateFormChanged,
  templateFormFrom,
  type TemplateFormValues,
} from "@/lib/templateForm";
import type { DeviceTemplate, FieldDefinition } from "@/types/template.types";

const STORED: DeviceTemplate = {
  id: "t1",
  name: "Edge Router",
  template_type: "device",
  driver_id: "d1",
  driver_name: "Junos",
  connection_type: "Management",
  hypervisor_id: null,
  exclusive: false,
  description: null,
  icon: null,
  vendor: "unknown",
  model: "MX204",
  part_number: null,
  poll_interval_seconds: 60,
  sections: [{ name: "Primary Values", fields: [{ key: "ip", label: "IP", type: "string", required: true }] }],
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as DeviceTemplate;

describe("templateFormFrom (issue #1342)", () => {
  it("reads a stored template as the editor shows it", () => {
    expect(templateFormFrom(STORED)).toEqual({
      name: "Edge Router",
      templateType: "device",
      driverId: "d1",
      hypervisorId: null,
      exclusive: false,
      description: "",
      icon: null,
      vendor: "",
      model: "MX204",
      partNumber: "",
      pollInterval: "60",
      sections: STORED.sections,
    });
  });

  it("a template with no poll interval reads as blank", () => {
    expect(templateFormFrom({ ...STORED, poll_interval_seconds: null }).pollInterval).toBe("");
  });
});

describe("templateFormChanged (issue #1342)", () => {
  const base = templateFormFrom(STORED);
  const edits: [string, Partial<TemplateFormValues>][] = [
    ["name", { name: "Edge Router 2" }],
    ["type", { templateType: "port" }],
    ["driver", { driverId: null }],
    ["hypervisor", { hypervisorId: "h1" }],
    ["exclusive", { exclusive: true }],
    ["description", { description: "x" }],
    ["icon", { icon: "data:image/png;base64,AA==" }],
    ["vendor", { vendor: "Juniper" }],
    ["model", { model: "MX480" }],
    ["part number", { partNumber: "PN-1" }],
    ["poll interval", { pollInterval: "90" }],
    ["section name", { sections: [{ ...STORED.sections[0], name: "Main" }] }],
    ["section list", { sections: [...STORED.sections, { name: "", fields: [] }] }],
    [
      "field definition",
      { sections: [{ ...STORED.sections[0], fields: [{ ...STORED.sections[0].fields[0], required: false }] }] },
    ],
  ];

  it.each(edits)("a changed %s is a change", (_label, patch) => {
    expect(templateFormChanged(base, { ...base, ...patch })).toBe(true);
  });

  it("the same values are no change, including sections rebuilt as new objects", () => {
    expect(templateFormChanged(base, { ...base, sections: JSON.parse(JSON.stringify(base.sections)) })).toBe(false);
  });

  it("a value typed and typed back is no change", () => {
    const edited = { ...base, name: "other" };
    expect(templateFormChanged(base, { ...edited, name: "Edge Router" })).toBe(false);
  });

  describe("a field's default and options: missing, undefined, and null are one value", () => {
    // What the server answers for a field with no default and no options.
    const storedField = { key: "speed", label: "Speed", type: "string", required: false, default: null, options: null };
    const asField = (field: Record<string, unknown>) => field as unknown as FieldDefinition;
    const stored: TemplateFormValues = { ...base, sections: [{ name: "Primary Values", fields: [asField(storedField)] }] };
    const withField = (field: Record<string, unknown>): TemplateFormValues => ({
      ...stored,
      sections: [{ name: "Primary Values", fields: [asField(field)] }],
    });

    it.each<[string, Record<string, unknown>]>([
      // FieldRow after a type change and back: both keys set to undefined.
      ["undefined", { ...storedField, default: undefined, options: undefined }],
      ["missing", { key: "speed", label: "Speed", type: "string", required: false }],
      ["null", { ...storedField }],
    ])("%s reads as the stored null: no change", (_label, field) => {
      expect(templateFormChanged(stored, withField(field))).toBe(false);
    });

    it.each<[string, Record<string, unknown>]>([
      ["a default set", { ...storedField, default: "10G" }],
      ["a false default set", { ...storedField, default: false }],
      ["a zero default set", { ...storedField, default: 0 }],
      ["options set, even empty", { ...storedField, options: [] }],
    ])("%s is a change", (_label, field) => {
      expect(templateFormChanged(stored, withField(field))).toBe(true);
    });
  });

  it("the blank new-template form is unchanged until a value is entered", () => {
    expect(templateFormChanged(NEW_TEMPLATE_FORM, { ...NEW_TEMPLATE_FORM })).toBe(false);
    expect(templateFormChanged(NEW_TEMPLATE_FORM, { ...NEW_TEMPLATE_FORM, name: "n" })).toBe(true);
  });
});
