import { isInstanceDevice } from "@/lib/canvasNodes";
import { holdsItsInstances } from "@/lib/reservationStatus";
import type { Device } from "@/types/device.types";
import type { ReservationStatus } from "@/types/reservation.types";

/**
 * THE judgment of whether a reservation's dialog links a device's name to the
 * device's page (issue #2582, RES-VIEW-12), for a physical device and a dynamic
 * instance alike: a read that applies the viewer's visibility answered the device.
 * `device` is that answer, or nothing when none came or it left the device out.
 *
 * The instance of a reservation that has ended is being destroyed, so its page is
 * about to answer 404 whatever the last read said, and it has no link.
 */
export function opensDevicePage(
  device: Pick<Device, "request_id" | "connection_type"> | undefined,
  status: ReservationStatus,
): boolean {
  if (!device) return false;
  return !isInstanceDevice(device) || holdsItsInstances(status);
}
