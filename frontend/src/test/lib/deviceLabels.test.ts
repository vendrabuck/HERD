import { describe, expect, it } from "vitest";
import {
  HIDDEN_DEVICE_LABEL,
  LOADING_NAME_LABEL,
  SWITCH_NAME_UNAVAILABLE_LABEL,
  reservationDeviceLabel,
  wiringSwitchLabel,
  type DeviceNameState,
} from "@/lib/deviceLabels";
import { UNKNOWN_DEVICE_LABEL, UNNAMED_DEVICE_LABEL } from "@/lib/canvasValues";

// Issue #2139, WIRE-STATUS-13: the Wiring tab names a row's switch from the row,
// then the viewer's name map, then a fixed label; never from its id.
describe("wiringSwitchLabel", () => {
  const ID = "7171ba23-0000-4000-8000-000000000001";
  const MAP = new Map([[ID, "from-the-map"]]);

  it("takes the row's name first", () => {
    expect(wiringSwitchLabel("core-sw-01", ID, MAP)).toEqual({ text: "core-sw-01", named: true });
  });

  it("takes the map's name when the row has none", () => {
    expect(wiringSwitchLabel(null, ID, MAP)).toEqual({ text: "from-the-map", named: true });
    expect(wiringSwitchLabel(undefined, ID, MAP)).toEqual({ text: "from-the-map", named: true });
  });

  it("treats an empty name on the row as none", () => {
    expect(wiringSwitchLabel("", ID, MAP)).toEqual({ text: "from-the-map", named: true });
  });

  it("treats a name of only white space as none, on the row and in the map", () => {
    for (const blank of [" ", "   ", "\t", " \n "]) {
      expect(wiringSwitchLabel(blank, ID, MAP)).toEqual({ text: "from-the-map", named: true });
      expect(wiringSwitchLabel(blank, ID, new Map([[ID, blank]]))).toEqual({
        text: SWITCH_NAME_UNAVAILABLE_LABEL,
        named: false,
      });
    }
  });

  it("shows a name exactly as given, never trimmed", () => {
    const padded = "  core sw 01 \t";
    expect(wiringSwitchLabel(padded, ID, MAP)).toEqual({ text: padded, named: true });
    expect(wiringSwitchLabel(null, ID, new Map([[ID, padded]]))).toEqual({
      text: padded,
      named: true,
    });
  });

  it("says the name is unavailable when neither has it", () => {
    const unnamed = { text: SWITCH_NAME_UNAVAILABLE_LABEL, named: false };
    expect(wiringSwitchLabel(null, ID, new Map())).toEqual(unnamed);
    expect(wiringSwitchLabel(undefined, ID, undefined)).toEqual(unnamed);
    expect(wiringSwitchLabel("", ID, new Map([[ID, ""]]))).toEqual(unnamed);
  });

  it("never answers any part of the id", () => {
    for (const label of [
      wiringSwitchLabel(null, ID, undefined),
      wiringSwitchLabel(null, ID, new Map([["other", "x"]])),
    ]) {
      expect(label.text).not.toContain(ID.slice(0, 8));
    }
  });

  it("the label is words", () => {
    expect(SWITCH_NAME_UNAVAILABLE_LABEL).toBe("Switch name unavailable");
  });
});

// Issue #2141: a reservation screen's label for a device, from what the shared
// name source knows of it; words where no name can be had, never the id.
describe("reservationDeviceLabel", () => {
  it.each([true, false])("shows the name as given (admin %s)", (isAdmin) => {
    expect(reservationDeviceLabel({ kind: "named", name: " core sw " }, isAdmin)).toEqual({
      text: " core sw ",
      named: true,
    });
  });

  it.each([true, false])("says Loading name while a read is out (admin %s)", (isAdmin) => {
    expect(reservationDeviceLabel({ kind: "pending" }, isAdmin)).toEqual({
      text: LOADING_NAME_LABEL,
      named: false,
    });
  });

  it("says Hidden device to a non-admin and Unknown device to an admin for an id the batch read answered without", () => {
    expect(reservationDeviceLabel({ kind: "withheld" }, false)).toEqual({
      text: HIDDEN_DEVICE_LABEL,
      named: false,
    });
    expect(reservationDeviceLabel({ kind: "withheld" }, true)).toEqual({
      text: UNKNOWN_DEVICE_LABEL,
      named: false,
    });
  });

  it.each([true, false])("says Unknown device when no name could be had (admin %s)", (isAdmin) => {
    expect(reservationDeviceLabel({ kind: "failed" }, isAdmin)).toEqual({
      text: UNKNOWN_DEVICE_LABEL,
      named: false,
    });
  });

  it.each([true, false])("says Unnamed device for a device returned with no name (admin %s)", (isAdmin) => {
    expect(reservationDeviceLabel({ kind: "unnamed" }, isAdmin)).toEqual({
      text: UNNAMED_DEVICE_LABEL,
      named: false,
    });
  });

  // Issue #2150 (RES-VIEW-10): the name the reservation kept stands in only where
  // the reads have no name for the device to give.
  const KEPT_CASES: [DeviceNameState, string][] = [
    [{ kind: "named", name: "fw-now" }, "fw-now"],
    [{ kind: "pending" }, LOADING_NAME_LABEL],
    [{ kind: "unnamed" }, UNNAMED_DEVICE_LABEL],
    [{ kind: "withheld" }, "fw-kept"],
    [{ kind: "failed" }, "fw-kept"],
  ];
  it.each(KEPT_CASES)("with a kept name, %j reads %s, for either role", (state, text) => {
    for (const isAdmin of [true, false]) {
      expect(reservationDeviceLabel(state, isAdmin, "fw-kept").text).toBe(text);
    }
  });

  it("a kept name of only white space is none", () => {
    expect(reservationDeviceLabel({ kind: "withheld" }, true, " ")).toEqual({
      text: UNKNOWN_DEVICE_LABEL,
      named: false,
    });
  });

  it("the words are fixed", () => {
    expect(UNNAMED_DEVICE_LABEL).toBe("Unnamed device");
    expect(LOADING_NAME_LABEL).toBe("Loading name");
    expect(HIDDEN_DEVICE_LABEL).toBe("Hidden device");
    expect(UNKNOWN_DEVICE_LABEL).toBe("Unknown device");
  });
});
