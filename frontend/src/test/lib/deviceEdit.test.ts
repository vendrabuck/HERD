import { describe, it, expect } from "vitest";
import { deviceEditPayload, type DeviceEditFields } from "@/lib/deviceEdit";

const BASE: DeviceEditFields = {
  name: "core-fw-01",
  topology_type: "PHYSICAL",
  status: "AVAILABLE",
  field_data: { mgmt_ip: "10.0.0.1", enabled: true },
};

describe("deviceEditPayload (issue #1020)", () => {
  it("is empty when nothing changed", () => {
    expect(deviceEditPayload(BASE, { ...BASE })).toEqual({});
  });

  it("sends only the changed name, trimmed, and never the status", () => {
    expect(deviceEditPayload(BASE, { ...BASE, name: "  renamed  " })).toEqual({ name: "renamed" });
  });

  it("treats a name that differs only in surrounding space as unchanged", () => {
    expect(deviceEditPayload(BASE, { ...BASE, name: " core-fw-01 " })).toEqual({});
  });

  it("sends status and topology only when the admin changed them", () => {
    expect(
      deviceEditPayload(BASE, { ...BASE, status: "OFFLINE", topology_type: "CLOUD" }),
    ).toEqual({ status: "OFFLINE", topology_type: "CLOUD" });
  });

  it("sends the whole field_data object when any key in it changed", () => {
    const field_data = { ...BASE.field_data, mgmt_ip: "10.0.0.2" };
    expect(deviceEditPayload(BASE, { ...BASE, field_data })).toEqual({ field_data });
  });

  it("sends field_data when a key was removed", () => {
    expect(deviceEditPayload(BASE, { ...BASE, field_data: { enabled: true } })).toEqual({
      field_data: { enabled: true },
    });
  });
});

// INV-DEV-20: a baseline taken from an answer with field_data_withheld true is not
// the stored field_data, so Save sends field_data whatever changed, which replaces
// the stored value with the form's (INV-DEV-9). Every other field keeps #1020's rule.
describe("deviceEditPayload on a device answered with field_data withheld (INV-DEV-20)", () => {
  it("sends the form's field_data when nothing changed", () => {
    expect(deviceEditPayload(BASE, { ...BASE }, true)).toEqual({ field_data: BASE.field_data });
  });

  it("sends the edited field_data, and only the other fields that changed", () => {
    const field_data = { ...BASE.field_data, mgmt_ip: "10.0.0.2" };
    expect(deviceEditPayload(BASE, { ...BASE, field_data, status: "OFFLINE" }, true)).toEqual({
      status: "OFFLINE",
      field_data,
    });
  });

  it("sends nothing when nothing changed and nothing is withheld", () => {
    expect(deviceEditPayload(BASE, { ...BASE }, false)).toEqual({});
    expect(deviceEditPayload(BASE, { ...BASE })).toEqual({});
  });
});
