import { describe, expect, it } from "vitest";
import {
  isStoredCanvas,
  restoreAnswerLostText,
  restoreNotTakenText,
  SAVE_REFUSED_AFTER_LANDING_TEXT,
  SAVE_UNCONFIRMED_TEXT,
  saveUnconfirmedToastId,
  sameJson,
} from "@/lib/topologySaveConflict";

// Issue #1813 (TOPO-UI-11): after a Restore with no usable answer the editor
// compares the stored canvas with the version's as JSON values.
describe("sameJson", () => {
  it("objects are the same whatever their key order, at any depth", () => {
    expect(sameJson({ a: 1, b: { c: [1, { d: 2, e: 3 }] } }, { b: { c: [1, { e: 3, d: 2 }] }, a: 1 })).toBe(true);
  });

  it.each([
    ["a value differs", { a: 1 }, { a: 2 }],
    ["a key is missing", { a: 1, b: 2 }, { a: 1 }],
    ["a key is extra", { a: 1 }, { a: 1, b: undefined }],
    ["array order differs", [1, 2], [2, 1]],
    ["array length differs", [1, 2], [1, 2, 3]],
    ["an array against an object", [1], { 0: 1 }],
    ["null against an object", null, {}],
    ["a number against its text", 1, "1"],
    ["a nested node differs", { nodes: [{ id: "a" }] }, { nodes: [{ id: "b" }] }],
  ])("is false when %s", (_name, a, b) => {
    expect(sameJson(a, b)).toBe(false);
    expect(sameJson(b, a)).toBe(false);
  });

  it("is true for equal primitives, null, and empty containers", () => {
    expect(sameJson(null, null)).toBe(true);
    expect(sameJson("x", "x")).toBe(true);
    expect(sameJson([], [])).toBe(true);
    expect(sameJson({}, {})).toBe(true);
  });
});

// Issue #1865 (TOPO-UI-42): the stored canvas against the one a write sent.
// `tests/integration/test_topology_save_stores_what_was_sent.py` holds cabling to it.
describe("isStoredCanvas", () => {
  const roundTrip = (value: unknown): unknown => JSON.parse(JSON.stringify(value));
  const SENT = {
    nodes: [
      {
        id: "n-1",
        type: undefined,
        position: { x: 0.1 + 0.2, y: -0 },
        data: { device: { id: "d-1", name: "sw \u2068\ud83d\ude80", status: undefined }, l3: { routes: [] } },
      },
    ],
    edges: [{ id: "e-1", source: "n-1", target: "n-2", data: { layer: "L2", pathHopCount: Number.NaN } }],
    selectedEdgeLayer: undefined,
  };

  it("is true for the canvas as its JSON text reads back, undefined keys left out and NaN null", () => {
    expect(isStoredCanvas(roundTrip(SENT), SENT)).toBe(true);
    expect(isStoredCanvas({ edges: [], nodes: [] }, { nodes: [], edges: [] })).toBe(true);
    expect(isStoredCanvas(null, null)).toBe(true);
  });

  it("holds keys a plain copy would lose", () => {
    const canvas = JSON.parse('{"nodes": [], "edges": [], "x": {"__proto__": {"a": 1}, "constructor": 2}}') as object;
    expect(isStoredCanvas(roundTrip(canvas), canvas)).toBe(true);
    expect(isStoredCanvas({ nodes: [], edges: [], x: { constructor: 2 } }, canvas)).toBe(false);
  });

  it.each<[string, unknown]>([
    ["another position", { ...SENT, nodes: [{ ...SENT.nodes[0], position: { x: 0.3, y: 0 } }] }],
    ["a node more", { ...SENT, nodes: [...SENT.nodes, { id: "n-2" }] }],
    ["another device status, which no version counts as a change", { ...SENT, nodes: [{ ...SENT.nodes[0], data: { ...SENT.nodes[0].data, device: { id: "d-1", name: "sw", status: "OFFLINE" } } }] }],
    ["another selected layer", { ...SENT, selectedEdgeLayer: "L1" }],
    ["no canvas", null],
  ])("is false for a stored canvas with %s", (_name, stored) => {
    expect(isStoredCanvas(stored === null ? null : roundTrip(stored), SENT)).toBe(false);
  });

  it("is false for a sent canvas that is no value at all", () => {
    expect(isStoredCanvas(null, undefined)).toBe(false);
  });
});

describe("the lost-answer texts", () => {
  it("say what became of a Save, and hold whatever is on screen by then", () => {
    expect(SAVE_UNCONFIRMED_TEXT).toEqual({
      "not stored":
        "The topology was read again and did not hold this save. The save may be stored after that read, or may have been stored before it and then replaced. It changed nothing on this screen. You can save again: if the topology changed in the meantime, Save says so instead of replacing it.",
      unread:
        "No usable answer came back, so the topology may have been saved, and it could not be read again. The save changed nothing on this screen. You can save again: if the topology changed in the meantime, Save says so instead of replacing it.",
    });
  });

  it("a Save's stands under an id of its topology's own, so another topology's Save leaves it", () => {
    expect(saveUnconfirmedToastId("t-1")).not.toBe(saveUnconfirmedToastId("t-2"));
  });

  it("name the version", () => {
    expect(restoreNotTakenText(4)).toBe(
      "Restore of v4 was not stored when the topology was read again, and it may still be applied. The canvas on screen was not changed; if the restore is applied, Save will say the topology changed instead of replacing it. Open History again to check the version list before restoring v4 again.",
    );
    expect(restoreAnswerLostText(4)).toBe(
      "No usable answer came back, so v4 may have been restored, and the topology could not be read again. The canvas on screen was not changed; if the restore went through, Save will say the topology changed.",
    );
  });
});

// Issue #1887 (TOPO-UI-37): a Save refused after a landing is a toast, worded
// with no operator text.
describe("the late refusal text", () => {
  it("says the Save stored nothing and the canvas was replaced", () => {
    expect(SAVE_REFUSED_AFTER_LANDING_TEXT).toBe(
      "That Save stored nothing; the canvas on screen was replaced before its answer came back.",
    );
  });
});
