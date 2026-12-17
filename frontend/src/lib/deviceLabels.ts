/**
 * The fixed text a reservation screen shows in place of a device the viewer
 * may not see (issue #763 for a redacted path hop, issue #2075 for a
 * reservation's device the batch read did not return).
 */
export const HIDDEN_DEVICE_LABEL = "Hidden device";

/**
 * How the reservation dialog names one of the reservation's devices
 * (issue #2075): its name when the names map or the batch read has it; for a
 * non-admin, `Hidden device` once the batch read has answered without it (the
 * batch applies the caller's visibility, so the device is one the caller may
 * not see, or no longer exists); otherwise the first 8 characters of its id,
 * while the batch read is out, when it failed, or for an admin, whose listing
 * already holds every device that exists.
 */
export function reservationDeviceLabel(
  id: string,
  names: ReadonlyMap<string, string>,
  answeredWithout: ReadonlySet<string>,
  isAdmin: boolean,
): string {
  const name = names.get(id);
  if (name) return name;
  if (!isAdmin && answeredWithout.has(id)) return HIDDEN_DEVICE_LABEL;
  return id.slice(0, 8);
}
