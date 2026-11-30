/**
 * THE copy for a device list that is empty (issue #1334), rendered by
 * `NoDevicesMessage` in `components/devices/NoDevicesMessage.tsx`. Which
 * sentence is true depends on the viewer's role and on why the list is empty:
 *
 * - With no search or filter applied, a non-admin sees only the devices in the
 *   device groups their user groups hold a permission on (inventory's
 *   INV-VIS-1), so an empty list most often means no group, not an empty lab:
 *   `NO_VISIBLE_DEVICES_TEXT` says how visibility works and whom to ask, and
 *   that a group the viewer is already in holds nothing this list shows.
 * - With no search or filter applied, an admin sees every device, so an empty
 *   list means none exist (or, in a list that keeps only devices whose
 *   template has a Management driver, none of that kind): the admin lead for
 *   the list's scope, then a link to the Add Device page.
 * - With a search or filter applied, the list says `NO_FILTER_MATCH_TEXT` for
 *   every role and never the access explanation.
 *
 * None of them names the seed command.
 */
export const NO_VISIBLE_DEVICES_TEXT =
  "No devices to show. You can see devices in the device groups you belong to. Ask an administrator to add you to a device group. " +
  "If you already belong to one, it has no devices you can reserve here.";

export const NO_FILTER_MATCH_TEXT = "No devices match the current filters.";

/** A paged list whose current page lies past the last row (its last rows were deleted). */
export const NO_DEVICES_ON_PAGE_TEXT = "No devices on this page.";

/**
 * The topology editor's equipment browser hides a device already on the
 * canvas (TOPO-UI-3); when that leaves no card, it says so instead of
 * claiming there are no devices.
 */
export const ALL_ON_CANVAS_TEXT = "Every device in this list is already on the canvas.";
export const ALL_MATCHING_ON_CANVAS_TEXT = "Every matching device is already on the canvas.";

/** The Add Device page; `ADMIN_NAV` lists it under Administration with this label. */
export const ADD_DEVICE_PATH = "/admin/add-device";
export const ADD_DEVICE_LABEL = "Add Device";

/**
 * `all`: a list of every device the viewer can see (the Inventory page).
 * `managed`: a list that keeps only devices whose template has a Management
 * driver (`dut_only`, the topology editor's equipment browser), where an admin
 * may own other devices that the list leaves out.
 */
export type NoDevicesScope = "all" | "managed";

export const NO_DEVICES_ADMIN_LEAD: Readonly<Record<NoDevicesScope, string>> = {
  all: "No devices yet.",
  managed: "No devices with a Management driver yet.",
};
