import { describe, expect, it } from "vitest";
import { topologyKeepsDeviceOnCreateText } from "@/lib/topologyKeepsDevice";

const nameOf = (id: string) => (id === "a" ? "sw-1" : undefined);
const refusal = (detail: unknown, status = 422) => ({ response: { status, data: { detail } } });
const notMember = (device_ids: unknown) => ({ error: "topology_device_not_member", device_ids });

describe("topologyKeepsDeviceOnCreateText (issue #2242)", () => {
  it("names each device the saved topology holds and the booking leaves out, never by its id", () => {
    expect(topologyKeepsDeviceOnCreateText(refusal(notMember(["a"])), nameOf)).toBe(
      "Reservation refused: the saved topology holds 1 device this booking leaves out\n\u2068sw-1\u2069\n" +
        "Book it too, or take it off the topology and save it first.",
    );
    expect(topologyKeepsDeviceOnCreateText(refusal(notMember(["a", "b"])), nameOf)).toBe(
      "Reservation refused: the saved topology holds 2 devices this booking leaves out\n\u2068sw-1\u2069\nUnknown device\n" +
        "Book them too, or take them off the topology and save it first.",
    );
  });

  it("is null for any other failure", () => {
    for (const err of [
      undefined,
      new Error("network"),
      refusal(notMember(["a"]), 400),
      refusal(notMember([])),
      refusal(notMember([7])),
      refusal(notMember(undefined)),
      refusal({ error: "topology_routing_intent_invalid", device_ids: ["a"] }),
      refusal("topology_device_not_member"),
    ]) {
      expect(topologyKeepsDeviceOnCreateText(err, nameOf)).toBeNull();
    }
  });
});
