// What the canvas answers a line drawn with a pointer, by a drag or by two clicks
// (TOPO-INST-6, TOPO-UI-5). React Flow never asks the page about a handle that is not
// connectable, and an instance has no other, so the end of the line is judged here.
import { act, renderHook } from "@testing-library/react";
import type { FinalConnectionState, Node } from "@xyflow/react";
import type { MouseEvent as ReactMouseEvent } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { toastError } = vi.hoisted(() => ({ toastError: vi.fn() }));
vi.mock("react-hot-toast", () => ({ default: { error: toastError } }));

import { useLineRefusals } from "@/hooks/useLineRefusals";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import type { CanvasNodeData } from "@/types/topology.types";

const node = (id: string, type: string, data: object) =>
  ({ id, type, position: { x: 0, y: 0 }, data }) as unknown as Node<CanvasNodeData>;
const device = (id: string, topology_type: string, connection_type: string) =>
  node(id, "deviceNode", { device: { id: `d-${id}`, name: `name-of-${id}`, topology_type, connection_type } });
const NODES = [
  device("fw", "PHYSICAL", "Management"),
  device("fw2", "PHYSICAL", "Management"),
  device("cloud", "CLOUD", "Management"),
  device("vm", "CLOUD", "Hypervisor"),
  device("vm2", "CLOUD", "Hypervisor"),
  node("net", "networkElementNode", { element: { id: "e", label: "VLAN 1" } }),
  node("bare", "deviceNode", {}),
  node("plan", "dynamicPlaceholderNode", { templateId: "t", templateName: "Ubuntu", count: 1 }),
];
const SENTENCE = "\u2068name-of-vm\u2069 has no network port HERD can connect.";
const OPTIONS = { id: "dynamic-instance", className: BREAK_ANYWHERE_CLASS };
const REFUSED = [[SENTENCE, OPTIONS]];

const AT = { x: 31, y: 47 };
let under: string | null;
beforeEach(() => {
  under = null;
  // jsdom has no hit test. This one answers at one point only, with a part of the node.
  document.elementFromPoint = (x, y) => {
    const wrapper = document.createElement("div");
    if (under !== null) {
      wrapper.className = "react-flow__node";
      wrapper.setAttribute("data-id", under);
    }
    return x === AT.x && y === AT.y ? wrapper.appendChild(document.createElement("span")) : null;
  };
});
afterEach(() => {
  Reflect.deleteProperty(document, "elementFromPoint");
  vi.clearAllMocks();
});

const hook = (nodes = NODES) => renderHook((props: Node<CanvasNodeData>[]) => useLineRefusals(props, true), { initialProps: nodes });
type Hook = ReturnType<typeof hook>["result"];
const mouseUp = () => new MouseEvent("mouseup", { clientX: AT.x, clientY: AT.y });

/** The end of a drag, as React Flow 13 reports it: `to` is the node whose handle was near. */
function endDrag(result: Hook, from: string, to: string | null, isValid: boolean | null, event: unknown = mouseUp()) {
  const state = { isValid, fromNode: { id: from }, toNode: to === null ? null : { id: to } };
  act(() => result.current.onConnectEnd(event as MouseEvent, state as unknown as FinalConnectionState));
}

describe("a drag that ends on an instance says the one sentence, once", () => {
  it.each(["fw", "cloud", "net", "bare"])("from %s, near a handle it does not offer", (from) => {
    endDrag(hook().result, from, "vm", false);
    expect(toastError.mock.calls).toEqual(REFUSED);
  });

  it("anywhere on its box", () => {
    under = "vm";
    endDrag(hook().result, "fw", null, null);
    expect(toastError.mock.calls).toEqual(REFUSED);
  });

  it("with a finger, where the finger was lifted", () => {
    under = "vm";
    endDrag(hook().result, "fw", null, null, { touches: [], changedTouches: [{ clientX: AT.x, clientY: AT.y }] });
    expect(toastError.mock.calls).toEqual(REFUSED);
  });

  it("drawn after the page opened", () => {
    const { result, rerender } = hook(NODES.slice(0, 1));
    under = "vm";
    rerender(NODES);
    endDrag(result, "fw", null, null);
    expect(toastError.mock.calls).toEqual(REFUSED);
  });

  it("except from a placeholder, which keeps its own sentence (DYN-UI-12)", () => {
    under = "vm";
    endDrag(hook().result, "plan", null, null);
    expect(toastError.mock.calls).toEqual([
      ["Dynamic placeholders have no ports, so no line can be drawn to one", { id: "dynamic-placeholder" }],
    ]);
  });
});

describe("a drag that ends anywhere else says nothing at its end", () => {
  it.each([
    ["on the empty canvas", null, null, null],
    ["on the box of a device", "fw2", null, null],
    ["at a handle React Flow took, beside an instance", "vm", "fw2", true],
    ["at a handle whose refusal was said as it was reached", "vm", "cloud", false],
    ["on a node that is not on the canvas any more", "gone", null, null],
  ])("%s", (_where, below, to, isValid) => {
    under = below;
    endDrag(hook().result, "fw", to, isValid);
    expect(toastError).not.toHaveBeenCalled();
  });
});

describe("two clicks, a handle and then a node", () => {
  const start = (result: Hook, nodeId: string) =>
    act(() => result.current.onClickConnectStart(mouseUp(), { nodeId, handleId: "right", handleType: "source" }));
  const click = (result: Hook, id: string) =>
    act(() => result.current.onNodeClick!({} as ReactMouseEvent, NODES.find((n) => n.id === id)!));

  it("say the sentence on an instance, and only for the first click on one", () => {
    const { result } = hook();
    start(result, "fw");
    click(result, "fw");
    expect(toastError).not.toHaveBeenCalled();
    click(result, "vm");
    click(result, "vm2");
    click(result, "vm");
    expect(toastError.mock.calls).toEqual(REFUSED);
  });

  it.each([
    ["a click on another node", (result: Hook) => click(result, "fw2")],
    ["a drag", (result: Hook) => endDrag(result, "fw", "fw2", true)],
  ])("say nothing on an instance after %s in between", (_what, between) => {
    const { result } = hook();
    start(result, "fw");
    between(result);
    click(result, "vm");
    expect(toastError).not.toHaveBeenCalled();
  });

  it("say nothing on an instance when no line was started, or when it was finished", () => {
    const { result } = hook();
    click(result, "vm");
    start(result, "fw");
    act(() => result.current.onClickConnectEnd());
    click(result, "vm");
    expect(toastError).not.toHaveBeenCalled();
  });
});

describe("a handle React Flow asks about", () => {
  const ask = (source: string, target: string) =>
    hook().result.current.isValidConnection({ source, target, sourceHandle: null, targetHandle: null });

  it("is taken between two devices of one type and from a device to an element, in silence", () => {
    expect([ask("fw", "fw2"), ask("fw", "net"), ask("net", "fw")]).toEqual([true, true, true]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it("is refused in silence when a node is not on the canvas", () => {
    expect([ask("fw", "gone"), ask("gone", "fw")]).toEqual([false, false]);
    expect(toastError).not.toHaveBeenCalled();
  });

  it.each([
    ["fw", "cloud", "Cannot connect PHYSICAL and CLOUD devices: topology types must match", { id: "topology-mismatch" }],
    ["fw", "vm", SENTENCE, OPTIONS],
  ])("is refused with the reason, %s to %s", (source, target, message, options) => {
    expect(ask(source, target)).toBe(false);
    expect(toastError.mock.calls).toStrictEqual([[message, options]]);
  });
});
