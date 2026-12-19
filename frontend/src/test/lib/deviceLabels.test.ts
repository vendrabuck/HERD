import { describe, expect, it } from "vitest";
import { SWITCH_NAME_UNAVAILABLE_LABEL, wiringSwitchLabel } from "@/lib/deviceLabels";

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
