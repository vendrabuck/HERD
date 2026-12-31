import { describe, expect, it } from "vitest";

import {
  type WiringRefusalReason,
  WIRING_REFUSAL_PORT_LIST_LIMIT,
  heldPortsSentence,
  otherPortsSentence,
  readWiringRefusal,
  refusalCauseSentences,
  refusalNextSentences,
  shownWiringRefusal,
} from "@/lib/wiringRefusal";
import { RESERVATION_STATUSES } from "@/lib/reservationFilters";

// RES-FORK-21: an ACTIVE reservation whose wiring cabling refused carries
// `wiring_refusal`. The narrower reads every field it renders (issue #1406).

const REFUSED_AT = "2026-07-01T00:00:00Z";

function refusal(overrides: Record<string, unknown> = {}) {
  return {
    reason: "port_claimed",
    retrying: true,
    ports: [{ device_id: "dev-aaaaaaaa-1", port: "eth1" }],
    other_ports: 0,
    refused_at: REFUSED_AT,
    ...overrides,
  };
}

const NAME_MAP = new Map([
  ["dev-aaaaaaaa-1", "fw-01"],
  ["dev-bbbbbbbb-2", "fw-02"],
]);
// The Wiring tab passes the shared name source's label text; words stand for a
// device it has no name for (issue #2141).
const NAMES = (id: string) => NAME_MAP.get(id) ?? "Unknown device";

describe("readWiringRefusal", () => {
  it.each([
    ["null", null],
    ["undefined (an older server leaves the field out)", undefined],
    ["an array", [refusal()]],
    ["a string", "port_claimed"],
    ["a number", 1],
    ["true", true],
  ])("reads %s as no refusal", (_label, value) => {
    expect(readWiringRefusal(value)).toBeNull();
  });

  it("reads a well-formed refusal with every detail", () => {
    expect(readWiringRefusal(refusal({ other_ports: 2 }))).toEqual({
      retrying: true,
      refusedAt: Date.parse(REFUSED_AT),
      details: {
        reason: "port_claimed",
        ports: [{ device_id: "dev-aaaaaaaa-1", port: "eth1" }],
        otherPorts: 2,
      },
    });
  });

  it.each(["port_claimed", "device_not_in_reservation", "topology_gone", "other"])("keeps the known reason %s", (reason) => {
    expect(readWiringRefusal(refusal({ reason }))?.details?.reason).toBe(reason);
  });

  it.each(["vlan_exhausted", "", "toString", "__proto__"])("reads the unknown reason %j as other", (reason) => {
    expect(readWiringRefusal(refusal({ reason }))?.details?.reason).toBe("other");
  });

  it.each([
    ["a reason that is not a string", { reason: 7 }],
    ["a reason that is an object", { reason: { text: "port_claimed" } }],
    ["retrying that is not a boolean", { retrying: "true" }],
    ["retrying missing", { retrying: undefined }],
    ["ports that is not a list", { ports: "eth1" }],
    ["a port entry that is null", { ports: [null] }],
    ["a port whose name is an object", { ports: [{ device_id: "d", port: { name: "eth1" } }] }],
    ["a port without a device id", { ports: [{ port: "eth1" }] }],
    ["other_ports negative", { other_ports: -1 }],
    ["other_ports fractional", { other_ports: 1.5 }],
    ["other_ports a string", { other_ports: "2" }],
    ["other_ports missing", { other_ports: undefined }],
  ])("still says wiring was refused, without details, for %s", (_label, overrides) => {
    const shown = readWiringRefusal(refusal(overrides));
    expect(shown).not.toBeNull();
    expect(shown?.details).toBeNull();
  });

  it("does not read fields the object only inherits", () => {
    const inherited = Object.create(refusal()) as object;
    const shown = readWiringRefusal(inherited);
    expect(shown).toEqual({ retrying: false, refusedAt: Number.NaN, details: null });
  });

  it("says retrying only for the boolean true", () => {
    expect(readWiringRefusal(refusal({ retrying: false }))?.retrying).toBe(false);
    expect(readWiringRefusal(refusal({ retrying: "true" }))?.retrying).toBe(false);
    expect(readWiringRefusal(refusal({ retrying: 1 }))?.retrying).toBe(false);
    // A malformed refusal the server says it retries still refreshes.
    expect(readWiringRefusal(refusal({ ports: null }))?.retrying).toBe(true);
  });

  it("dates the refusal NaN when refused_at is missing or does not parse", () => {
    expect(readWiringRefusal(refusal({ refused_at: undefined }))?.refusedAt).toBeNaN();
    expect(readWiringRefusal(refusal({ refused_at: "soon" }))?.refusedAt).toBeNaN();
    // refused_at is not rendered, so a bad one keeps the details.
    expect(readWiringRefusal(refusal({ refused_at: "soon" }))?.details).not.toBeNull();
  });
});

describe("shownWiringRefusal", () => {
  it("shows the refusal of an ACTIVE reservation", () => {
    expect(shownWiringRefusal({ status: "ACTIVE", wiring_refusal: refusal() as never })).not.toBeNull();
  });

  it.each(RESERVATION_STATUSES.filter((s) => s !== "ACTIVE"))("shows nothing for a %s reservation", (status) => {
    expect(shownWiringRefusal({ status, wiring_refusal: refusal() as never })).toBeNull();
  });

  it("shows nothing for an ACTIVE reservation without one", () => {
    expect(shownWiringRefusal({ status: "ACTIVE", wiring_refusal: null })).toBeNull();
    expect(shownWiringRefusal({ status: "ACTIVE" })).toBeNull();
  });
});

describe("the refusal's sentences", () => {
  it("names one held port by its device name", () => {
    expect(heldPortsSentence([{ device_id: "dev-aaaaaaaa-1", port: "eth1" }], NAMES)).toBe(
      "Port eth1 on fw-01 is in use by another active booking.",
    );
  });

  it("names several held ports", () => {
    expect(
      heldPortsSentence(
        [
          { device_id: "dev-aaaaaaaa-1", port: "eth1" },
          { device_id: "dev-bbbbbbbb-2", port: "eth2" },
        ],
        NAMES,
      ),
    ).toBe("Ports eth1 on fw-01 and eth2 on fw-02 are in use by other active bookings.");
  });

  it("writes the words the lookup gives for a device it cannot name, never the id (issue #2141)", () => {
    const sentence = heldPortsSentence([{ device_id: "0123456789abcdef", port: "eth1" }], NAMES);
    expect(sentence).toBe("Port eth1 on Unknown device is in use by another active booking.");
    expect(sentence).not.toContain("01234567");
  });

  it("names at most the limit and counts the rest", () => {
    const ports = Array.from({ length: WIRING_REFUSAL_PORT_LIST_LIMIT + 2 }, (_, i) => ({
      device_id: "dev-aaaaaaaa-1",
      port: `eth${i}`,
    }));
    const sentence = heldPortsSentence(ports, NAMES)!;
    expect(sentence).toContain(`eth${WIRING_REFUSAL_PORT_LIST_LIMIT - 1} on fw-01, and 2 more are in use`);
    expect(sentence).not.toContain(`eth${WIRING_REFUSAL_PORT_LIST_LIMIT} `);
  });

  it("says nothing of held ports when none is listed", () => {
    expect(heldPortsSentence([], NAMES)).toBeNull();
  });

  it("counts the held ports it does not name, singular and plural", () => {
    expect(otherPortsSentence(0, false)).toBeNull();
    expect(otherPortsSentence(0, true)).toBeNull();
    expect(otherPortsSentence(1, false)).toBe("1 port this wiring needs is in use by another active booking.");
    expect(otherPortsSentence(3, false)).toBe("3 ports this wiring needs are in use by other active bookings.");
  });

  it("calls them other ports after a sentence that names ports", () => {
    expect(otherPortsSentence(1, true)).toBe("1 other port this wiring needs is in use by another active booking.");
    expect(otherPortsSentence(3, true)).toBe("3 other ports this wiring needs are in use by other active bookings.");
    expect(
      refusalCauseSentences(
        { reason: "port_claimed", ports: [{ device_id: "dev-aaaaaaaa-1", port: "eth1" }], otherPorts: 2 },
        NAMES,
      ),
    ).toEqual([
      "Port eth1 on fw-01 is in use by another active booking.",
      "2 other ports this wiring needs are in use by other active bookings.",
    ]);
  });

  it("gives each reason its cause", () => {
    const details = (reason: WiringRefusalReason, otherPorts = 0) => ({
      reason,
      ports: [] as { device_id: string; port: string }[],
      otherPorts,
    });
    expect(refusalCauseSentences(details("device_not_in_reservation"), NAMES)).toEqual([
      "The topology uses a device that is not in this reservation.",
    ]);
    expect(refusalCauseSentences(details("topology_gone"), NAMES)).toEqual([
      "The topology this reservation was booked from was deleted.",
    ]);
    expect(refusalCauseSentences(details("other"), NAMES)).toEqual(["The topology could not be wired as drawn."]);
    expect(refusalCauseSentences(details("port_claimed"), NAMES)).toEqual([
      "A port this wiring needs is in use by another active booking.",
    ]);
    expect(refusalCauseSentences(details("port_claimed", 2), NAMES)).toEqual([
      "2 ports this wiring needs are in use by other active bookings.",
    ]);
  });

  it("says HERD tries again while it retries, and the recovery when it does not", () => {
    const shown = (retrying: boolean, reason: WiringRefusalReason) =>
      ({ retrying, refusedAt: 0, details: { reason, ports: [], otherPorts: 0 } });
    expect(refusalNextSentences(shown(true, "port_claimed"))).toEqual([
      "HERD keeps trying in the background.",
      "When the ports this wiring needs are free, HERD starts setting it up by itself and this notice goes away.",
      "You have nothing to do.",
    ]);
    // A refusal the server does not retry promises nothing of the kind.
    for (const reason of ["port_claimed", "device_not_in_reservation", "topology_gone", "other"] as const) {
      const text = refusalNextSentences(shown(false, reason)).join(" ");
      expect(text).not.toContain("by itself and this notice goes away");
      expect(text).not.toContain("You have nothing to do.");
    }
    expect(refusalNextSentences(shown(false, "other"))).toEqual([
      "HERD does not keep trying by itself.",
      "To fix it, correct the topology and save it, then open this reservation's Wiring tab again.",
      "If this notice stays, release this reservation and book again.",
    ]);
    expect(refusalNextSentences(shown(false, "topology_gone"))).toEqual([
      "HERD does not keep trying by itself.",
      "Release this reservation and book again from another topology.",
    ]);
    expect(refusalNextSentences(shown(false, "device_not_in_reservation"))).toEqual([
      "HERD does not keep trying by itself.",
      "To fix it, add the missing device with Edit Resources, then open this reservation's Wiring tab again.",
      "Or release this reservation and book again with every device the topology uses.",
    ]);
    // A port claim the server does not retry (a reservation with no topology,
    // whose fork the tab never reads) has only the new booking.
    expect(refusalNextSentences(shown(false, "port_claimed"))).toEqual([
      "HERD does not keep trying by itself.",
      "To try again, release this reservation and book again.",
    ]);
  });
});
