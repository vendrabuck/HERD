import { describe, expect, it } from "vitest";

import { bookingDiffers, isReservableAsSaved } from "@/lib/bookedCanvas";
import type { CanvasData } from "@/types/topology.types";

// TOPO-UI-9 (issue #2343): whether a booking made from one canvas would hold something
// else than a booking made from another. Each row changes one thing in SAVED.

type AnyNode = CanvasData["nodes"][number];
type AnyEdge = CanvasData["edges"][number];

const ROUTE = { destination: "10.0.0.0/24", interface: "eth1", next_hop: null, virtual_router: null };
const ROUTE_2 = { ...ROUTE, destination: "10.9.0.0/24" };

const device = (id: string, deviceId: string, data: object = {}, rest: object = {}) =>
  ({
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: { device: { id: deviceId, name: deviceId }, label: deviceId, ...data },
    ...rest,
  }) as unknown as AnyNode;
const element = (id: string, elementId: string, label = "VLAN 10") =>
  ({
    id,
    type: "networkElementNode",
    position: { x: 0, y: 0 },
    data: { element: { id: elementId, element_type: "vlan_segment", label, attrs: {} } },
  }) as unknown as AnyNode;
const line = (id: string, source: string, target: string, data: object, rest: object = {}) =>
  ({ id, source, target, type: "layerEdge", data: { layer: "L1", ...data }, ...rest }) as unknown as AnyEdge;

const A = device("n-a", "d-a");
const B = device("n-b", "d-b", { l3: { routes: [ROUTE] } });
const V = element("n-v", "el-v");
const AB = line("e-ab", "n-a", "n-b", { source_port_name: "eth1", target_port_name: "eth2" });
const AV = line("e-av", "n-a", "n-v", { layer: "L2", source_port_name: "eth3" });
const SAVED: CanvasData = { nodes: [A, B, V], edges: [AB, AV], selectedEdgeLayer: "L1" };

const nodes = (...list: AnyNode[]): CanvasData => ({ ...SAVED, nodes: list });
const edges = (...list: AnyEdge[]): CanvasData => ({ ...SAVED, edges: list });
const routes = (l3: unknown) => nodes(A, device("n-b", "d-b", { l3 }), V);

function expectBothWays(shown: CanvasData | null | undefined, stored: CanvasData | null | undefined, differs: boolean) {
  expect(bookingDiffers(stored, shown)).toBe(differs);
  expect(bookingDiffers(shown, stored)).toBe(differs);
}

describe("bookingDiffers: a booking would hold something else (issue #2343)", () => {
  it.each<[string, CanvasData]>([
    ["a device added", nodes(A, B, V, device("n-c", "d-c"))],
    ["a device removed", { ...SAVED, nodes: [A, V], edges: [AV] }],
    ["a device swapped for another on the same node", nodes(device("n-a", "d-other"), B, V)],
    ["a line added", edges(AB, AV, line("e-2", "n-a", "n-b", { source_port_name: "eth7", target_port_name: "eth8" }))],
    ["a second line on the same ports", edges(AB, AV, { ...AB, id: "e-2" })],
    ["a line removed", edges(AV)],
    ["a line moved to another device", { ...SAVED, nodes: [...SAVED.nodes, device("n-c", "d-c")], edges: [{ ...AB, target: "n-c" }, AV] }],
    ["a line's source port changed", edges(line("e-ab", "n-a", "n-b", { source_port_name: "eth9", target_port_name: "eth2" }), AV)],
    ["a line's target port changed", edges(line("e-ab", "n-a", "n-b", { source_port_name: "eth1", target_port_name: "eth9" }), AV)],
    ["a line's ports dropped", edges(line("e-ab", "n-a", "n-b", {}), AV)],
    ["a line's two ports swapped", edges(line("e-ab", "n-a", "n-b", { source_port_name: "eth2", target_port_name: "eth1" }), AV)],
    ["a line's layer changed", edges(line("e-ab", "n-a", "n-b", { layer: "L2", source_port_name: "eth1", target_port_name: "eth2" }), AV)],
    ["a line to a network element removed", edges(AB)],
    ["a line to a network element on another port", edges(AB, line("e-av", "n-a", "n-v", { layer: "L2", source_port_name: "eth4" }))],
    ["a route added", routes({ routes: [ROUTE, ROUTE_2] })],
    ["a route removed", routes(undefined)],
    ["a route's interface changed", routes({ routes: [{ ...ROUTE, interface: "eth9" }] })],
    ["a route's next hop changed", routes({ routes: [{ ...ROUTE, next_hop: "10.0.0.1" }] })],
    ["a route's virtual router changed", routes({ routes: [{ ...ROUTE, virtual_router: "vr1" }] })],
    ["a route moved to another switch", nodes(device("n-a", "d-a", { l3: { routes: [ROUTE] } }), device("n-b", "d-b"), V)],
    ["a routing intent cabling refuses", routes({ routes: null })],
    ["a route cabling refuses", routes({ routes: [ROUTE, null] })],
    ["everything cleared", { nodes: [], edges: [] }],
  ])("%s", (_label, shown) => {
    expectBothWays(shown, SAVED, true);
  });

  it("a routing intent cabling refuses and none at all, or with a key beside its routes", () => {
    expectBothWays(routes({ routes: null }), routes(undefined), true);
    expectBothWays(routes({ routes: [ROUTE], mode: "x" }), SAVED, true);
  });

  it("a line moved from one network element to another", () => {
    const both = nodes(A, B, V, element("n-w", "el-w"));
    expectBothWays({ ...both, edges: [AB, { ...AV, target: "n-w" }] }, both, true);
  });

  it("a stored device still marked as proposed: the server counts the device, the editor leaves it off", () => {
    const ghost = device("n-p", "d-p", { isProposal: true });
    expectBothWays(SAVED, { ...SAVED, nodes: [...SAVED.nodes, ghost] }, true);
  });

  it("a network element that carries a device (an old template save, issue #1005): the server counts the device", () => {
    const carrier = { ...element("n-w", "el-w"), data: { ...element("n-w", "el-w").data, device: { id: "d-w" } } } as AnyNode;
    const withCarrier = { ...SAVED, nodes: [...SAVED.nodes, carrier] };
    expectBothWays(SAVED, withCarrier, true);
    expectBothWays(withCarrier, JSON.parse(JSON.stringify(withCarrier)) as CanvasData, false);
    // Its line still ends on the element.
    const lineOn = (id: string) => ({ ...withCarrier, edges: [AB, { ...AV, target: id }] });
    expectBothWays(lineOn("n-w"), lineOn("n-v"), true);
    const carriesA = { ...V, data: { ...V.data, device: { id: "d-a" } } } as AnyNode;
    expectBothWays(nodes(A, B, carriesA), SAVED, false);
    // The server reads its routes as that device's.
    const routed = { ...carrier, data: { ...carrier.data, l3: { routes: [ROUTE] } } } as AnyNode;
    expectBothWays({ ...SAVED, nodes: [...SAVED.nodes, routed] }, withCarrier, true);
    // One that names a template's role and no device books nothing.
    const role = { ...carrier, data: { ...element("n-w", "el-w").data, device: { role: "Switch 1" } } } as unknown as AnyNode;
    expectBothWays({ ...SAVED, nodes: [...SAVED.nodes, role] }, SAVED, false);
  });
});

describe("bookingDiffers: a booking would hold the same", () => {
  it.each<[string, CanvasData]>([
    ["the same canvas", SAVED],
    ["a deep copy", JSON.parse(JSON.stringify(SAVED)) as CanvasData],
    ["a node moved", nodes({ ...A, position: { x: 400, y: 90 } }, B, V)],
    ["a node selected, dragged, and measured", nodes({ ...A, selected: true, dragging: true, measured: { width: 9, height: 9 } }, B, V)],
    ["another selected layer", { ...SAVED, selectedEdgeLayer: "L3" }],
    ["a stored viewport", { ...SAVED, viewport: { x: 1, y: 2, zoom: 3 } } as CanvasData],
    ["a device's name and status from inventory", nodes(device("n-a", "d-a", { device: { id: "d-a", name: "new", status: "OFFLINE" }, label: "new" }), B, V)],
    ["a node with no type", nodes({ ...A, type: undefined } as AnyNode, B, V)],
    ["a network element renamed", nodes(A, B, element("n-v", "el-v", "VLAN 20"))],
    ["a network element with no line added", nodes(A, B, V, element("n-w", "el-w"))],
    [
      "a device taken off and put back with its line: the same device on a new node",
      { ...SAVED, nodes: [device("n-new", "d-a"), B, V], edges: [{ ...AB, id: "e-new", source: "n-new" }, { ...AV, source: "n-new" }] },
    ],
    [
      "a line redrawn the other way round",
      edges(line("e-new", "n-b", "n-a", { source_port_name: "eth2", target_port_name: "eth1" }), AV),
    ],
    [
      "a line's id, handles, port ids, and path status",
      edges(line("e-new", "n-a", "n-b", { source_port_name: "eth1", target_port_name: "eth2", source_port_id: "p", pathValid: false, pathHopCount: 4, portsCabled: true }, { sourceHandle: "top", selected: true }), AV),
    ],
    [
      "a network element on a new node, with its line",
      { ...SAVED, nodes: [A, B, element("n-new", "el-v")], edges: [AB, { ...AV, target: "n-new" }] },
    ],
    ["nodes and lines in another order", { ...SAVED, nodes: [V, B, A], edges: [AV, AB] }],
    [
      "a route's fields in another order",
      routes({ routes: [{ virtual_router: null, interface: "eth1", next_hop: null, destination: "10.0.0.0/24" }] }),
    ],
    ["a route listed twice", routes({ routes: [ROUTE, ROUTE] })],
    ["a route's blank next hop as an empty text or left out", routes({ routes: [{ destination: "10.0.0.0/24", interface: "eth1", next_hop: "" }] })],
    ["a proposed line", edges(AB, AV, line("e-p", "n-a", "n-b", { isProposal: true }))],
  ])("%s", (_label, shown) => {
    expectBothWays(shown, SAVED, false);
  });

  it("a network element with no line removed", () => {
    expectBothWays(SAVED, nodes(A, B, V, element("n-w", "el-w")), false);
  });

  it("two routes in another order", () => {
    expectBothWays(routes({ routes: [ROUTE_2, ROUTE] }), routes({ routes: [ROUTE, ROUTE_2] }), false);
  });

  it("an empty route list and no routing intent", () => {
    expectBothWays(routes({ routes: [] }), routes(undefined), false);
    expectBothWays(routes(null), routes(undefined), false);
  });

  it("a topology never saved (null) and an empty canvas, but not one that holds a device", () => {
    expectBothWays({ nodes: [], edges: [] }, null, false);
    expectBothWays(null, undefined, false);
    expectBothWays(SAVED, null, true);
  });

  it("nodes and lines whose data is null, or that end on nothing, compare without throwing", () => {
    const odd = {
      nodes: [{ id: "x", type: "deviceNode", position: { x: 0, y: 0 }, data: null }, device("y", "")],
      edges: [{ id: "e", source: "x", target: "gone", data: null }],
    } as unknown as CanvasData;
    expectBothWays(odd, JSON.parse(JSON.stringify(odd)) as CanvasData, false);
    expectBothWays(odd, { ...odd, edges: [] }, true);
  });
});

describe("isReservableAsSaved: the topology, read again, can be reserved with no save (issue #2343)", () => {
  const carrier = (id: string, deviceId: string) =>
    ({ ...element(id, `el-${id}`), data: { ...element(id, `el-${id}`).data, device: { id: deviceId } } }) as AnyNode;

  it.each<[string, CanvasData]>([
    ["an ordinary canvas", SAVED],
    ["a device node with no type", nodes({ ...A, type: undefined } as AnyNode, B, V)],
    ["a line marked as proposed, which neither side reads", edges(AB, AV, line("e-p", "n-a", "n-b", { isProposal: true }))],
    ["a network element that carries a device drawn beside it", nodes(A, B, V, carrier("n-w", "d-a"))],
  ])("yes: %s", (_label, stored) => {
    expect(isReservableAsSaved(stored)).toBe(true);
  });

  it.each<[string, CanvasData | null | undefined]>([
    ["a device marked as proposed, which the load leaves out", nodes(A, B, V, device("n-p", "d-p", { isProposal: true }))],
    ["a network element that carries a device, which the form does not send", nodes(A, B, V, carrier("n-w", "d-w"))],
    ["no device", { nodes: [V], edges: [] }],
    ["an empty canvas", { nodes: [], edges: [] }],
    ["a topology never saved", null],
    ["no topology", undefined],
  ])("no: %s", (_label, stored) => {
    expect(isReservableAsSaved(stored)).toBe(false);
  });
});
