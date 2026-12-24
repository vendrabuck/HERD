import { describe, expect, it } from "vitest";
import {
  accountLabel,
  adminReservationLabel,
  deletedSecretText,
  groupLabel,
  listedDeviceLabel,
  ownerLabel,
  deviceTemplateLabel,
  resolvedDeviceLabel,
  resolvedGroupLabel,
  secretLabel,
  templateLabel,
  topologyLabel,
  userLabel,
  type NameLabel,
} from "@/lib/nameLabels";

// Issue #2152: one helper per kind of thing for the words where a name belongs.
const ID = "5c1fa0de-1111-4222-8333-444455556666";
const words = (text: string): NameLabel => ({ text, named: false });

const KINDS: Array<
  [string, (list: { data?: never; isError: boolean }) => NameLabel, { missing: string; failed: string }]
> = [
  ["group", (l) => groupLabel(ID, l), { missing: "Deleted group", failed: "Unknown group" }],
  ["user", (l) => userLabel(ID, l), { missing: "Unknown user", failed: "Unknown user" }],
  ["account", (l) => accountLabel(ID, l), { missing: "Unknown account", failed: "Unknown account" }],
  ["secret", (l) => secretLabel(ID, l), { missing: "Deleted secret 5c1fa0de", failed: "Unknown secret" }],
  ["template (admin)", (l) => templateLabel(ID, l, true), { missing: "Unknown template", failed: "Unknown template" }],
  ["template (user)", (l) => templateLabel(ID, l, false), { missing: "Hidden template", failed: "Unknown template" }],
];

describe.each(KINDS)("the words for a %s", (_kind, label, expected) => {
  const list = (data: unknown, isError = false) => label({ data: data as never, isError });
  it("names it, and says words for each state without a name", () => {
    expect(list([{ id: ID, name: "n", username: "n" }])).toEqual({ text: "n", named: true });
    expect(list([{ id: ID, name: " ", username: " " }])).toEqual(words("Unnamed"));
    expect(list(undefined)).toEqual(words("Loading name"));
    expect(list(undefined, true)).toEqual(words(expected.failed));
    expect(list([])).toEqual(words(expected.missing));
  });
  it("keeps a name that arrived when a later read fails, and reads a list that is none as failed", () => {
    expect(list([{ id: ID, name: "n", username: "n" }], true)).toEqual({ text: "n", named: true });
    expect(list({ items: [] })).toEqual(words(expected.failed));
  });
});

describe("names from other sources", () => {
  it("a name the server resolved", () => {
    expect(resolvedGroupLabel("g")).toEqual({ text: "g", named: true });
    expect(resolvedGroupLabel(null)).toEqual(words("Deleted group"));
    expect(resolvedGroupLabel("")).toEqual(words("Unnamed"));
    expect(resolvedDeviceLabel("d")).toEqual({ text: "d", named: true });
    expect(resolvedDeviceLabel(null)).toEqual(words("Unknown device"));
    expect(resolvedDeviceLabel(" ")).toEqual(words("Unnamed device"));
  });
  it("the template of a device in an answer that holds every device", () => {
    expect(deviceTemplateLabel({ template_name: "t" })).toEqual({ text: "t", named: true });
    expect(deviceTemplateLabel({ template_name: null })).toEqual(words("No template"));
    expect(deviceTemplateLabel({ template_name: " " })).toEqual(words("Unnamed template"));
    expect(deviceTemplateLabel(undefined)).toEqual(words("Deleted devices"));
  });
  it("a device from an admin's whole listing", () => {
    expect(listedDeviceLabel(ID, { data: new Map([[ID, "d"]]), isError: false })).toEqual({ text: "d", named: true });
    expect(listedDeviceLabel(ID, { data: new Map([[ID, ""]]), isError: false })).toEqual(words("Unnamed device"));
    expect(listedDeviceLabel(ID, { data: new Map(), isError: false })).toEqual(words("Unknown device"));
    expect(listedDeviceLabel(ID, { isError: false })).toEqual(words("Loading name"));
    expect(listedDeviceLabel(ID, { isError: true })).toEqual(words("Unknown device"));
  });
  it("a topology, in the Reservations list's words", () => {
    expect(topologyLabel(ID, { data: new Map([[ID, "t"]]), isError: false })).toEqual({ text: "t", named: true });
    expect(topologyLabel(ID, { data: new Map(), isError: false })).toEqual(words("Deleted topology"));
    expect(topologyLabel(ID, { isError: false })).toEqual(words("Loading"));
    expect(topologyLabel(ID, { isError: true })).toEqual(words("Name not available"));
    expect(topologyLabel("", { isError: false })).toEqual(words("Name not available"));
  });
  it("a reservation by purpose and owner", () => {
    const of = (purpose: string | null, owner_name: string) =>
      adminReservationLabel(ID, { data: new Map([[ID, { purpose, owner_name }]]), isError: false });
    expect(of("soak", "ann")).toEqual({ text: "\u2068soak\u2069 (\u2068ann\u2069)", named: true });
    expect(of(null, "ann")).toEqual({ text: "a reservation of \u2068ann\u2069", named: true });
    expect(of(" ", "")).toEqual(words("Unnamed reservation"));
    expect(adminReservationLabel(ID, { data: new Map(), isError: false })).toEqual(words("Unknown reservation"));
    expect(adminReservationLabel(ID, { isError: false })).toEqual(words("Loading name"));
    expect(adminReservationLabel(ID, { isError: true })).toEqual(words("Unknown reservation"));
  });
  it("a deleted secret keeps its short id beside the words", () => {
    expect(deletedSecretText(ID)).toBe("Deleted secret 5c1fa0de");
  });
});

describe("ownerLabel (issue #2169)", () => {
  it("is the owner's name, or fixed words in the case the sentence needs", () => {
    expect(ownerLabel("alice", true)).toEqual({ text: "alice", named: true });
    expect(ownerLabel("alice", false)).toEqual({ text: "alice", named: true });
    for (const blank of ["", "  ", null, undefined]) {
      expect(ownerLabel(blank, true)).toEqual({ text: "The owner", named: false });
      expect(ownerLabel(blank, false)).toEqual({ text: "the owner", named: false });
    }
  });
});
