// Unit tests for Duplicate's field data and toast text (issue #1827,
// INV-LIST-20): src/lib/deviceCopy.ts.
import { describe, expect, it } from "vitest";
import {
  COPY_ENTRIES_SHOWN,
  COPY_KEYS_SHOWN,
  COPY_LIST_MAX_LENGTH,
  copyOutcomeText,
  droppedKeysText,
  fieldDataForCopy,
  portFailuresText,
} from "@/lib/deviceCopy";
import type { SectionDefinition } from "@/types/template.types";

function sections(...keys: string[]): SectionDefinition[] {
  return [{ name: "S", fields: keys.map((key) => ({ key, label: key, type: "string" as const })) }];
}

describe("fieldDataForCopy (issue #1827)", () => {
  // A device stored {host, password, mgmt_ip, site} before its template changed.
  const STORED = { host: "h", password: "p", mgmt_ip: "10.0.0.1", site: "lab-1" };

  it.each([
    ["a field renamed", sections("host", "admin_password", "mgmt_ip", "site"), ["password"]],
    ["a field re-cased", sections("host", "password", "MGMT_IP", "site"), ["mgmt_ip"]],
    ["a field removed", sections("host", "password", "mgmt_ip"), ["site"]],
    ["two changes in two sections", [...sections("host"), ...sections("Password", "site")], ["mgmt_ip", "password"]],
    ["no change", sections("host", "password", "mgmt_ip", "site"), []],
    ["a template with no field", sections(), ["host", "mgmt_ip", "password", "site"]],
    ["a template with no section", [], ["host", "mgmt_ip", "password", "site"]],
  ])("after %s, leaves out exactly the keys the template does not define", (_kind, tmpl, dropped) => {
    const copy = fieldDataForCopy(STORED, tmpl);
    expect(copy.dropped).toEqual(dropped);
    const kept = Object.fromEntries(Object.entries(STORED).filter(([k]) => !dropped.includes(k)));
    expect(copy.fieldData).toEqual(kept);
    // The source's own object is never changed.
    expect(STORED).toEqual({ host: "h", password: "p", mgmt_ip: "10.0.0.1", site: "lab-1" });
  });

  it("leaves out nothing when the template could not be read", () => {
    const copy = fieldDataForCopy(STORED, null);
    expect(copy).toEqual({ fieldData: STORED, dropped: [] });
    expect(copy.fieldData).not.toBe(STORED);
  });

  it("treats a key named like an inherited member as its own key", () => {
    const stored = { constructor: "kept", toString: "dropped" };
    const copy = fieldDataForCopy(stored, sections("constructor"));
    expect(copy.dropped).toEqual(["toString"]);
    expect(Object.keys(copy.fieldData)).toEqual(["constructor"]);
    expect(copy.fieldData.constructor).toBe("kept");
  });
});

describe("Duplicate toast text (issue #1827)", () => {
  it("names at most COPY_KEYS_SHOWN keys per entry and COPY_ENTRIES_SHOWN entries", () => {
    expect(COPY_KEYS_SHOWN).toBe(3);
    expect(COPY_ENTRIES_SHOWN).toBe(3);
    expect(droppedKeysText([{ label: "the device", keys: ["a", "b", "c"] }])).toBe(
      "the device: a, b, c",
    );
    expect(droppedKeysText([{ label: "the device", keys: ["a", "b", "c", "d", "e"] }])).toBe(
      "the device: a, b, c, and 2 more",
    );
    const four = ["p1", "p2", "p3", "p4"].map((p) => ({ label: `port ${p}`, keys: ["k"] }));
    expect(droppedKeysText(four.slice(0, 3))).toBe("port p1: k; port p2: k; port p3: k");
    expect(droppedKeysText(four)).toBe("port p1: k; port p2: k; port p3: k; and 1 more");
  });

  it("cuts a list longer than COPY_LIST_MAX_LENGTH characters, counting code points", () => {
    const long = "\u{1D11E}".repeat(400);
    const text = droppedKeysText([{ label: `port ${long}`, keys: ["k"] }]);
    expect(Array.from(text)).toHaveLength(COPY_LIST_MAX_LENGTH);
    expect(text.endsWith("...")).toBe(true);
    const fits = "x".repeat(COPY_LIST_MAX_LENGTH - "port : k".length);
    expect(droppedKeysText([{ label: `port ${fits}`, keys: ["k"] }])).toBe(`port ${fits}: k`);
    const failure = portFailuresText([{ name: long, reason: "r" }]);
    expect(Array.from(failure)).toHaveLength(COPY_LIST_MAX_LENGTH);
  });

  it("names each refused port with its reason, at most COPY_ENTRIES_SHOWN", () => {
    const failures = ["a", "b", "c", "d", "e"].map((name) => ({ name, reason: `no ${name}` }));
    expect(portFailuresText(failures.slice(0, 1))).toBe("a (no a)");
    expect(portFailuresText(failures)).toBe("a (no a); b (no b); c (no c); and 2 more");
  });

  it.each([
    [{ portCount: 0, failures: [], dropped: [] }, "Device duplicated"],
    [{ portCount: 2, failures: [], dropped: [] }, "Device duplicated with 2 port(s)"],
    [
      { portCount: 0, failures: [], dropped: [{ label: "the device", keys: ["x"] }] },
      "Device duplicated. Values with no template field were left out: the device: x.",
    ],
    [
      { portCount: 2, failures: [], dropped: [{ label: "port eth0", keys: ["x", "y"] }] },
      "Device duplicated with 2 port(s). Values with no template field were left out: port eth0: x, y.",
    ],
    [
      { portCount: 3, failures: [{ name: "eth1", reason: "Required field missing: speed" }], dropped: [] },
      "Device duplicated, but 1 of 3 port(s) failed to copy: eth1 (Required field missing: speed).",
    ],
    [
      {
        portCount: 3,
        failures: [{ name: "eth1", reason: "Unknown fields: z" }],
        dropped: [{ label: "the device", keys: ["x"] }],
      },
      "Device duplicated, but 1 of 3 port(s) failed to copy: eth1 (Unknown fields: z). " +
        "Values with no template field were left out: the device: x.",
    ],
  ])("words outcome %# as its toast text", (outcome, text) => {
    expect(copyOutcomeText(outcome)).toBe(text);
  });
});
