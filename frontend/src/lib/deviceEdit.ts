import type { DeviceStatus, DeviceUpdate, TopologyType } from "@/types/device.types";

// The editable fields of the device page form (issue #1020).
export interface DeviceEditFields {
  name: string;
  topology_type: TopologyType;
  status: DeviceStatus;
  field_data: Record<string, unknown>;
}

function sameJson(a: unknown, b: unknown): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/**
 * The device update to send: only the fields the admin changed since the edit
 * began (issue #1020). `baseline` is the device as it stood when Edit was
 * clicked, so a field the admin left alone is never sent, and a value another
 * writer stored meanwhile (provisioning flipping status to RESERVED) is not
 * overwritten with the snapshot. `field_data` is replaced as a whole when any
 * key in it changed, since the update endpoint stores the object it is given.
 * An empty object means there is nothing to save. The name is compared and sent
 * trimmed.
 *
 * `fieldDataWithheld` is true when both the answer the baseline was taken from
 * and the device's current answer carry `field_data_withheld` true
 * (INV-DEV-19): the baseline's `field_data` is then not the stored value, so
 * `field_data` is always sent, and saving replaces the stored value with the
 * form's, which is how the row is repaired (INV-DEV-20).
 */
export function deviceEditPayload(
  baseline: DeviceEditFields,
  form: DeviceEditFields,
  fieldDataWithheld = false,
): DeviceUpdate {
  const out: DeviceUpdate = {};
  const name = form.name.trim();
  if (name !== baseline.name) out.name = name;
  if (form.topology_type !== baseline.topology_type) out.topology_type = form.topology_type;
  if (form.status !== baseline.status) out.status = form.status;
  if (fieldDataWithheld || !sameJson(form.field_data, baseline.field_data)) {
    out.field_data = form.field_data;
  }
  return out;
}
