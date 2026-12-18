/**
 * THE copy that walks a new admin past an empty HERD (the newcomer walk of
 * 2026-12-17). Two places use it:
 *
 * - `EmptyLabNote` (`components/devices/EmptyLabNote.tsx`), on the Topologies
 *   page, the page a sign-in lands on: shown to an admin or superadmin while the
 *   inventory answers no device AND no template of any type, and to no one else.
 *   It names the seed command because it is for whoever installed the stack; the
 *   device empty states (`lib/deviceEmptyState.ts`) still never do.
 * - `CreateDeviceForm`, under the Template select, when the device template list
 *   answered successfully with nothing in it.
 */

export const EMPTY_LAB_LEAD = "No devices or templates yet.";
export const EMPTY_LAB_SEED_COMMAND = "make seed";
export const EMPTY_LAB_DRIVERS_PATH = "/admin/drivers";
export const EMPTY_LAB_TEMPLATES_PATH = "/templates";

/** The note's whole text, as a reader (and a screen reader) gets it. */
export const EMPTY_LAB_TEXT =
  `${EMPTY_LAB_LEAD} For demo data, run ${EMPTY_LAB_SEED_COMMAND} in the HERD checkout. ` +
  "For your own gear, add a driver, then a template, then a device.";

/** The Add Device form's hint under an empty Template select. */
export const NO_DEVICE_TEMPLATES_TEXT = "No device templates yet. Create one under Templates first.";
export const NO_DEVICE_TEMPLATES_ID = "dev-template-none";
