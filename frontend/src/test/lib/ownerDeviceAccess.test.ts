import { describe, expect, it } from "vitest";
import {
  NO_OWNER_JUDGEMENT,
  ownerCannotSeeLabel,
  ownerCannotSeeText,
  ownerDeviceAccess,
  type OwnerDeviceAnswer,
} from "@/lib/ownerDeviceAccess";

const RESERVATION = { owner_name: "alice", device_ids: ["on-it", "on-it-and-seen"] };
const JUDGED: OwnerDeviceAnswer = {
  judged: true,
  visible: new Set(["seen", "on-it-and-seen"]),
};
const DEVICES = ["seen", "on-it", "on-it-and-seen", "outside"];

function marked(access: { refuses: (id: string) => boolean }) {
  return DEVICES.filter((id) => access.refuses(id));
}

describe("ownerDeviceAccess marks what the save would refuse (issue #2169)", () => {
  it("marks exactly the devices outside the answer that are not on the reservation", () => {
    const access = ownerDeviceAccess(RESERVATION, JUDGED, false);
    expect(marked(access)).toEqual(["outside"]);
    expect(access.unchecked).toBe(false);
  });

  it("marks every device not on the reservation when the owner sees none", () => {
    const access = ownerDeviceAccess(RESERVATION, { judged: true, visible: new Set() }, false);
    expect(marked(access)).toEqual(["seen", "outside"]);
  });

  it.each([
    ["nothing is judged", { judged: false } as OwnerDeviceAnswer, false, false],
    ["the answer is loading", undefined, false, true],
    ["the read failed", undefined, true, true],
    ["a later read failed after an answer", JUDGED, true, true],
  ])("marks nothing when %s", (_, answer, failed, unchecked) => {
    const access = ownerDeviceAccess(RESERVATION, answer, failed);
    expect(marked(access)).toEqual([]);
    expect(access.unchecked).toBe(unchecked);
    expect(access.failed).toBe(failed);
  });

  it("with no judgement wanted, marks nothing and has nothing to say", () => {
    expect(marked(NO_OWNER_JUDGEMENT)).toEqual([]);
    expect(NO_OWNER_JUDGEMENT.unchecked).toBe(false);
  });
});

describe("the reason names the owner (issue #2169)", () => {
  it("keeps the name raw in an accessible name and isolates it on screen", () => {
    expect(ownerCannotSeeLabel("alice")).toBe("alice cannot see this device");
    expect(ownerCannotSeeText("alice")).toBe("\u2068alice\u2069 cannot see this device");
  });

  it.each(["", "  ", null, undefined])("uses the fixed words for the name %j", (name) => {
    expect(ownerCannotSeeLabel(name)).toBe("The owner cannot see this device");
    expect(ownerCannotSeeText(name)).toBe("The owner cannot see this device");
  });
});
