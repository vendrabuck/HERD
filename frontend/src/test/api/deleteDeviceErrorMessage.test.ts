import { describe, expect, it } from "vitest";
import { deleteDeviceErrorMessage, deviceCabledCount } from "@/api/inventory";

function err(detail: unknown) {
  return { response: { data: { detail } } };
}

const RID = "22222222-2222-2222-2222-222222222222";

describe("deleteDeviceErrorMessage", () => {
  it("passes a plain string detail through", () => {
    expect(deleteDeviceErrorMessage(err("Device not found"))).toBe("Device not found");
  });

  it("keeps the member wording when there is no transit holder", () => {
    expect(
      deleteDeviceErrorMessage(
        err({ error: "device_in_use", reservation_ids: ["r1"], transit_reservation_ids: [] }),
      ),
    ).toBe("Device is held by an active reservation and cannot be deleted");
  });

  it("keeps the member wording for a pre-#900 detail with no transit key", () => {
    expect(
      deleteDeviceErrorMessage(err({ error: "device_in_use", reservation_ids: ["r1"] })),
    ).toBe("Device is held by an active reservation and cannot be deleted");
  });

  it("names a single transit-only reservation", () => {
    expect(
      deleteDeviceErrorMessage(
        err({ error: "device_in_use", reservation_ids: [RID], transit_reservation_ids: [RID] }),
      ),
    ).toBe("Device carries live wiring for reservation 22222222 as a transit hop and cannot be deleted");
  });

  // Issue #2153: the server names the transit holder to the admin who may see it.
  const only = (transit_reservations: unknown) =>
    deleteDeviceErrorMessage(
      err({
        error: "device_in_use",
        reservation_ids: [RID],
        transit_reservation_ids: [RID],
        transit_reservations,
      }),
    );
  const carries = (holder: string) =>
    `Device carries live wiring for ${holder} as a transit hop and cannot be deleted`;

  it.each([
    [{ purpose: "Core soak", owner_name: "alice" }, "\u2068Core soak\u2069 (\u2068alice\u2069)"],
    [{ purpose: "Core soak", owner_name: "" }, "\u2068Core soak\u2069"],
    [{ purpose: null, owner_name: "alice" }, "a reservation of \u2068alice\u2069"],
    [{ purpose: null, owner_name: "" }, "reservation 22222222"],
    [{}, "reservation 22222222"],
    [{ purpose: 7, owner_name: {} }, "reservation 22222222"],
  ])("names the transit holder %j by purpose and owner", (name, holder) => {
    expect(only([{ id: "other", purpose: "Not this one", owner_name: "bob" }, { id: RID, ...name }])).toBe(
      carries(holder),
    );
  });

  it.each([[undefined], [null], ["x"], [[null, 7]], [[{ id: "other", purpose: "x", owner_name: "y" }]]])(
    "falls back to the short id when the names are %j",
    (names) => {
      expect(only(names)).toBe(carries("reservation 22222222"));
    },
  );

  // Each id repeats its number, so the short id of holder 3 is 33333333.
  const several = (ids: number[], transit_reservations: unknown, members: string[] = []) => {
    const transit = ids.map((n) => String(n).repeat(12));
    return deleteDeviceErrorMessage(
      err({
        error: "device_in_use",
        reservation_ids: [...members, ...transit],
        transit_reservation_ids: transit,
        transit_reservations,
      }),
    );
  };
  // Sent in another order than the ids, so a name is taken by its id.
  const SENT = [5, 4, 3, 2, 1].map((n) => ({ id: String(n).repeat(12), purpose: `P${n}`, owner_name: `o${n}` }));
  const P = (n: number) => `\u2068P${n}\u2069 (\u2068o${n}\u2069)`;

  it.each([
    [[1, 2], `${P(1)} and ${P(2)}`],
    [[1, 2, 3], `${P(1)}, ${P(2)}, and ${P(3)}`],
    [[1, 2, 3, 4], `${P(1)}, ${P(2)}, ${P(3)}, and 1 more`],
    [[1, 2, 3, 4, 5], `${P(1)}, ${P(2)}, ${P(3)}, and 2 more`],
  ])("names up to three of the transit holders %j, then counts the rest", (ids, holders) => {
    expect(several(ids, SENT)).toBe(carries(holders));
  });

  it("gives the short id of each of several holders the server did not name", () => {
    expect(several([1, 2, 3, 4], undefined)).toBe(
      carries("reservation 11111111, reservation 22222222, reservation 33333333, and 1 more"),
    );
    expect(several([1, 2], [SENT[4], { id: "2".repeat(12) }])).toBe(
      carries(`${P(1)} and reservation 22222222`),
    );
  });

  it("mentions both causes with several transit holders", () => {
    expect(several([1, 2], SENT, ["m"])).toBe(
      `Device is held by an active reservation and carries live wiring for ${P(1)} and ${P(2)} as a transit hop, so it cannot be deleted`,
    );
  });

  it("mentions both causes when the device is a member and a transit hop", () => {
    expect(
      deleteDeviceErrorMessage(
        err({ error: "device_in_use", reservation_ids: ["m", RID], transit_reservation_ids: [RID] }),
      ),
    ).toBe(
      "Device is held by an active reservation and carries live wiring for reservation 22222222 as a transit hop, so it cannot be deleted",
    );
  });

  it("falls back to the generic message for an unknown shape", () => {
    expect(deleteDeviceErrorMessage(err({ error: "other" }))).toBe("Failed to delete device");
    expect(deleteDeviceErrorMessage(new Error("x"))).toBe("Failed to delete device");
  });

  it("tells the admin to remove the cables first, with the connection count (issue #940)", () => {
    expect(
      deleteDeviceErrorMessage(
        err({ error: "device_cabled", connection_count: 3, connection_ids: ["a", "b", "c"] }),
      ),
    ).toBe("Device is still cabled (3 connections) and cannot be deleted. Remove its cables first.");
  });

  it("uses the singular for one connection", () => {
    expect(
      deleteDeviceErrorMessage(
        err({ error: "device_cabled", connection_count: 1, connection_ids: ["a"] }),
      ),
    ).toBe("Device is still cabled (1 connection) and cannot be deleted. Remove its cables first.");
  });

  it("reports the true total, not the capped id sample", () => {
    expect(
      deleteDeviceErrorMessage(
        err({ error: "device_cabled", connection_count: 57, connection_ids: ["a", "b"] }),
      ),
    ).toContain("57 connections");
  });

  it("still gives a cabled message when the count is missing", () => {
    expect(deleteDeviceErrorMessage(err({ error: "device_cabled" }))).toBe(
      "Device is still cabled and cannot be deleted. Remove its cables first.",
    );
  });
});

describe("deviceCabledCount", () => {
  it("returns the count for device_cabled", () => {
    expect(deviceCabledCount(err({ error: "device_cabled", connection_count: 2 }))).toBe(2);
  });

  it("returns null for any other refusal or shape", () => {
    expect(deviceCabledCount(err({ error: "device_in_use", reservation_ids: [] }))).toBeNull();
    expect(deviceCabledCount(err("Device not found"))).toBeNull();
    expect(deviceCabledCount(new Error("network"))).toBeNull();
    expect(deviceCabledCount(undefined)).toBeNull();
  });
});
