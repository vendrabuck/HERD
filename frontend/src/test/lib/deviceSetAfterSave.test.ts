import { AxiosError, type AxiosResponse } from "axios";
import { describe, expect, it } from "vitest";
import {
  ASK_FOR_ACCESS_TEXT,
  COMMIT_AGAIN_TEXT,
  RELOAD_RESERVATION_TEXT,
  STILL_BOOKED_SHOWN,
  TAKE_REFUSED_OFF_TEXT,
  deviceSetAfterSaveText,
} from "@/lib/deviceSetAfterSave";
import { UNREADABLE_ANSWER_CODE } from "@/api/answerGuard";

// What a live-edit Commit says when its canvas was stored and the PATCH of the device
// set was not (issue #2240): one case for every way that PATCH can fail.

const nameOf = (id: string) => (id === "d-b" ? "leaf-b" : undefined);
const B = "\u2068leaf-b\u2069";
const STILL_ON = `Canvas saved, but 1 device is still on the reservation: ${B}.`;
const UNCONFIRMED = `Canvas saved, but taking 1 device off the reservation was not confirmed: ${B}.`;

const answered = (status: number, data: unknown = {}) =>
  new AxiosError("x", "ERR", undefined, undefined, { status, data } as AxiosResponse);
const text = (err: unknown) => deviceSetAfterSaveText(err, ["d-b"], nameOf);

describe("deviceSetAfterSaveText", () => {
  it.each<[string, unknown, string, string, string]>([
    ["another edit won", answered(409, { detail: "Reservation was changed by another edit during the update; nothing was changed" }),
      STILL_ON, "Reservation was changed by another edit during the update; nothing was changed.", COMMIT_AGAIN_TEXT],
    ["a service is down", answered(503, { detail: "Failed to contact inventory service: ConnectError" }),
      STILL_ON, "Failed to contact inventory service: ConnectError.", COMMIT_AGAIN_TEXT],
    ["too many requests", answered(429), STILL_ON, "The server answered with HTTP 429.", COMMIT_AGAIN_TEXT],
    ["a server error", answered(500), UNCONFIRMED, "The server answered with HTTP 500.", COMMIT_AGAIN_TEXT],
    ["a gateway timeout", answered(504, "<html>"), UNCONFIRMED, "The server answered with HTTP 504.", COMMIT_AGAIN_TEXT],
    ["no answer", new AxiosError("Network Error", "ERR_NETWORK"), UNCONFIRMED, "The server did not answer.", COMMIT_AGAIN_TEXT],
    ["an answer that cannot be read", new AxiosError("x", UNREADABLE_ANSWER_CODE),
      UNCONFIRMED, "The server's answer could not be read.", COMMIT_AGAIN_TEXT],
    ["the reservation ended before the PATCH", answered(400, { detail: "Cannot update a COMPLETED reservation" }),
      STILL_ON, "Cannot update a COMPLETED reservation.", RELOAD_RESERVATION_TEXT],
    ["it ended during the PATCH", answered(409, { detail: "Reservation changed status during the update (ACTIVE to CANCELLED); nothing was changed" }),
      STILL_ON, "Reservation changed status during the update (ACTIVE to CANCELLED); nothing was changed.", RELOAD_RESERVATION_TEXT],
    ["the reservation is not theirs any more", answered(404, { detail: "Reservation not found" }),
      STILL_ON, "Reservation not found.", RELOAD_RESERVATION_TEXT],
    ["a device that is kept is no longer visible", answered(403, { detail: "You do not have access to one or more requested devices" }),
      STILL_ON, "You do not have access to one or more requested devices.", ASK_FOR_ACCESS_TEXT],
    ["the owner cannot see one of them", answered(403, { detail: "The reservation's owner does not have access to one or more of the devices being added" }),
      STILL_ON, "The reservation's owner does not have access to one or more of the devices being added.", ASK_FOR_ACCESS_TEXT],
    ["a kept device is gone", answered(400, { detail: "Devices not found: ['d-9']", missing_device_ids: ["d-9"] }),
      STILL_ON, "Update refused: 1 device was not found. It was deleted, or you cannot see it.\nUnknown device.", TAKE_REFUSED_OFF_TEXT],
    ["the topology still judges", answered(400, { detail: { error: "topology_device_not_member", device_ids: ["d-b"] } }),
      STILL_ON, `Update refused: the topology draws 1 device this reservation would not hold\n${B}\nKeep it on the reservation, or take it off the topology first.`, RELOAD_RESERVATION_TEXT],
  ])("%s", (_name, err, stands, reason, next) => {
    expect(text(err)).toBe(`${stands} ${reason} ${next}`);
  });

  it("counts, names in words what has no name, and bounds the list", () => {
    const ids = ["d-b", "d-x"];
    expect(deviceSetAfterSaveText(answered(503), ids, nameOf)).toContain(
      `Canvas saved, but 2 devices are still on the reservation: ${B}, Unknown device. `,
    );
    const many = Array.from({ length: STILL_BOOKED_SHOWN + 3 }, (_, i) => `d-${i}`);
    const long = deviceSetAfterSaveText(answered(503), many, (id) => id);
    expect(long).toContain("and 3 more. ");
    expect(long).toContain("d-9");
    expect(long).not.toContain("d-10");
  });

  it("names no device when the canvas took none off, and says what is known of the set", () => {
    const none = (status: number) => deviceSetAfterSaveText(answered(status), [], nameOf);
    for (const [status, next] of [
      [503, COMMIT_AGAIN_TEXT],
      [429, COMMIT_AGAIN_TEXT],
      [403, ASK_FOR_ACCESS_TEXT],
      [409, RELOAD_RESERVATION_TEXT],
      [400, RELOAD_RESERVATION_TEXT],
    ] as const) {
      expect(none(status)).toBe(
        `Canvas saved, but the reservation's devices were not updated. The server answered with HTTP ${status}. ${next}`,
      );
    }
    for (const status of [500, 502, 504]) {
      expect(none(status)).toBe(
        `Canvas saved, but the reservation's devices were not confirmed. The server answered with HTTP ${status}. ${COMMIT_AGAIN_TEXT}`,
      );
    }
  });

  it("tells a person refused access what they can do, though the answer names no device", () => {
    expect(ASK_FOR_ACCESS_TEXT).toBe(
      "One of the devices on the canvas is no longer visible to you, or to the reservation's owner. " +
        "Ask an admin for access to it, then commit.",
    );
  });

  it("offers another try after a request timeout", () => {
    expect(text(answered(408))).toBe(`${STILL_ON} The server answered with HTTP 408. ${COMMIT_AGAIN_TEXT}`);
  });
});
