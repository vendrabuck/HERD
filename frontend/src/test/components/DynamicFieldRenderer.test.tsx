import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { DynamicFieldRenderer } from "@/components/devices/DynamicFieldRenderer";
import type { FieldDefinition, SectionDefinition } from "@/types/template.types";
import { INHERITED_MEMBER_NAMES, ownEntries } from "../inheritedMemberNames";

const sections: SectionDefinition[] = [
  {
    name: "General",
    fields: [
      { key: "hostname", label: "Hostname", type: "string", required: true },
      { key: "port_count", label: "Port Count", type: "number" },
      { key: "enabled", label: "Enabled", type: "boolean" },
      {
        key: "vendor",
        label: "Vendor",
        type: "dropdown",
        options: ["Cisco", "Juniper", "Arista"],
      },
      {
        key: "location",
        label: "Location",
        type: "string",
        default: "Rack A",
      },
    ],
  },
];

describe("DynamicFieldRenderer", () => {
  it("renders text input for string fields", () => {
    render(
      <DynamicFieldRenderer sections={sections} fieldData={{}} onChange={() => {}} />,
    );
    const input = screen.getByLabelText(/Hostname/);
    expect(input).toHaveAttribute("type", "text");
  });

  it("renders number input for number fields", () => {
    render(
      <DynamicFieldRenderer sections={sections} fieldData={{}} onChange={() => {}} />,
    );
    const input = screen.getByLabelText(/Port Count/);
    expect(input).toHaveAttribute("type", "number");
  });

  it("renders checkbox for boolean fields", () => {
    render(
      <DynamicFieldRenderer sections={sections} fieldData={{}} onChange={() => {}} />,
    );
    const input = screen.getByLabelText(/Enabled/);
    expect(input).toHaveAttribute("type", "checkbox");
  });

  it("renders select with correct options for dropdown fields", () => {
    render(
      <DynamicFieldRenderer sections={sections} fieldData={{}} onChange={() => {}} />,
    );
    const select = screen.getByLabelText(/Vendor/);
    expect(select.tagName).toBe("SELECT");
    const options = select.querySelectorAll("option");
    // "Select..." placeholder + 3 vendor options
    expect(options).toHaveLength(4);
    expect(options[1].textContent).toBe("Cisco");
    expect(options[2].textContent).toBe("Juniper");
    expect(options[3].textContent).toBe("Arista");
  });

  it("marks required fields with asterisk", () => {
    render(
      <DynamicFieldRenderer sections={sections} fieldData={{}} onChange={() => {}} />,
    );
    const label = screen.getByText(/Hostname/);
    const asterisk = label.querySelector("span");
    expect(asterisk).toHaveTextContent("*");
  });

  it("calls onChange with updated fieldData on string input change", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <DynamicFieldRenderer
        sections={sections}
        fieldData={{ hostname: "" }}
        onChange={onChange}
      />,
    );
    const input = screen.getByLabelText(/Hostname/);
    await user.type(input, "A");
    expect(onChange).toHaveBeenCalledWith({ hostname: "A" });
  });

  it("calls onChange with boolean value on checkbox change", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <DynamicFieldRenderer
        sections={sections}
        fieldData={{ enabled: false }}
        onChange={onChange}
      />,
    );
    const checkbox = screen.getByLabelText(/Enabled/);
    await user.click(checkbox);
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ enabled: true }));
  });

  it("calls onChange with selected option on dropdown change", async () => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <DynamicFieldRenderer
        sections={sections}
        fieldData={{}}
        onChange={onChange}
      />,
    );
    const select = screen.getByLabelText(/Vendor/);
    await user.selectOptions(select, "Juniper");
    expect(onChange).toHaveBeenCalledWith(expect.objectContaining({ vendor: "Juniper" }));
  });

  it("uses field default value when fieldData key is absent", () => {
    render(
      <DynamicFieldRenderer sections={sections} fieldData={{}} onChange={() => {}} />,
    );
    const input = screen.getByLabelText(/Location/) as HTMLInputElement;
    expect(input.value).toBe("Rack A");
  });
});

// Issue #1772: a field keyed like a member every object inherits (`toString`,
// `constructor`, `__proto__`, ...) reads only the device's own value, so a
// device with no value under that key shows the field empty, never the
// inherited member, and a value typed into it is stored as data under the key.
describe("DynamicFieldRenderer fields keyed like inherited members", () => {
  function memberSections(type: FieldDefinition["type"], extra: Partial<FieldDefinition> = {}): SectionDefinition[] {
    return [
      {
        name: "Members",
        fields: INHERITED_MEMBER_NAMES.map((name) => ({ key: name, label: `Field ${name}`, type, ...extra })),
      },
    ];
  }

  const field = (name: string) => screen.getByLabelText(`Field ${name}`) as HTMLInputElement & HTMLSelectElement;

  // Number and dropdown inputs are left out here: an inherited member read
  // into them renders the same DOM as a fixed read (the number input drops a
  // NaN value, the select matches no option), so their rows could not fail.
  // React does log a dev-only console.error for each ("Received NaN for the
  // `value` attribute", "Invalid value for prop `value`"), but it logs each
  // only once per prop name in a test file, so a spy on it would pass or fail
  // with test order and is not used.
  it.each(["string", "password"] as const)("a %s field with no stored value shows empty", (type) => {
    render(<DynamicFieldRenderer sections={memberSections(type)} fieldData={{}} onChange={() => {}} />);
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).value).toBe("");
  });

  it("a boolean field with no stored value shows unchecked", () => {
    render(<DynamicFieldRenderer sections={memberSections("boolean")} fieldData={{}} onChange={() => {}} />);
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).checked).toBe(false);
  });

  it("a field with no stored value starts from its template default", () => {
    render(
      <DynamicFieldRenderer
        sections={memberSections("string", { default: "from-default" })}
        fieldData={{}}
        onChange={() => {}}
      />,
    );
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).value).toBe("from-default");
  });

  it("a stored 0 or false shows as itself, not as the field's default", () => {
    const sections: SectionDefinition[] = [
      {
        name: "Members",
        fields: [
          { key: "toString", label: "Field toString", type: "number", default: 5 },
          { key: "valueOf", label: "Field valueOf", type: "boolean", default: true },
          { key: "port_count", label: "Field port_count", type: "number", default: 5 },
          { key: "enabled", label: "Field enabled", type: "boolean", default: true },
        ],
      },
    ];
    const fieldData = ownEntries(["toString", "valueOf", "port_count", "enabled"], (name) =>
      name === "toString" || name === "port_count" ? 0 : false,
    );
    render(<DynamicFieldRenderer sections={sections} fieldData={fieldData} onChange={() => {}} />);
    expect(field("toString").value).toBe("0");
    expect(field("port_count").value).toBe("0");
    expect(field("valueOf").checked).toBe(false);
    expect(field("enabled").checked).toBe(false);
  });

  it("a read-only string field with no stored value shows empty", () => {
    render(<DynamicFieldRenderer sections={memberSections("string")} fieldData={{}} readOnly />);
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).value).toBe("");
  });

  it("a string field shows the value stored under its key", () => {
    const fieldData = ownEntries(INHERITED_MEMBER_NAMES, (name) => `v-${name}`);
    render(<DynamicFieldRenderer sections={memberSections("string")} fieldData={fieldData} onChange={() => {}} />);
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).value).toBe(`v-${name}`);
  });

  it("number, boolean, and dropdown fields show the value stored under their key", () => {
    const { unmount } = render(
      <DynamicFieldRenderer
        sections={memberSections("number")}
        fieldData={ownEntries(INHERITED_MEMBER_NAMES, () => 7)}
        onChange={() => {}}
      />,
    );
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).value).toBe("7");
    unmount();
    const second = render(
      <DynamicFieldRenderer
        sections={memberSections("boolean")}
        fieldData={ownEntries(INHERITED_MEMBER_NAMES, () => true)}
        onChange={() => {}}
      />,
    );
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).checked).toBe(true);
    second.unmount();
    render(
      <DynamicFieldRenderer
        sections={memberSections("dropdown", { options: ["alpha", "beta"] })}
        fieldData={ownEntries(INHERITED_MEMBER_NAMES, () => "beta")}
        onChange={() => {}}
      />,
    );
    for (const name of INHERITED_MEMBER_NAMES) expect(field(name).value).toBe("beta");
  });

  it.each(INHERITED_MEMBER_NAMES)("typing into the field keyed %s stores the text as an own entry", async (name) => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(
      <DynamicFieldRenderer sections={memberSections("string")} fieldData={{ hostname: "r1" }} onChange={onChange} />,
    );
    await user.type(field(name), "A");
    const next = onChange.mock.lastCall?.[0] as Record<string, unknown>;
    expect(Object.getPrototypeOf(next)).toBe(Object.prototype);
    expect(Object.keys(next)).toEqual(["hostname", name]);
    expect(JSON.parse(JSON.stringify(next))).toEqual(JSON.parse(`{"hostname":"r1",${JSON.stringify(name)}:"A"}`));
  });

  it.each(INHERITED_MEMBER_NAMES)("checking the boolean field keyed %s stores true as an own entry", async (name) => {
    const user = userEvent.setup();
    const onChange = vi.fn();
    render(<DynamicFieldRenderer sections={memberSections("boolean")} fieldData={{}} onChange={onChange} />);
    await user.click(field(name));
    const next = onChange.mock.lastCall?.[0] as Record<string, unknown>;
    expect(Object.getPrototypeOf(next)).toBe(Object.prototype);
    expect(Object.keys(next)).toEqual([name]);
    expect(Object.getOwnPropertyDescriptor(next, name)?.value).toBe(true);
  });
});
