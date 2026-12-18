import { Link } from "react-router-dom";
import { usePaginatedDevices } from "@/api/inventory";
import { usePaginatedTemplates } from "@/api/templates";
import { ADD_DEVICE_PATH } from "@/lib/deviceEmptyState";
import {
  EMPTY_LAB_DRIVERS_PATH,
  EMPTY_LAB_LEAD,
  EMPTY_LAB_SEED_COMMAND,
  EMPTY_LAB_TEMPLATES_PATH,
} from "@/lib/firstRun";

/** True only for a successful answer that holds nothing: a paged list with `total` 0
 * and no items. Loading, a failure, or any other shape is not "empty". */
function answeredEmpty(page: { items?: unknown; total?: unknown } | undefined): boolean {
  return page !== undefined && page.total === 0 && Array.isArray(page.items) && page.items.length === 0;
}

/**
 * One quiet line for an admin on a stack with no devices and no templates: where
 * demo data comes from, and the order to add real gear in (copy in `lib/firstRun.ts`).
 * The caller renders it only for an admin or superadmin, so a regular user's page
 * sends no request for it. It asks for one row of each list (their `total` says
 * whether anything exists) and renders nothing until both answer empty, so it is
 * gone once a device or a template of any type exists, and never shows on a
 * failed or pending read.
 */
export function EmptyLabNote() {
  const devices = usePaginatedDevices(undefined, 0, 1);
  const templates = usePaginatedTemplates(undefined, 0, 1);
  if (!answeredEmpty(devices.data) || !answeredEmpty(templates.data)) return null;
  const link = "text-blue-600 hover:underline";
  return (
    <p className="mb-4 text-sm text-gray-500">
      {EMPTY_LAB_LEAD} For demo data, run{" "}
      <code className="font-mono text-gray-700">{EMPTY_LAB_SEED_COMMAND}</code> in the HERD
      checkout. For your own gear, add{" "}
      <Link to={EMPTY_LAB_DRIVERS_PATH} className={link}>
        a driver
      </Link>
      , then{" "}
      <Link to={EMPTY_LAB_TEMPLATES_PATH} className={link}>
        a template
      </Link>
      , then{" "}
      <Link to={ADD_DEVICE_PATH} className={link}>
        a device
      </Link>
      .
    </p>
  );
}
