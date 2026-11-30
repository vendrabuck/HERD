import { Link } from "react-router-dom";
import {
  ADD_DEVICE_LABEL,
  ADD_DEVICE_PATH,
  NO_DEVICES_ADMIN_LEAD,
  NO_VISIBLE_DEVICES_TEXT,
  type NoDevicesScope,
} from "@/lib/deviceEmptyState";

/**
 * The message for a device list that is empty with no search or filter
 * applied (issue #1334): the device-group explanation for a non-admin, the
 * scope's lead and a link to Add Device for an admin or superadmin. The copy
 * and the rules for choosing it live in `lib/deviceEmptyState.ts`.
 */
export function NoDevicesMessage({ isAdmin, scope }: { isAdmin: boolean; scope: NoDevicesScope }) {
  if (!isAdmin) return <>{NO_VISIBLE_DEVICES_TEXT}</>;
  return (
    <>
      {NO_DEVICES_ADMIN_LEAD[scope]} Add one under Administration,{" "}
      <Link to={ADD_DEVICE_PATH} className="text-blue-600 hover:underline">
        {ADD_DEVICE_LABEL}
      </Link>
      .
    </>
  );
}
