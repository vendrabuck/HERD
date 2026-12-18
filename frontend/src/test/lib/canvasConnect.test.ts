import { describe, expect, it } from "vitest";
import type { Node } from "@xyflow/react";
import {
  CONNECT_SELECTED_NONE,
  CONNECT_SELECTED_ONE,
  DEVICE_LESS_NODE_MESSAGE,
  connectSelectedState,
  connectionRefusal,
  facingHandles,
  multiSelectionKey,
  nodeAccessibleName,
  nodeDisplayName,
  nodeKeyboardHelp,
  NODE_KEYBOARD_HELP_READ_ONLY,
} from "@/lib/canvasConnect";
import type { CanvasNodeData } from "@/types/topology.types";
import { UNKNOWN_TEMPLATE_LABEL, UNNAMED_DEVICE_LABEL, UNNAMED_ELEMENT_LABEL } from "@/lib/canvasValues";

function device(id: string, topology: "PHYSICAL" | "CLOUD" = "PHYSICAL", selected = false): Node<CanvasNodeData> {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    selected,
    data: {
      device: { id: `d-${id}`, name: `dev-${id}`, topology_type: topology, status: "AVAILABLE" },
      label: `dev-${id}`,
      topologyType: topology,
    } as CanvasNodeData,
  };
}

function element(id: string, selected = false): Node<CanvasNodeData> {
  return {
    id,
    type: "networkElementNode",
    position: { x: 0, y: 0 },
    selected,
    data: { element: { id: `e-${id}`, element_type: "vlan_segment", label: `VLAN ${id}`, attrs: {} } } as CanvasNodeData,
  };
}

function placeholder(id: string, selected = false): Node<CanvasNodeData> {
  return {
    id,
    type: "dynamicPlaceholderNode",
    position: { x: 0, y: 0 },
    selected,
    data: { templateId: "t", templateName: "Ubuntu VM", templateIcon: null, count: 1 } as CanvasNodeData,
  };
}

function deviceLess(id: string, selected = false): Node<CanvasNodeData> {
  return { id, type: "deviceNode", position: { x: 0, y: 0 }, selected, data: {} as CanvasNodeData };
}

describe("connectionRefusal (issue #1323: one rule for a drag and for Connect selected)", () => {
  it("allows two devices of one topology type and a device with a network element", () => {
    expect(connectionRefusal(device("a"), device("b"))).toBeNull();
    expect(connectionRefusal(device("a"), element("v"))).toBeNull();
    expect(connectionRefusal(element("v"), device("a"))).toBeNull();
  });

  it("refuses a dynamic placeholder on either end, first of all", () => {
    const refusal = {
      message: "Dynamic placeholders have no ports until the reservation activates",
      toastId: "dynamic-placeholder",
    };
    expect(connectionRefusal(placeholder("p"), device("a"))).toEqual(refusal);
    expect(connectionRefusal(device("a"), placeholder("p"))).toEqual(refusal);
    expect(connectionRefusal(placeholder("p"), element("v"))).toEqual(refusal);
  });

  it("refuses two network elements", () => {
    expect(connectionRefusal(element("v"), element("w"))).toEqual({
      message: "Network elements cannot be linked to each other",
      toastId: "element-to-element",
    });
  });

  it("refuses a node with no device, on either end", () => {
    const refusal = { message: DEVICE_LESS_NODE_MESSAGE, toastId: "device-less-node" };
    expect(connectionRefusal(deviceLess("x"), device("a"))).toEqual(refusal);
    expect(connectionRefusal(element("v"), deviceLess("x"))).toEqual(refusal);
    expect(DEVICE_LESS_NODE_MESSAGE).toBe(
      "This node has no device: remove it or replace it with a device from the browser",
    );
  });

  it("refuses two devices of different topology types, naming both", () => {
    expect(connectionRefusal(device("a", "PHYSICAL"), device("b", "CLOUD"))).toEqual({
      message: "Cannot connect PHYSICAL and CLOUD devices: topology types must match",
      toastId: "topology-mismatch",
    });
  });
});

describe("connectSelectedState (issue #1323)", () => {
  it("with nothing selected, asks for two devices", () => {
    expect(connectSelectedState([device("a"), device("b")])).toEqual({ pair: null, note: CONNECT_SELECTED_NONE });
    expect(CONNECT_SELECTED_NONE).toBe("Click a device, then Ctrl-click (Cmd-click on a Mac) a second device to connect them");
  });

  it("with one selected, asks for one more", () => {
    expect(connectSelectedState([device("a", "PHYSICAL", true), device("b")])).toEqual({
      pair: null,
      note: CONNECT_SELECTED_ONE,
    });
    expect(CONNECT_SELECTED_ONE).toBe("Ctrl-click (Cmd-click on a Mac) a second device to connect them");
  });

  it("with three selected, says how many and asks for only two", () => {
    const nodes = [device("a", "PHYSICAL", true), device("b", "PHYSICAL", true), device("c", "PHYSICAL", true)];
    expect(connectSelectedState(nodes)).toEqual({ pair: null, note: "3 selected: select only two to connect" });
  });

  it("with two connectable devices, returns the pair in canvas order and names it", () => {
    const a = device("a", "PHYSICAL", true);
    const b = device("b", "PHYSICAL", true);
    const state = connectSelectedState([device("z"), b, a]);
    expect(state.pair?.map((n) => n.id)).toEqual(["b", "a"]);
    expect(state.note).toBe("Connects dev-b to dev-a");
  });

  it("with a device and a network element, returns the pair", () => {
    const state = connectSelectedState([device("a", "PHYSICAL", true), element("v", true)]);
    expect(state.pair?.map((n) => n.id)).toEqual(["a", "v"]);
    expect(state.note).toBe("Connects dev-a to VLAN v");
  });

  it("with two selected that the drag would refuse, gives the drag's refusal as the reason", () => {
    expect(connectSelectedState([device("a", "PHYSICAL", true), device("b", "CLOUD", true)])).toEqual({
      pair: null,
      note: "Cannot connect PHYSICAL and CLOUD devices: topology types must match",
    });
    expect(connectSelectedState([device("a", "PHYSICAL", true), placeholder("p", true)]).note).toBe(
      "Dynamic placeholders have no ports until the reservation activates",
    );
    expect(connectSelectedState([element("v", true), element("w", true)]).note).toBe(
      "Network elements cannot be linked to each other",
    );
    expect(connectSelectedState([device("a", "PHYSICAL", true), deviceLess("x", true)]).note).toBe(
      DEVICE_LESS_NODE_MESSAGE,
    );
  });
});

describe("node keyboard naming and help (issue #1323)", () => {
  it("names every node type for the focusable wrapper", () => {
    expect(nodeAccessibleName(device("a"))).toBe("Device dev-a");
    expect(nodeAccessibleName(element("v"))).toBe("Network element VLAN v");
    expect(nodeAccessibleName(placeholder("p"))).toBe("Dynamic placeholder Ubuntu VM");
    expect(nodeAccessibleName(deviceLess("x"))).toBe("Unknown device");
  });

  it("uses Meta on macOS and Control elsewhere, as React Flow does", () => {
    expect(multiSelectionKey("Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0)")).toBe("Meta");
    expect(multiSelectionKey("Mozilla/5.0 (X11; Linux x86_64)")).toBe("Control");
    expect(multiSelectionKey("Mozilla/5.0 (Windows NT 10.0; Win64; x64)")).toBe("Control");
    // React Flow's isMacOs is `userAgent.indexOf("Mac") >= 0`, so an iPhone
    // or iPad user agent ("like Mac OS X") counts as macOS too.
    expect(multiSelectionKey("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X)")).toBe("Meta");
  });

  it("describes selecting a second node with the key React Flow listens for", () => {
    expect(nodeKeyboardHelp("Control")).toBe(
      "Press Enter or Space to select this node. Hold Control and press Enter to add it to the selection, or to take it out. " +
        "Arrow keys move a selected node. Press Delete to remove it and Escape to cancel.",
    );
    expect(nodeKeyboardHelp("Meta")).toContain(
      "Hold Command and press Enter to add it to the selection, or to take it out.",
    );
  });

  it("the read-only help promises no key that a read-only canvas ignores", () => {
    expect(NODE_KEYBOARD_HELP_READ_ONLY).toBe(
      "This canvas is read-only: its nodes cannot be selected, moved, or removed.",
    );
    for (const promise of ["Enter", "Space", "Arrow", "Delete", "Escape", "Control", "Command"]) {
      expect(NODE_KEYBOARD_HELP_READ_ONLY).not.toContain(promise);
    }
  });
});

describe("facingHandles (issue #1323: a Connect selected line joins facing sides)", () => {
  // Unmeasured nodes count at the nominal 160 by 110, so the centre of a node
  // at (x, y) is (x + 80, y + 55); placing both at the same size makes the
  // centre difference equal the position difference.
  function at(node: Node<CanvasNodeData>, x: number, y: number): Node<CanvasNodeData> {
    return { ...node, position: { x, y } };
  }

  it.each<[string, unknown]>([
    ["null", null],
    ["absent", undefined],
    ["text coordinates", { x: "300", y: "0" }],
  ])("reads a stored position of %s as React Flow draws it, at the origin (issue #1784)", (_name, position) => {
    const stored = { ...device("a"), position } as unknown as Node<CanvasNodeData>;
    expect(facingHandles(stored, at(device("b"), 300, 40))).toEqual({ sourceHandle: "right", targetHandle: "left" });
    expect(facingHandles(at(device("b"), 0, -300), stored)).toEqual({ sourceHandle: "bottom", targetHandle: "top" });
  });

  it("target to the right: source right, target left", () => {
    expect(facingHandles(at(device("a"), 0, 0), at(device("b"), 300, 40))).toEqual({
      sourceHandle: "right",
      targetHandle: "left",
    });
  });

  it("target to the left: source left, target right", () => {
    expect(facingHandles(at(device("a"), 0, 0), at(device("b"), -300, -40))).toEqual({
      sourceHandle: "left",
      targetHandle: "right",
    });
  });

  it("target below: source bottom, target top", () => {
    expect(facingHandles(at(device("a"), 0, 0), at(device("b"), 40, 300))).toEqual({
      sourceHandle: "bottom",
      targetHandle: "top",
    });
  });

  it("target above, as for the second of two adds at one centre: source top, target bottom", () => {
    expect(facingHandles(at(device("a"), 0, 0), at(device("b"), 0, -134))).toEqual({
      sourceHandle: "top",
      targetHandle: "bottom",
    });
  });

  it("an equal distance on both axes takes the vertical axis", () => {
    expect(facingHandles(at(device("a"), 0, 0), at(device("b"), 200, 200))).toEqual({
      sourceHandle: "bottom",
      targetHandle: "top",
    });
    expect(facingHandles(at(device("a"), 0, 0), at(device("b"), -200, -200))).toEqual({
      sourceHandle: "top",
      targetHandle: "bottom",
    });
  });

  it("two equal centres take the vertical axis with the target counted below", () => {
    expect(facingHandles(at(device("a"), 50, 50), at(device("b"), 50, 50))).toEqual({
      sourceHandle: "bottom",
      targetHandle: "top",
    });
  });

  it("compares centres, so a measured size moves the result", () => {
    // Positions alone put b 100 to the right and 90 below a (horizontal), but
    // a is measured 400 wide, so its centre lies right of b's: b is left and
    // below, by 20 and 90 (vertical wins).
    const wide = { ...at(device("a"), 0, 0), measured: { width: 400, height: 110 } };
    expect(facingHandles(wide, at(device("b"), 100, 90))).toEqual({
      sourceHandle: "bottom",
      targetHandle: "top",
    });
  });

  it("a network element end always takes its one handle, as source or target", () => {
    expect(facingHandles(at(device("a"), 0, 0), at(element("v"), 300, 0))).toEqual({
      sourceHandle: "right",
      targetHandle: "element",
    });
    expect(facingHandles(at(element("v"), 300, 0), at(device("a"), 0, 0))).toEqual({
      sourceHandle: "element",
      targetHandle: "right",
    });
  });
});

// Issue #1784: a stored node's data, element, device, or name can be any JSON
// value; the name the page gives the node is always the text the canvas draws.
describe("nodeDisplayName reads a stored node of any shape", () => {
  const typed = (type: string, data: unknown) =>
    ({ id: "n", type, position: { x: 0, y: 0 }, data }) as unknown as Node<CanvasNodeData>;
  const ODD: unknown[] = [undefined, null, "text", 7, true, [], [{ label: "x" }], {}];

  it.each(ODD)("an element node whose data is %j is named as the unnamed element", (data) => {
    expect(nodeDisplayName(typed("networkElementNode", data))).toBe(UNNAMED_ELEMENT_LABEL);
  });

  it.each(ODD)("an element node whose element is %j is named as the unnamed element", (element) => {
    expect(nodeDisplayName(typed("networkElementNode", { element }))).toBe(UNNAMED_ELEMENT_LABEL);
  });

  it.each([
    [undefined, UNNAMED_ELEMENT_LABEL],
    [null, UNNAMED_ELEMENT_LABEL],
    [{ x: 1 }, UNNAMED_ELEMENT_LABEL],
    [["x"], UNNAMED_ELEMENT_LABEL],
    [7, "7"],
    ["", ""],
    ["core", "core"],
  ])("an element label stored as %j is named %j", (label, name) => {
    expect(nodeDisplayName(typed("networkElementNode", { element: { label } }))).toBe(name);
  });

  it.each(ODD)("a placeholder whose data is %j is named as the unknown template", (data) => {
    expect(nodeDisplayName(typed("dynamicPlaceholderNode", data))).toBe(UNKNOWN_TEMPLATE_LABEL);
  });

  it.each([undefined, null, { x: 1 }, ["x"]])("a device name stored as %j is named as the unnamed device", (name) => {
    expect(nodeDisplayName(typed("deviceNode", { device: { id: "d", name } }))).toBe(UNNAMED_DEVICE_LABEL);
  });

  it.each(ODD)("a device node whose data is %j is the unknown device", (data) => {
    expect(nodeDisplayName(typed("deviceNode", data))).toBe("Unknown device");
  });
});
