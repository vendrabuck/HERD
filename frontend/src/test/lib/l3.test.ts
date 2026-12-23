import { describe, expect, it } from "vitest";
import type { Node } from "@xyflow/react";

import { routeProblemField, routeProblemFields, routeProblemLabel, routingSentence } from "@/lib/l3";
import type { CanvasNodeData, InvalidRoute } from "@/types/topology.types";

// ADR 0014 phase 2 (issue #34) review fix F12: routeProblemLabel's fallback
// to fixed words when the node it names is no longer on the canvas was
// documented (l3.ts's own comment) but had no test. A stale result from a
// prior canvas (or, in principle, a node removed between the validate call
// resolving and this label being rendered) must degrade to words, not
// throw or show the id.
describe("routeProblemLabel", () => {
  function invalidRoute(overrides: Partial<InvalidRoute> = {}): InvalidRoute {
    return {
      node_id: "missing-node",
      device_id: "d-1",
      index: 0,
      reason: "l3_bad_destination",
      detail: null,
      ...overrides,
    };
  }

  it("says Unknown device when the node is absent from the canvas, never its id", () => {
    const nodes: Node<CanvasNodeData>[] = [];
    expect(routeProblemLabel(invalidRoute(), nodes)).toBe("\u2068Unknown device\u2069[0] l3_bad_destination");
  });

  it("renders a switch-level (index null) entry's index as '-'", () => {
    const nodes: Node<CanvasNodeData>[] = [];
    expect(routeProblemLabel(invalidRoute({ index: null, reason: "l3_switch_unattached" }), nodes)).toBe(
      "\u2068Unknown device\u2069[-] l3_switch_unattached",
    );
  });

  it.each([
    ["a stray U+2069", "sw\u2069\u202E-1", "sw\u202E-1"],
    ["an open U+2067", "\u05D0\u2067x", "\u05D0\u2067x\u2069"],
    ["a U+2029", "sw\u2029\u202E-1", "sw \u202E-1"],
  ])("holds a device name with %s inside its isolate, the label around it exact (issue #1854)", (_case, name, shown) => {
    // The stray U+2069 is dropped, a separator is a space, an open isolate is closed.
    const nodes = [{ id: "n-1", position: { x: 0, y: 0 }, data: { device: { name } } }] as unknown as Node<CanvasNodeData>[];
    expect(routeProblemLabel(invalidRoute({ node_id: "n-1" }), nodes)).toBe(`\u2068${shown}\u2069[0] l3_bad_destination`);
  });
});

describe("routingSentence (issue #2152)", () => {
  const id = "3f2b9c1e-1111-4222-8333-444455556666";
  it("puts the switch's name where the route-limit sentence holds its id", () => {
    expect(
      routingSentence(`switch ${id} has 1001 distinct routes; a switch carries at most 1000`, "core-1"),
    ).toBe("switch \u2068core-1\u2069 has 1001 distinct routes; a switch carries at most 1000");
  });
  it("takes a name holding a replacement pattern as text", () => {
    expect(routingSentence(`switch ${id} has 2 x`, "a$&b")).toBe("switch \u2068a$&b\u2069 has 2 x");
  });
  it("leaves every other sentence as it is", () => {
    for (const text of ["'destination' is required", `unexpected key ${id}`, ""]) {
      expect(routingSentence(text, "core-1")).toBe(text);
    }
  });
});

// ADR 0014 addendum X-I (issue #755): each validation reason maps to the route
// field it is ABOUT, so the Routing panel can outline the offending box.
describe("routeProblemField", () => {
  it("maps the two VRF-naming reasons to the virtual router field", () => {
    expect(routeProblemField("l3_unknown_virtual_router")).toBe("virtual_router");
    expect(routeProblemField("l3_interface_outside_virtual_router")).toBe("virtual_router");
  });

  it("maps l3_interface_bound_to_virtual_router to the interface field", () => {
    // This reason fires on a route that names NO VRF: its problem is that the
    // interface is enslaved to one, so the virtual router box is not at fault.
    expect(routeProblemField("l3_interface_bound_to_virtual_router")).toBe("interface");
  });

  it("maps l3_interface_unwired to the interface field (X-K, issue #756)", () => {
    // The route names a physical interface whose port carries no resolved hop,
    // so the Interface box is the one to outline: the destination and next hop
    // may be perfectly fine.
    expect(routeProblemField("l3_interface_unwired")).toBe("interface");
    expect([...routeProblemFields([{ reason: "l3_interface_unwired" }])]).toEqual(["interface"]);
  });

  it("keeps the pre-X-I reasons on their own fields", () => {
    expect(routeProblemField("l3_bad_destination")).toBe("destination");
    expect(routeProblemField("l3_bad_next_hop")).toBe("next_hop");
    expect(routeProblemField("l3_next_hop_unverifiable")).toBe("next_hop");
    expect(routeProblemField("l3_next_hop_outside_interface")).toBe("next_hop");
    expect(routeProblemField("l3_unknown_interface")).toBe("interface");
  });

  it("returns null for a switch-level reason and for anything unknown", () => {
    expect(routeProblemField("l3_switch_unattached")).toBeNull();
    expect(routeProblemField("l3_not_a_router")).toBeNull();
    expect(routeProblemField("l3_malformed")).toBeNull();
    expect(routeProblemField("something_new")).toBeNull();
  });
});

describe("routeProblemFields", () => {
  it("collects every blocking problem's field for one row", () => {
    const fields = routeProblemFields([
      { reason: "l3_unknown_virtual_router" },
      { reason: "l3_bad_destination" },
    ]);
    expect([...fields].sort()).toEqual(["destination", "virtual_router"]);
  });

  it("ignores the informational duplicate reason", () => {
    expect(routeProblemFields([{ reason: "l3_duplicate_route" }]).size).toBe(0);
  });

  it("ignores a reason that maps to no field", () => {
    expect(routeProblemFields([{ reason: "l3_switch_unattached" }]).size).toBe(0);
  });
});
