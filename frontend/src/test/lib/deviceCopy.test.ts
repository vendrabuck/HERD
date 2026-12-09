// Unit tests for Duplicate's field data and toast text (issue #1827,
// INV-LIST-20): src/lib/deviceCopy.ts.
import { describe, expect, it } from "vitest";
import {
  COPY_ENTRIES_SHOWN,
  COPY_KEYS_SHOWN,
  COPY_LIST_MAX_LENGTH,
  COPY_WITHHELD_TEXT,
  copyOutcomeText,
  copySections,
  droppedKeysText,
  fieldDataForCopy,
  portFailuresText,
  portsForCopy,
  UnreadablePortsError,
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

// Operator text in the toast (port names, keys, a port's reason) is isolated (CONVENTIONS,
// Toasts): written out here with escapes, never through the product's helper.
const FSI = "\u2068";
const PDI = "\u2069";
const RLO = "\u202E";
const iso = (text: string) => `${FSI}${text}${PDI}`;

/** True when every isolate `text` opens is closed, paired as the bidi algorithm pairs them. */
function isolatesClosed(text: string): boolean {
  let open = 0;
  for (const point of Array.from(text)) {
    if (point === "\u2066" || point === "\u2067" || point === FSI) open++;
    else if (point === PDI && open > 0) open--;
  }
  return open === 0;
}

describe("Duplicate toast text (issue #1827)", () => {
  it("names at most COPY_KEYS_SHOWN keys per entry and COPY_ENTRIES_SHOWN entries", () => {
    expect(COPY_KEYS_SHOWN).toBe(3);
    expect(COPY_ENTRIES_SHOWN).toBe(3);
    expect(droppedKeysText([{ port: null, keys: ["a", "b", "c"] }])).toBe(
      `the device: ${iso("a")}, ${iso("b")}, ${iso("c")}`,
    );
    expect(droppedKeysText([{ port: null, keys: ["a", "b", "c", "d", "e"] }])).toBe(
      `the device: ${iso("a")}, ${iso("b")}, ${iso("c")}, and 2 more`,
    );
    const four = ["p1", "p2", "p3", "p4"].map((p) => ({ port: p, keys: ["k"] }));
    const three = `port ${iso("p1")}: ${iso("k")}; port ${iso("p2")}: ${iso("k")}; port ${iso("p3")}: ${iso("k")}`;
    expect(droppedKeysText(four.slice(0, 3))).toBe(three);
    expect(droppedKeysText(four)).toBe(`${three}; and 1 more`);
  });

  it("isolates each port name and key, so a direction control in one reorders nothing after it", () => {
    const name = `eth${RLO}0`;
    const key = `k${RLO}ey`;
    expect(droppedKeysText([{ port: name, keys: [key] }])).toBe(`port ${iso(name)}: ${iso(key)}`);
    expect(portFailuresText([{ name, reason: "Unknown fields: x" }])).toBe(`${iso(name)} (${iso("Unknown fields: x")})`);
    expect(
      copyOutcomeText({
        portCount: 2,
        failures: [{ name, reason: "r" }],
        dropped: [{ port: null, keys: [key] }],
        sourceWithheld: false,
      }),
    ).toBe(
      `Device duplicated, but 1 of 2 port(s) failed to copy: ${iso(name)} (${iso("r")}). ` +
        `Values with no template field were left out: the device: ${iso(key)}.`,
    );
  });

  it("cuts a list longer than COPY_LIST_MAX_LENGTH characters, counting code points", () => {
    const long = "\u{1D11E}".repeat(400);
    const text = droppedKeysText([{ port: long, keys: ["k"] }]);
    expect(Array.from(text)).toHaveLength(COPY_LIST_MAX_LENGTH);
    expect(text.endsWith(`${PDI}...`)).toBe(true);
    const fits = "x".repeat(COPY_LIST_MAX_LENGTH - "port : ".length - 4 - 1);
    expect(droppedKeysText([{ port: fits, keys: ["k"] }])).toBe(`port ${iso(fits)}: ${iso("k")}`);
    const failure = portFailuresText([{ name: long, reason: "r" }]);
    expect(Array.from(failure)).toHaveLength(COPY_LIST_MAX_LENGTH);
  });

  it.each([
    ["a port name", [{ port: `${RLO}${"n".repeat(400)}`, keys: ["k"] }], 1],
    ["a key", [{ port: null, keys: [`${RLO}${"n".repeat(400)}`] }], 1],
    ["a name that opens isolates of its own", [{ port: `\u2067\u2066${"n".repeat(400)}`, keys: ["k"] }], 3],
    // `isolated` drops the name's two stray U+2069s (issue #1841), so the cut
    // falls inside the isolate around the name and closes that one.
    ["a name that closes more than it opens", [{ port: `${PDI}${PDI}${"n".repeat(400)}`, keys: ["k"] }], 1],
  ])("closes every isolate a cut inside %s leaves open, within COPY_LIST_MAX_LENGTH", (_kind, entries, closers) => {
    const text = droppedKeysText(entries);
    expect(Array.from(text)).toHaveLength(COPY_LIST_MAX_LENGTH);
    expect(text.endsWith(`n${PDI.repeat(closers)}...`)).toBe(true);
    expect(isolatesClosed(text)).toBe(true);
  });

  it("closes the isolate a cut leaves open in the port failures list", () => {
    const text = portFailuresText([{ name: `${RLO}${"n".repeat(400)}`, reason: "r" }]);
    expect(Array.from(text)).toHaveLength(COPY_LIST_MAX_LENGTH);
    expect(text.endsWith(`${PDI}...`)).toBe(true);
    expect(isolatesClosed(text)).toBe(true);
  });

  it("adds no closer when the cut falls outside every isolate", () => {
    // The first entry is 296 points (6 for the name, 2 for " (", 287 for the
    // reason, 1 for ")"), so the cut after COPY_LIST_MAX_LENGTH - 3 = 297
    // points falls on the "; " after it, outside every isolate.
    const reason = "r".repeat(285);
    const text = portFailuresText([
      { name: "eth0", reason },
      { name: "eth1", reason: "s" },
    ]);
    expect(text).toBe(`${iso("eth0")} (${iso(reason)});...`);
    expect(Array.from(text)).toHaveLength(COPY_LIST_MAX_LENGTH);
  });

  it("closes the reason's isolate, and every one it opened, when the cut falls inside it", () => {
    const text = portFailuresText([{ name: "eth0", reason: `\u2067${"n".repeat(400)}` }]);
    expect(Array.from(text)).toHaveLength(COPY_LIST_MAX_LENGTH);
    expect(text.startsWith(`${iso("eth0")} (${FSI}\u2067n`)).toBe(true);
    expect(text.endsWith(`n${PDI}${PDI}...`)).toBe(true);
    expect(isolatesClosed(text)).toBe(true);
  });

  it.each([
    ["a U+202E", "Unknown fields: a\u202E-b", "Unknown fields: a\u202E-b"],
    ["a stray U+2069", "Unknown fields: a\u2069\u202E-b", "Unknown fields: a\u202E-b"],
    ["an unmatched U+2067", "Unknown fields: \u05D0\u2067x", "Unknown fields: \u05D0\u2067x\u2069"],
    ["a U+2029", "Unknown fields: a\u2029\u202E-b", "Unknown fields: a \u202E-b"],
  ])("isolates a port's reason holding %s, so it reorders nothing after it (issue #1841)", (_kind, reason, held) => {
    const text = copyOutcomeText({
      portCount: 2,
      failures: [{ name: "eth0", reason }],
      dropped: [{ port: null, keys: ["x"] }],
      sourceWithheld: false,
    });
    expect(text).toBe(
      `Device duplicated, but 1 of 2 port(s) failed to copy: ${iso("eth0")} (${iso(held)}). ` +
        `Values with no template field were left out: the device: ${iso("x")}.`,
    );
    expect(isolatesClosed(text)).toBe(true);
  });

  it("names each refused port with its reason, at most COPY_ENTRIES_SHOWN", () => {
    const failures = ["a", "b", "c", "d", "e"].map((name) => ({ name, reason: `no ${name}` }));
    expect(portFailuresText(failures.slice(0, 1))).toBe(`${iso("a")} (${iso("no a")})`);
    expect(portFailuresText(failures)).toBe(
      `${iso("a")} (${iso("no a")}); ${iso("b")} (${iso("no b")}); ${iso("c")} (${iso("no c")}); and 2 more`,
    );
  });

  it.each([
    [{ portCount: 0, failures: [], dropped: [], sourceWithheld: false }, "Device duplicated"],
    [{ portCount: 2, failures: [], dropped: [], sourceWithheld: false }, "Device duplicated with 2 port(s)"],
    [
      { portCount: 0, failures: [], dropped: [{ port: null, keys: ["x"] }], sourceWithheld: false },
      `Device duplicated. Values with no template field were left out: the device: ${iso("x")}.`,
    ],
    [
      { portCount: 2, failures: [], dropped: [{ port: "eth0", keys: ["x", "y"] }], sourceWithheld: false },
      `Device duplicated with 2 port(s). Values with no template field were left out: port ${iso("eth0")}: ${iso("x")}, ${iso("y")}.`,
    ],
    [
      { portCount: 3, failures: [{ name: "eth1", reason: "Required field missing: speed" }], dropped: [], sourceWithheld: false },
      `Device duplicated, but 1 of 3 port(s) failed to copy: ${iso("eth1")} (${FSI}Required field missing: speed${PDI}).`,
    ],
    [
      {
        portCount: 3,
        failures: [{ name: "eth1", reason: "Unknown fields: z" }],
        dropped: [{ port: null, keys: ["x"] }],
        sourceWithheld: false,
      },
      `Device duplicated, but 1 of 3 port(s) failed to copy: ${iso("eth1")} (${FSI}Unknown fields: z${PDI}). ` +
        `Values with no template field were left out: the device: ${iso("x")}.`,
    ],
  ])("words outcome %# as its toast text", (outcome, text) => {
    expect(copyOutcomeText(outcome)).toBe(text);
  });
});

// A source answered with field_data_withheld true (INV-DEV-19) is copied from the
// answered field_data, which lacks the withheld keys, so the toast ends with the
// page's own fixed sentence (INV-LIST-20, INV-DEV-20).
describe("Duplicate toast text for a source with field data withheld (issue #1856)", () => {
  const WITHHELD = "Values nested too deeply to show were not copied.";
  // Built here, not in the table: the spec drift guard reads a title after at most
  // one level of nested parentheses in the table.
  const REFUSED = `${iso("eth1")} (${iso("r")})`;

  it("is the page's own fixed sentence", () => {
    expect(COPY_WITHHELD_TEXT).toBe(WITHHELD);
  });

  it.each([
    [{ portCount: 0, failures: [], dropped: [] }, `Device duplicated. ${WITHHELD}`],
    [{ portCount: 2, failures: [], dropped: [] }, `Device duplicated with 2 port(s). ${WITHHELD}`],
    [
      { portCount: 2, failures: [], dropped: [{ port: "eth0", keys: ["x"] }] },
      `Device duplicated with 2 port(s). Values with no template field were left out: port ${iso("eth0")}: ${iso("x")}. ${WITHHELD}`,
    ],
    [
      { portCount: 3, failures: [{ name: "eth1", reason: "r" }], dropped: [] },
      `Device duplicated, but 1 of 3 port(s) failed to copy: ${REFUSED}. ${WITHHELD}`,
    ],
    [
      { portCount: 3, failures: [{ name: "eth1", reason: "r" }], dropped: [{ port: null, keys: ["x"] }] },
      `Device duplicated, but 1 of 3 port(s) failed to copy: ${REFUSED}. ` +
        `Values with no template field were left out: the device: ${iso("x")}. ${WITHHELD}`,
    ],
  ])("words outcome %# with the sentence last", (outcome, text) => {
    expect(copyOutcomeText({ ...outcome, sourceWithheld: true })).toBe(text);
  });

  it("closes every isolate a cut list leaves open before the sentence", () => {
    const longName = `${RLO}${"n".repeat(400)}`;
    const failures = [{ name: longName, reason: "r" }];
    const dropped = [{ port: longName, keys: ["k"] }];
    const text = copyOutcomeText({ portCount: 2, failures, dropped, sourceWithheld: true });
    expect(text).toBe(
      `Device duplicated, but 1 of 2 port(s) failed to copy: ${portFailuresText(failures)}. ` +
        `Values with no template field were left out: ${droppedKeysText(dropped)}. ${WITHHELD}`,
    );
    expect(portFailuresText(failures).endsWith(`n${PDI}...`)).toBe(true);
    expect(droppedKeysText(dropped).endsWith(`n${PDI}...`)).toBe(true);
    expect(isolatesClosed(text)).toBe(true);
  });
});

describe("the answers a copy reads (issue #1827 review)", () => {
  const FIELD = { key: "speed", label: "Speed", type: "string" };

  it("reads the sections of a template-shaped answer", () => {
    const sections = [{ name: "Link", fields: [FIELD] }, { name: "No fields key" }];
    expect(copySections({ id: "t", sections })).toBe(sections);
    expect(copySections({ id: "t", sections: [] })).toEqual([]);
  });

  it.each([
    ["no answer", null],
    ["a list", [{ name: "S", fields: [FIELD] }]],
    ["no sections", { id: "t" }],
    ["null sections", { id: "t", sections: null }],
    ["sections that are an object", { id: "t", sections: { name: "S", fields: [FIELD] } }],
    ["a null section", { id: "t", sections: [null] }],
    ["a string section", { id: "t", sections: ["S"] }],
    ["a list section", { id: "t", sections: [[FIELD]] }],
    ["fields that are not a list", { id: "t", sections: [{ name: "S", fields: FIELD }] }],
    ["a null field", { id: "t", sections: [{ name: "S", fields: [FIELD, null] }] }],
    ["a field with no key", { id: "t", sections: [{ name: "S", fields: [{ label: "L", type: "string" }] }] }],
    ["a field whose key is not a string", { id: "t", sections: [{ name: "S", fields: [{ key: 5 }] }] }],
  ])("reads an answer with %s as unreadable (null)", (_kind, answer) => {
    expect(copySections(answer)).toBeNull();
  });

  const PORT = { id: "p1", name: "eth0", template_id: "pt-1", field_data: { speed: "1G" } };

  it("passes a list of ports through", () => {
    const ports = [PORT, { ...PORT, id: "p2", name: "eth1", field_data: {} }];
    expect(portsForCopy(ports)).toBe(ports);
    expect(portsForCopy([])).toEqual([]);
  });

  it.each([
    ["no answer", null],
    ["an object", { items: [PORT] }],
    ["a string", "eth0"],
    ["a null port", [PORT, null]],
    ["a port with no name", [{ ...PORT, name: undefined }]],
    ["a port whose name is not a string", [{ ...PORT, name: 7 }]],
    ["a port whose template id is not a string", [{ ...PORT, template_id: null }]],
    ["a port whose field data is null", [{ ...PORT, field_data: null }]],
    ["a port whose field data is a list", [{ ...PORT, field_data: ["1G"] }]],
  ])("refuses a ports answer with %s", (_kind, answer) => {
    expect(() => portsForCopy(answer)).toThrow(UnreadablePortsError);
  });
});
