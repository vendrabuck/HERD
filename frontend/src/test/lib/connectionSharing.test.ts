import { describe, it, expect } from "vitest";
import { connectionFixture } from "../fixtures/wiringFixtures";
import {
  listText,
  orderChain,
  readSharingRefusal,
  reservationLabel,
  sharingActionLabel,
} from "@/lib/connectionSharing";

const err = (status: number, detail: unknown) => ({ response: { status, data: { detail } } });

describe("orderChain", () => {
  it("walks from the first end device, turning each cable to face the walk", () => {
    // Stored out of order and backwards: panel to sw2, then sw1 to panel.
    const cables = [
      connectionFixture("b", "panel", "p2", "sw2", "e9"),
      connectionFixture("a", "panel", "p1", "sw1", "e1"),
    ];
    const steps = orderChain(cables, ["sw1", "sw2"]);
    expect(steps.map((s) => [s.fromDevice, s.fromPort, s.toDevice, s.toPort])).toEqual([
      ["sw1", "e1", "panel", "p1"],
      ["panel", "p2", "sw2", "e9"],
    ]);
  });

  it("puts a branch the walk does not reach after it, and lists every cable once", () => {
    const cables = [
      connectionFixture("a", "sw1", "e1", "panel", "p1"),
      connectionFixture("b", "panel", "p2", "sw2", "e9"),
      connectionFixture("c", "panel", "p3", "sw3", "e3"),
    ];
    const steps = orderChain(cables, ["sw1", "sw2", "sw3"]);
    expect(steps.map((s) => s.id)).toEqual(["a", "b", "c"]);
    expect(steps[2]).toMatchObject({ fromDevice: "panel", toDevice: "sw3" });
  });
});

describe("listText", () => {
  it("joins one, two, and several, and counts past five", () => {
    expect(listText([])).toBe("");
    expect(listText(["a"])).toBe("a");
    expect(listText(["a", "b"])).toBe("a and b");
    expect(listText(["a", "b", "c"])).toBe("a, b, and c");
    expect(listText(["1", "2", "3", "4", "5", "6", "7"])).toBe("1, 2, 3, 4, 5, and 2 more");
  });
});

describe("readSharingRefusal", () => {
  it("reads each refusal and nothing else", () => {
    expect(readSharingRefusal(err(409, { error: "sharing_chain_differs", connection_ids: [] }))).toEqual({
      kind: "chain_changed",
    });
    expect(readSharingRefusal(err(422, { error: "sharing_chain_too_long" }))).toEqual({ kind: "too_long" });
    // A 409 body under a 422 status, or a pydantic list, is not a sharing refusal.
    expect(readSharingRefusal(err(422, { error: "sharing_ports_wired", held: [] }))).toBeNull();
    expect(readSharingRefusal(err(422, [{ loc: ["body"], msg: "x" }]))).toBeNull();
    expect(readSharingRefusal(err(409, "plain"))).toBeNull();
    // Malformed held rows are dropped whole, never rendered half-read.
    expect(
      readSharingRefusal(err(409, { error: "sharing_ports_wired", held: [{ device_id: 1 }] })),
    ).toEqual({ kind: "ports_wired", held: [] });
  });
});

describe("reservationLabel and sharingActionLabel", () => {
  it("names a reservation by purpose and owner, and a missing one by a short id", () => {
    expect(reservationLabel({ purpose: " soak ", owner_name: "al" }, "x")).toBe(
      "\u2068soak\u2069 (\u2068al\u2069)",
    );
    expect(reservationLabel({ purpose: "  ", owner_name: "al" }, "x")).toBe("a reservation of \u2068al\u2069");
    expect(reservationLabel(undefined, "abcdef0123456789")).toBe("reservation abcdef01");
    expect(sharingActionLabel("shared")).toBe("Make exclusive");
    expect(sharingActionLabel("exclusive")).toBe("Share");
  });
});
