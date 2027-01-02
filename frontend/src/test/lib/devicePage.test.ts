import { describe, expect, it } from "vitest";
import { opensDevicePage } from "@/lib/devicePage";
import type { ReservationStatus } from "@/types/reservation.types";

const physical = { request_id: null, connection_type: "Management" };
// A device that is not under test, such as a switch granted to the viewer's group.
const granted = { request_id: null, connection_type: "Layer 1 Switch" };
const undriven = { request_id: null, connection_type: null };
const instance = { request_id: "req-1", connection_type: "Hypervisor" };
// An inventory answer that carries one of the two marks of an instance.
const byRequest = { request_id: "req-1", connection_type: null };
const byDriver = { connection_type: "Hypervisor" };

const OPENS: [ReservationStatus, boolean][] = [
  ["PENDING", false],
  ["PENDING_PROVISION", true],
  ["ACTIVE", true],
  ["COMPLETED", false],
  ["CANCELLED", false],
  ["FAILED", false],
];

describe("opensDevicePage (issue #2582)", () => {
  it.each(OPENS)("while %s, an instance that was read opens: %s; a physical device that was read always does", (status, opens) => {
    for (const device of [instance, byRequest, byDriver]) {
      expect(opensDevicePage(device, status)).toBe(opens);
    }
    for (const device of [physical, granted, undriven]) {
      expect(opensDevicePage(device, status)).toBe(true);
    }
    expect(opensDevicePage(undefined, status)).toBe(false);
  });
});
