import type { Edge, Node } from "@xyflow/react";
import { describe, expect, it } from "vitest";
import { isInstanceDevice, isInstanceNode } from "@/lib/canvasNodes";
import { connectionRefusal, connectSelectedState } from "@/lib/canvasConnect";
import { clearCanvasText, withoutStaying } from "@/lib/instances";
import type { CanvasNodeData } from "@/types/topology.types";

const node = (id: string, device: object | null, type = "deviceNode") =>
  ({ id, type, position: { x: 0, y: 0 }, data: device ? { device } : { element: { id, label: id } } }) as unknown as Node<CanvasNodeData>;
const VM = { id: "v", name: "vm", topology_type: "CLOUD", connection_type: "Hypervisor" };
const edge = (id: string, source: string, target: string, selected = false): Edge => ({ id, source, target, selected });

describe("isInstanceDevice", () => {
  it.each([
    [{ request_id: "r" }, true],
    [{ connection_type: "Hypervisor" }, true],
    [{ request_id: "r", connection_type: null }, true],
    [{ request_id: null, connection_type: "Management" }, false],
    [{ connection_type: "Layer 2 Switch" }, false],
    [{}, false],
    [null, false],
    [undefined, false],
  ])("%j is %s", (device, want) => expect(isInstanceDevice(device)).toBe(want));

  it("is asked of device nodes only", () => {
    expect(isInstanceNode(node("a", VM))).toBe(true);
    expect(isInstanceNode(node("a", null, "networkElementNode"))).toBe(false);
  });
});

describe("a line to an instance", () => {
  const physical = node("p", { ...VM, topology_type: "PHYSICAL", connection_type: "Management" });
  const named = (id: string, name: unknown) => node(id, { ...VM, name });
  const refused = (name: string) => `\u2068${name}\u2069 has no network port HERD can connect.`;
  const said = (a: Node<CanvasNodeData>, b: Node<CanvasNodeData>) => connectionRefusal(a, b)?.message;
  it.each([
    ["a physical device", physical],
    ["a cloud device", node("c", { ...VM, connection_type: "Management" })],
    ["a network element", node("e", null, "networkElementNode")],
    ["a node with no device", { ...physical, data: {} } as Node<CanvasNodeData>],
  ])("is refused by its name, to and from %s", (_what, other) => {
    expect(said(node("v", VM), other)).toBe(refused("vm"));
    expect(said(other, node("v", VM))).toBe(refused("vm"));
  });
  it("names the first of two", () => {
    expect(said(named("v", "one"), named("w", "two"))).toBe(refused("one"));
    expect(said(named("w", "two"), named("v", "one"))).toBe(refused("two"));
  });
  it("leaves a placeholder its own sentence, both ways round", () => {
    const placeholder = node("h", null, "dynamicPlaceholderNode");
    const own = "Dynamic placeholders have no ports, so no line can be drawn to one";
    expect([said(placeholder, node("v", VM)), said(node("v", VM), placeholder)]).toEqual([own, own]);
  });
  it.each([
    ["empty", "", "Unnamed device"],
    ["only white space", " \t", "Unnamed device"],
    ["absent", undefined, "Unnamed device"],
    ["255 characters long", "x".repeat(255), "x".repeat(255)],
    ["one that turns the direction of the text", "vm\u2069\u202e", "vm\u202e"],
  ])("with a name that is %s never shows an id", (_what, name, shown) => {
    expect(said(named("v", name), physical)).toBe(refused(shown));
  });
  it("is not offered by Connect selected, which names the first of two in canvas order", () => {
    const pair = [named("v", "one"), named("w", "two")].map((n) => ({ ...n, selected: true }));
    expect(connectSelectedState(pair)).toEqual({ pair: null, note: refused("one") });
    expect(connectSelectedState([{ ...physical, selected: true }, pair[1]])).toEqual({ pair: null, note: refused("two") });
  });
  it("between two devices is allowed as ever", () => {
    expect(connectionRefusal(physical, { ...physical, id: "q" })).toBeNull();
  });
});

describe("withoutStaying", () => {
  const nodes = ["a", "v"].map((id) => node(id, VM));
  const edges = [edge("a-c", "a", "c"), edge("v-c", "v", "c"), edge("v-d", "v", "d", true), edge("v-a", "v", "a")];
  it("keeps the node that stays and the lines only it would have taken", () => {
    const left = withoutStaying({ nodes, edges }, (n) => n.id === "v");
    expect(left.nodes.map((n) => n.id)).toEqual(["a"]);
    expect(left.edges.map((e) => e.id)).toEqual(["a-c", "v-d", "v-a"]);
    expect(left.staying.map((n) => n.id)).toEqual(["v"]);
  });
  it("changes nothing when none stays", () => {
    expect(withoutStaying({ nodes, edges }, () => false)).toEqual({ nodes, edges, staying: [] });
  });
});

it("Clear canvas names how many stay", () => {
  expect(clearCanvasText(0)).toBe("This will remove all devices and connections from the canvas.");
  expect(clearCanvasText(1)).toBe(
    "This will remove all other devices and all connections from the canvas. 1 dynamic instance stays: only Edit Resources on the reservation gives it up.",
  );
});
