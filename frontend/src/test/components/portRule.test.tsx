import { render } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import {
  pairRefusal,
  pairsInOrder,
  portKey,
  portRefusal,
  portVisuals,
  takenPorts,
  wiredPortsOf,
  type LinkKind,
  type PortStatus,
} from "@/components/topology-editor/wiring/portRule";
import type { PortSideData } from "@/components/topology-editor/wiring/usePortAvailability";
import { SOURCE_PORTS } from "../fixtures/wiringFixtures";

const named = (...names: string[]) =>
  names.map((name, i) => ({ ...SOURCE_PORTS[0], id: `${name}#${i}`, name }));

function sideOf(names: string[], over: Partial<PortSideData> = {}): PortSideData {
  return {
    deviceId: "d1",
    ports: named(...names),
    isLoading: false,
    connections: [],
    cabled: new Set(),
    backbone: new Set(),
    loadError: null,
    refreshError: null,
    ...over,
  };
}

const line = (source: string, target: string) => ({
  id: `${source}-${target}`,
  sourcePortId: `${source}#0`,
  sourcePortName: source,
  targetPortId: `${target}#0`,
  targetPortName: target,
});

const ONE = { source: "d1", target: "d1" };
const TWO = { source: "d1", target: "d2" };

describe("portKey", () => {
  it("separates the same port on two different devices", () => {
    expect(portKey("d1", "p1")).not.toBe(portKey("d2", "p1"));
  });

  it("is one key when the same device is on both sides", () => {
    expect(portKey("d1", "p1")).toBe(portKey("d1", "p1"));
  });

  it("does not run a device's id and a port together", () => {
    expect(portKey("ab", "c")).not.toBe(portKey("a", "bc"));
  });
});

// Every fact about a port, alone and together, for each kind of line.
describe("which ports take a line", () => {
  const cases = [false, true].flatMap((used) =>
    [false, true].flatMap((backbone) =>
      [false, true].flatMap((wired) => [false, true].map((cabled) => ({ used, backbone, wired, cabled }))),
    ),
  );
  const expected = (link: LinkKind, c: (typeof cases)[number]): PortStatus => {
    if (c.used) return "session-wired";
    if (link === "cable") return "free";
    if (c.backbone) return "backbone";
    return c.wired ? "canvas-wired" : "free";
  };

  it.each(cases)("used $used, backbone $backbone, on the canvas $wired, cabled $cabled", (c) => {
    const only = (yes: boolean) => new Set(yes ? ["eth1"] : []);
    const side = sideOf(["eth1", "eth2"], { backbone: only(c.backbone), cabled: only(c.cabled) });
    const taken = takenPorts(c.used ? [line("eth1", "x")] : [], TWO);
    for (const link of ["line", "cable"] as const) {
      const visuals = portVisuals(side, link, taken, new Set(c.wired ? ["eth1#0"] : []));
      expect(visuals.get("eth1#0")).toMatchObject({ status: expected(link, c), cabled: c.cabled });
      expect(visuals.get("eth2#1")).toMatchObject({ status: "free", cabled: false });
    }
  });

  it("a port wired on the canvas is in use under every row of its name", () => {
    const visuals = portVisuals(sideOf(["eth1", "eth1", "eth2"]), "line", new Map(), new Set(["eth1#1"]));
    expect(Array.from(visuals.values(), (v) => v.status)).toEqual(["canvas-wired", "canvas-wired", "free"]);
  });

  it("a line's layer goes to both of its ports", () => {
    const taken = takenPorts([{ ...line("eth1", "x"), layer: "L3" }], TWO);
    expect(taken.get(portKey("d1", "eth1"))).toBe("L3");
    expect(taken.get(portKey("d2", "x"))).toBe("L3");
    expect(taken.has(portKey("d2", "eth1"))).toBe(false);
  });
});

describe("the ports a canvas node's lines use", () => {
  const edge = (source: string, target: string, data?: Record<string, unknown>) => ({ source, target, data });
  const both = { source_port_id: "s1", source_port_name: "eth1", target_port_id: "t1", target_port_name: "xe1" };

  it.each([
    ["a line from the node", [edge("n", "m", both)], ["s1", "eth1"]],
    ["a line to the node", [edge("m", "n", both)], ["t1", "xe1"]],
    ["a line from the node to itself", [edge("n", "n", both)], ["s1", "eth1", "t1", "xe1"]],
    ["a line that holds names alone", [edge("n", "m", { source_port_name: "eth1", target_port_name: "xe1" })], ["eth1"]],
    ["a line between two others", [edge("m", "k", both)], []],
    ["a proposed line", [edge("n", "m", { ...both, isProposal: true })], []],
    ["a line that names no port", [edge("n", "m", { source_port_name: "", source_port_id: null }), edge("n", "m")], []],
    ["a stored name that is no text", [edge("n", "m", { source_port_name: { x: 1 } })], []],
  ])("%s", (_what, lines, ports) => {
    expect([...wiredPortsOf("n", lines as Parameters<typeof wiredPortsOf>[1])]).toEqual(ports);
  });

  it("a port is in use by its id after a rename, and by its name with no id", () => {
    const side = sideOf(["renamed", "eth2", "eth3"]);
    const visuals = portVisuals(side, "line", new Map(), new Set(["renamed#0", "eth1", "eth2"]));
    expect(Array.from(visuals.values(), (v) => v.status)).toEqual(["canvas-wired", "canvas-wired", "free"]);
  });
});

describe("the words for a refused port", () => {
  const words = (status?: PortStatus) =>
    render(<>{portRefusal("eth1", status && { status, cabled: false })}</>).container.textContent;

  it.each([
    ["session-wired", "eth1 already has a line in this session"],
    ["canvas-wired", "eth1 is already connected on the canvas"],
    [
      "backbone",
      "eth1 is a backbone port: a shared link between switches uses it, so a drawn link cannot end on it",
    ],
    [undefined, "eth1 is no longer available; pick a port again"],
    ["free", ""],
  ] as const)("%s", (status, text) => {
    expect(words(status)).toBe(text);
  });
});

describe("which pairs may be joined", () => {
  it.each([
    [ONE, "eth1", "eth1", "Cannot connect a port to itself"],
    [ONE, "eth1", "eth2", null],
    [ONE, "eth1", "ETH1", null],
    [ONE, "eth1", "eth1 ", null],
    [TWO, "eth1", "eth1", null],
  ])("%o %s to %s", (deviceIds, source, target, refusal) => {
    expect(pairRefusal(deviceIds, source, target)).toBe(refusal);
  });

  const inOrder = (deviceIds: typeof ONE, source: string[], target: string[]) => {
    const answer = pairsInOrder(deviceIds, { source: named(...source), target: named(...target) });
    return "refusal" in answer ? answer.refusal : answer.pairs.map((pair) => pair.map((p) => p.name).join(" "));
  };
  const NO_DEVICE = "Pick a device on each side first";
  const NONE = "No free ports left to pair";
  const TOO_FEW = "Need at least two free ports to pair";

  it.each([
    [{ source: "", target: "" }, [], [], NO_DEVICE],
    [{ source: "d1", target: "" }, ["a"], [], NO_DEVICE],
    [{ source: "", target: "d1" }, [], ["a"], NO_DEVICE],
    [TWO, [], ["x"], NONE],
    [TWO, ["a"], [], NONE],
    [TWO, ["a", "b", "c"], ["x", "y"], ["a x", "b y"]],
    [TWO, ["a"], ["a"], ["a a"]],
    [TWO, ["a", "a", "b"], ["x", "y", "y"], ["a x", "b y"]],
    [TWO, ["a", "b", "c"], ["x", "x", "y"], ["a x", "b y"]],
    [ONE, ["a"], ["a"], TOO_FEW],
    [ONE, ["a", "a"], ["a", "a"], TOO_FEW],
    [ONE, ["a", "b"], ["c", "d"], TOO_FEW],
    [ONE, ["a", "b"], ["b", "a"], ["a b"]],
    [ONE, ["a", "b", "c"], ["a", "b", "c"], ["a b"]],
    [ONE, ["a", "b", "c", "d"], ["d", "c", "a"], ["a c"]],
  ])("in order, %o: %j with %j", (deviceIds, source, target, answer) => {
    expect(inOrder(deviceIds, source, target)).toEqual(answer);
  });
});
