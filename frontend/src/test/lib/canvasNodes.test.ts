import { describe, it, expect } from "vitest";
import type { Node } from "@xyflow/react";

import {
  canvasDeviceIds,
  canvasNodeLabel,
  collectCanvasDeviceIds,
  hasDeviceObject,
  isDeviceNode,
  isDeviceShapedNode,
  persistableDevice,
  persistableCanvasNodes,
  holdsProposedDevice,
  splitProposalItems,
} from "@/lib/canvasNodes";
import { selectRoutingPanelNode } from "@/lib/l3";
import type { CanvasNodeData, DeviceNodeData, NetworkElementNodeData } from "@/types/topology.types";
import type { Device } from "@/types/device.types";

// Review fix (crash in TopologyEditorPage's handleAIProposal): a
// networkElementNode has no `data.device`, so a canvas-device-id collector
// that only excludes placeholders and proposal ghosts throws reading
// `.device.id` on one. This pins the extracted, unit-testable filter logic
// directly: a mixed node list (real device, proposal ghost device,
// placeholder, network element) must neither throw nor include anything but
// the one real device's id.

function device(id: string): Device {
  return {
    id,
    name: `device-${id}`,
    topology_type: "PHYSICAL",
  } as unknown as Device;
}

function deviceNode(id: string, deviceId: string, isProposal = false): Node<CanvasNodeData> {
  const data: DeviceNodeData = {
    device: device(deviceId),
    label: `device-${deviceId}`,
    topologyType: "PHYSICAL",
    ...(isProposal ? { isProposal: true } : {}),
  };
  return { id, type: "deviceNode", position: { x: 0, y: 0 }, data };
}

function placeholderNode(id: string): Node<CanvasNodeData> {
  return {
    id,
    type: "dynamicPlaceholderNode",
    position: { x: 0, y: 0 },
    data: { templateId: "t-1", templateName: "Template", templateIcon: null, count: 1 },
  };
}

function elementNode(id: string): Node<CanvasNodeData> {
  const data: NetworkElementNodeData = {
    element: { id: `elem-${id}`, element_type: "vlan_segment", label: "VLAN", attrs: {} },
  };
  return { id, type: "networkElementNode", position: { x: 0, y: 0 }, data };
}

// A full inventory Device record, the shape the pre-fix editor persisted onto
// every device node verbatim (issue: field_data can carry clear-text device
// credentials). persistableDevice/persistableCanvasNodes are the client-side
// narrowing that now runs before a canvas is ever sent to the server.
function fullDevice(id: string): Device {
  return {
    id,
    name: `device-${id}`,
    template_id: "tmpl-1",
    template_name: "Generic Switch",
    template_icon: "icon.svg",
    template_vendor: "Acme",
    template_model: "X1000",
    template_part_number: "PN-1",
    topology_type: "PHYSICAL",
    status: "AVAILABLE",
    field_data: { password: "super-secret", host: "10.0.0.1" },
    field_data_withheld: false,
    exclusive: true,
    driver_id: "driver-1",
    driver_name: "mock_l1",
    driver_sha256: null,
    driver_filename: null,
    connection_type: "Layer 3 Switch",
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
    created_by: null,
    created_by_name: null,
    modified_by: null,
    modified_by_name: null,
    poll_interval_seconds: null,
    resolved_poll_interval_seconds: null,
  };
}

describe("persistableDevice", () => {
  it("drops field_data and every other non-allowlisted key", () => {
    const result = persistableDevice(fullDevice("dev-1"));
    expect(result).not.toHaveProperty("field_data");
    expect(result).not.toHaveProperty("template_id");
    expect(result).not.toHaveProperty("template_vendor");
    expect(result).not.toHaveProperty("template_model");
    expect(result).not.toHaveProperty("driver_id");
    expect(result).not.toHaveProperty("exclusive");
    expect(result).not.toHaveProperty("created_at");
  });

  it("keeps the allowlisted keys byte-for-byte", () => {
    const device = fullDevice("dev-1");
    const result = persistableDevice(device);
    expect(result).toEqual({
      id: "dev-1",
      name: "device-dev-1",
      topology_type: "PHYSICAL",
      connection_type: "Layer 3 Switch",
      status: "AVAILABLE",
      template_name: "Generic Switch",
      template_icon: "icon.svg",
    });
  });

  it("does not mutate the input device", () => {
    const device = fullDevice("dev-1");
    const before = { ...device };
    persistableDevice(device);
    expect(device).toEqual(before);
  });
});

describe("persistableCanvasNodes", () => {
  it("strips field_data from every device node and leaves other node types alone", () => {
    const nodes = [
      deviceNode("n1", "dev-1"),
      placeholderNode("n2"),
      elementNode("n3"),
    ];
    // deviceNode() above builds a thin Device via device(); swap in a full
    // one carrying field_data for this test.
    (nodes[0].data as DeviceNodeData).device = fullDevice("dev-1");

    const result = persistableCanvasNodes(nodes);

    const strippedDevice = (result[0].data as DeviceNodeData).device;
    expect(strippedDevice).not.toHaveProperty("field_data");
    expect(strippedDevice.id).toBe("dev-1");
    expect(result[1]).toEqual(nodes[1]);
    expect(result[2]).toEqual(nodes[2]);
  });

  it("a PUT payload built from a hydrated store node contains no field_data", () => {
    const node = deviceNode("n1", "dev-1");
    (node.data as DeviceNodeData).device = fullDevice("dev-1");
    const payload = { nodes: persistableCanvasNodes([node]), edges: [] };
    expect(JSON.stringify(payload)).not.toContain("field_data");
    expect(JSON.stringify(payload)).not.toContain("super-secret");
  });
});

describe("collectCanvasDeviceIds", () => {
  it("does not throw and returns only the real device's id for a mixed node list", () => {
    const nodes = [
      deviceNode("n1", "dev-1"),
      deviceNode("n2", "dev-2", /* isProposal */ true),
      placeholderNode("n3"),
      elementNode("n4"),
    ];

    let result: Set<string> | undefined;
    expect(() => {
      result = collectCanvasDeviceIds(nodes);
    }).not.toThrow();

    expect(result).toEqual(new Set(["dev-1"]));
  });

  it("returns an empty set for an all-element/placeholder canvas", () => {
    const nodes = [placeholderNode("n1"), elementNode("n2"), elementNode("n3")];
    expect(collectCanvasDeviceIds(nodes)).toEqual(new Set());
  });

  it("dedupes when two device nodes reference the same inventory device", () => {
    const nodes = [deviceNode("n1", "dev-1"), deviceNode("n2", "dev-1")];
    expect(collectCanvasDeviceIds(nodes)).toEqual(new Set(["dev-1"]));
  });
});

// Issue #989: a stored node typed deviceNode whose data has no `device` (the
// seeded "BROKEN - Half-Wired Chain" shape). persistableDevice once ran on it
// and threw "Cannot use 'in' operator to search for 'id' in undefined".
describe("a deviceNode-typed node with no device (issue #989)", () => {
  const deviceLess = (id: string, data: unknown = {}): Node<CanvasNodeData> => ({
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: data as CanvasNodeData,
  });

  it("is not a device node, whatever empty shape its data has", () => {
    expect(isDeviceNode(deviceLess("n1"))).toBe(false);
    expect(isDeviceNode(deviceLess("n2", { device: null }))).toBe(false);
    expect(isDeviceNode(deviceLess("n3", { device: "dev-1" }))).toBe(false);
    expect(isDeviceNode(deviceLess("n4", { label: "x" }))).toBe(false);
  });

  it("a thin device reference still counts as a device node", () => {
    expect(isDeviceNode(deviceLess("n1", { device: { id: "dev-1" } }))).toBe(true);
  });

  it("persistableCanvasNodes passes it through untouched instead of throwing", () => {
    const node = deviceLess("n1");
    const result = persistableCanvasNodes([deviceNode("n0", "dev-1"), node]);
    expect(result[1]).toBe(node);
  });

  it("collectCanvasDeviceIds skips it", () => {
    expect(collectCanvasDeviceIds([deviceNode("n0", "dev-1"), deviceLess("n1")])).toEqual(
      new Set(["dev-1"]),
    );
  });

  it("selecting it opens no Routing panel", () => {
    expect(selectRoutingPanelNode([{ ...deviceLess("n1"), selected: true }], false)).toBeNull();
  });
});

// Issue #1653: the shape test, exported for the comparisons that must read a
// stored node and its loaded twin the same way. A device node by shape is an
// object under `data.device` and not a network element, whatever its `type`
// (cabling's `is_device_node`); `isDeviceNode` still needs the type as well.
describe("isDeviceShapedNode and hasDeviceObject (issue #1653)", () => {
  const device = { device: { id: "d-1" } };
  const shaped = (type: string | null | undefined, data: unknown) =>
    ({ id: "n", type, position: { x: 0, y: 0 }, data }) as unknown as Node<CanvasNodeData>;

  it.each<[string, Node<CanvasNodeData>, boolean, boolean]>([
    ["typed deviceNode with a device", shaped("deviceNode", device), true, true],
    ["no type with a device", shaped(undefined, device), true, false],
    ["null type with a device", shaped(null, device), true, false],
    ["typed deviceNode with no device", shaped("deviceNode", { label: "x" }), false, false],
    ["typed deviceNode with a null device", shaped("deviceNode", { device: null }), false, false],
    ["typed deviceNode with a string device", shaped("deviceNode", { device: "d-1" }), false, false],
    ["typed deviceNode with no data", shaped("deviceNode", undefined), false, false],
    ["a network element with a stray device", shaped("networkElementNode", { element: { id: "e" }, ...device }), false, false],
    ["a network element", elementNode("v"), false, false],
    ["a dynamic placeholder", placeholderNode("p"), false, false],
  ])("%s: by shape %s, isDeviceNode %s", (_label, node, byShape, typed) => {
    expect(isDeviceShapedNode(node)).toBe(byShape);
    expect(isDeviceNode(node)).toBe(typed);
  });

  it.each<[unknown, boolean]>([
    [{ device: {} }, true],
    [{ device: { id: "d" } }, true],
    [{ device: null }, false],
    [{}, false],
    [null, false],
    [undefined, false],
    ["text", false],
  ])("hasDeviceObject(%j) is %s", (data, expected) => {
    expect(hasDeviceObject(data)).toBe(expected);
  });
});

// Issue #1784: the label the routing problems and the fork history name a node
// by is always text. A stored label or device name of any other JSON type
// falls through to the next source, so a component never draws an object.
describe("canvasNodeLabel reads only text", () => {
  it.each([
    [{ label: "r1", device: { name: "dev" } }, "r1"],
    [{ label: "", device: { name: "dev" } }, "dev"],
    [{ label: { x: 1 }, device: { name: "dev" } }, "dev"],
    [{ label: " ", device: { name: "dev" } }, "dev"],
    [{ label: ["x"], device: { name: { n: 1 } } }, "Unnamed device"],
    [{ label: 7 }, "7"],
    [{ device: "text" }, "Unnamed device"],
    [{ device: null, label: null }, "Unnamed device"],
    [{ element: { label: "Lab LAN" } }, "Lab LAN"],
    [{ element: { label: "" } }, "Unnamed element"],
    [null, "Unnamed device"],
    ["text", "Unnamed device"],
    [7, "Unnamed device"],
    [[{ label: "x" }], "Unnamed device"],
    [undefined, "Unnamed device"],
  ])("data %j is named %j", (data, expected) => {
    expect(canvasNodeLabel({ data })).toBe(expected);
  });

  it("says Unknown device for a node that is not on the canvas, never an id (issue #2152)", () => {
    expect(canvasNodeLabel(undefined)).toBe("Unknown device");
  });
});

describe("splitProposalItems: THE rule for a proposal's items (issue #2228)", () => {
  const line = (id: string, source: string, target: string, isProposal?: boolean) =>
    ({ id, source, target, data: { layer: "L1", ...(isProposal ? { isProposal } : {}) } }) as never;

  it("splits off marked nodes, and drops marked lines and any line with a marked node at either end", () => {
    const nodes = [deviceNode("a", "d-a"), deviceNode("p", "d-p", true), deviceNode("b", "d-b")];
    const split = splitProposalItems({
      nodes,
      edges: [line("ab", "a", "b"), line("ap", "a", "p"), line("pb", "p", "b"), line("marked", "a", "b", true)],
    });
    expect(split.nodes.map((n) => n.id)).toEqual(["a", "b"]);
    expect(split.edges.map((e) => e.id)).toEqual(["ab"]);
    expect(split.leftOut).toEqual([nodes[1]]);
  });

  it("answers the same lists when nothing is marked, a stored node or line with no data included", () => {
    const nodes = [deviceNode("a", "d-a"), { id: "x", position: { x: 0, y: 0 }, data: null } as never];
    const edges = [{ id: "e", source: "a", target: "x", data: null } as never];
    const split = splitProposalItems({ nodes, edges });
    expect(split.nodes).toBe(nodes);
    expect(split.edges).toBe(edges);
    expect(split.leftOut).toEqual([]);
  });

  it.each([null, undefined, {}])("reads %j as an empty canvas", (canvas) => {
    expect(splitProposalItems(canvas)).toEqual({ nodes: [], edges: [], leftOut: [], leftOutLines: [] });
  });

  // The stored canvas of a reservation: what it holds is booked, however it got there.
  it("a marked device the reservation holds stays, ordinary, with the unmarked lines on it; a marked line goes and is told apart", () => {
    const own = deviceNode("a", "d-a");
    const { type: _type, ...untyped } = deviceNode("u", "d-u", true);
    const element = { id: "el", type: "networkElementNode", position: { x: 0, y: 0 }, data: { element: { id: "d-held" }, isProposal: true } } as never;
    const split = splitProposalItems(
      {
        nodes: [own, deviceNode("held", "d-held", true), untyped as never, deviceNode("p", "d-p", true), element],
        edges: [
          line("drawn", "a", "held"),
          line("marked", "held", "u", true),
          line("to-p", "held", "p"),
          line("marked-p", "a", "p", true),
        ],
      },
      ["d-a", "d-held", "d-u"],
    );
    expect(split.nodes.map((n) => [n.id, n.data.isProposal])).toEqual([["a", undefined], ["held", false], ["u", false]]);
    expect(split.nodes[1]).toMatchObject(deviceNode("held", "d-held"));
    expect(split.edges.map((e) => e.id)).toEqual(["drawn"]);
    expect(split.leftOut.map((n) => n.id)).toEqual(["p", "el"]);
    expect(split.leftOutLines.map((e) => e.id)).toEqual(["marked"]);
  });

  it("holdsProposedDevice asks only about devices, whatever the node's type", () => {
    const { type: _type, ...untyped } = deviceNode("u", "d-u", true);
    const element = { id: "el", type: "networkElementNode", position: { x: 0, y: 0 }, data: { element: { id: "x" }, isProposal: true } } as never;
    expect(holdsProposedDevice({ nodes: [untyped as never] })).toBe(true);
    expect(holdsProposedDevice({ nodes: [deviceNode("a", "d-a"), element] })).toBe(false);
    expect(holdsProposedDevice(null)).toBe(false);
  });

  it("canvasDeviceIds lists each device once, in node order, and no other node", () => {
    expect(
      canvasDeviceIds([deviceNode("a", "d-2"), placeholderNode("ph"), deviceNode("b", "d-1"), deviceNode("c", "d-2")]),
    ).toEqual(["d-2", "d-1"]);
  });
});

describe("the Routing panel and a ghost", () => {
  const l3Switch = (mark: Record<string, unknown>) => {
    const node = deviceNode("n", "d");
    const data = node.data as DeviceNodeData;
    return { ...node, selected: true, data: { ...data, ...mark, device: { ...data.device, connection_type: "Layer 3 Switch" } } };
  };

  it.each([
    ["an ordinary switch", {}, true],
    ["a proposed switch", { isProposal: true }, false],
    ["a previewed version's switch (issue #2228)", { isPreview: true }, false],
  ])("opens for %s: %j, %s", (_label, mark, opens) => {
    expect(selectRoutingPanelNode([l3Switch(mark)], false) !== null).toBe(opens);
  });
});
