import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import type { Node } from "@xyflow/react";

import { server } from "../mocks/server";
import { hydrateAndLoadCanvas } from "@/lib/canvasHydration";
import { persistableCanvasOf, stripTransientEdgeFields } from "@/lib/canvasPersist";
import { bookingDiffers } from "@/lib/bookedCanvas";
import { canvasHasUnsavedEdits, diffForkCanvases } from "@/lib/forkDiff";
import type { CanvasData, CanvasNodeData, L3RouteIntent } from "@/types/topology.types";

/**
 * Issue #1653, the invariant over the whole space: for every stored canvas S
 * and N(S), the canvas the real load puts in the store (`hydrateAndLoadCanvas`,
 * which runs `hydrateCanvasNodes` against an answered, partial, or failed
 * inventory batch), every comparison of S with N(S), and with P(N(S)), the
 * canvas a Save would send from it, reports no change in either direction, and
 * a real route edit is still reported. N(S) is the load's actual output, never
 * a hand-typed copy.
 */

const ROUTE: L3RouteIntent = { destination: "10.0.0.0/24", interface: "eth1", next_hop: null, virtual_router: null };

const TYPES = [
  ["no type", undefined],
  ["a null type", null],
  ["type deviceNode", "deviceNode"],
] as const;

const L3S = [
  ["no routing intent", undefined],
  ["an empty route list", { routes: [] }],
  ["one route", { routes: [ROUTE] }],
  ["a malformed intent", { routes: null }],
] as const;

type Inventory = "answers" | "omits the device" | "fails";
const DEVICES = [
  ["a device inventory answers", "answers"],
  ["a device inventory omits", "omits the device"],
  ["a device, batch failed", "fails"],
  ["no device object", "answers"],
] as const;

const VIEWS = [
  ["no view state", {}],
  ["stored view state", { selected: true, dragging: false, measured: { width: 120, height: 60 } }],
] as const;

function inventoryDevice(id: string, name: string) {
  return { id, name, topology_type: "PHYSICAL", status: "AVAILABLE", template_name: "Switch", serial_number: `SN-${id}` };
}

function useInventory(mode: Inventory) {
  server.use(
    http.post("/api/inventory/devices/batch", () => {
      if (mode === "fails") return new HttpResponse(null, { status: 500 });
      const items = [inventoryDevice("d-p", "new-p"), inventoryDevice("d-el", "stray-device")];
      if (mode === "answers") items.push(inventoryDevice("d-s", "new-s"));
      return HttpResponse.json({ items });
    }),
  );
}

const partner = {
  id: "p",
  type: "deviceNode",
  position: { x: 300, y: 0 },
  data: { device: { id: "d-p", name: "old-p", topology_type: "PHYSICAL" }, label: "old-p", topologyType: "PHYSICAL" },
} as Node<CanvasNodeData>;

function storedCanvas(subject: Record<string, unknown>): CanvasData {
  return {
    nodes: [subject as unknown as Node<CanvasNodeData>, partner],
    edges: [
      {
        id: "e-sp",
        source: "s",
        target: "p",
        type: "layerEdge",
        data: { layer: "L1", source_port_name: "eth1", target_port_name: "eth2", pathValid: true, pathHopCount: 1 },
      },
    ],
    selectedEdgeLayer: "L1",
  };
}

function deviceSubject(
  type: string | null | undefined,
  l3: unknown,
  hasDevice: boolean,
  view: Record<string, unknown>,
): Record<string, unknown> {
  const data: Record<string, unknown> = { label: "old-s", topologyType: "PHYSICAL" };
  if (hasDevice) data.device = { id: "d-s", name: "old-s", topology_type: "PHYSICAL" };
  if (l3 !== undefined) data.l3 = l3;
  const subject: Record<string, unknown> = { id: "s", position: { x: 10.5, y: 20 }, data, ...view };
  if (type !== undefined) subject.type = type;
  return subject;
}

function elementSubject(l3: unknown, strayDevice: boolean): Record<string, unknown> {
  const data: Record<string, unknown> = {
    element: { id: "el-1", element_type: "vlan_segment", label: "VLAN 10", attrs: {} },
  };
  if (strayDevice) data.device = { id: "d-el" };
  if (l3 !== undefined) data.l3 = l3;
  return { id: "s", type: "networkElementNode", position: { x: 10.5, y: 20 }, data };
}

async function load(stored: CanvasData): Promise<CanvasData> {
  let loaded: CanvasData | null = null;
  await hydrateAndLoadCanvas(stored, (canvas) => {
    loaded = canvas;
  });
  return loaded!;
}

function sendOf(loaded: CanvasData): CanvasData {
  return persistableCanvasOf(loaded.nodes, loaded.edges.map(stripTransientEdgeFields), loaded.selectedEdgeLayer);
}

function expectNoChange(stored: CanvasData, other: CanvasData) {
  expect(bookingDiffers(stored, other)).toBe(false);
  expect(bookingDiffers(other, stored)).toBe(false);
  for (const diff of [diffForkCanvases(stored, other), diffForkCanvases(other, stored)]) {
    expect(diff.addedNodes).toEqual([]);
    expect(diff.removedNodes).toEqual([]);
    expect(diff.addedEdges).toEqual([]);
    expect(diff.removedEdges).toEqual([]);
    expect(diff.routingChangedNodes).toEqual([]);
  }
  expect(canvasHasUnsavedEdits(stored, other)).toBe(false);
}

function withSubjectRoutes(canvas: CanvasData, routes: L3RouteIntent[]): CanvasData {
  return {
    ...canvas,
    nodes: canvas.nodes.map((n) => (n.id === "s" ? { ...n, data: { ...n.data, l3: { routes } } } : n)) as CanvasData["nodes"],
  };
}

const subject = (canvas: CanvasData) => canvas.nodes.find((n) => n.id === "s")!;

const DEVICE_ROWS = TYPES.flatMap(([typeLabel, type]) =>
  L3S.flatMap(([l3Label, l3]) =>
    DEVICES.flatMap(([deviceLabel, inventory]) =>
      VIEWS.map(([viewLabel, view]) => ({
        label: `${typeLabel}, ${l3Label}, ${deviceLabel}, ${viewLabel}`,
        type,
        l3,
        hasDevice: deviceLabel !== "no device object",
        inventory: inventory as Inventory,
        view,
      })),
    ),
  ),
);

describe("a stored canvas and its loaded form read as the same canvas (issue #1653)", () => {
  it.each(DEVICE_ROWS)("$label", async ({ type, l3, hasDevice, inventory, view }) => {
    useInventory(inventory);
    const stored = storedCanvas(deviceSubject(type, l3, hasDevice, view));
    const loaded = await load(stored);

    // The load did its work, so the comparisons below compare two different
    // objects: the subject is typed when it has a device id, refreshed from
    // inventory when inventory answered, and carries no view state.
    const s = subject(loaded);
    expect(s.type).toBe(hasDevice ? "deviceNode" : type);
    expect((s.data as { label: string }).label).toBe(hasDevice && inventory === "answers" ? "new-s" : "old-s");
    for (const key of ["selected", "dragging", "measured"]) expect(s).not.toHaveProperty(key);
    expect((subject(loaded).data as { l3?: unknown }).l3).toEqual(l3);

    expectNoChange(stored, loaded);
    expectNoChange(stored, sendOf(loaded));

    // A real route edit on the loaded device is still reported by every
    // comparison.
    if (hasDevice) {
      const edited = withSubjectRoutes(loaded, [{ ...ROUTE, interface: "eth9" }]);
      for (const after of [edited, sendOf(edited)]) {
        expect(bookingDiffers(stored, after)).toBe(true);
        expect(diffForkCanvases(stored, after).routingChangedNodes.map((c) => c.node.id)).toEqual(["s"]);
        expect(canvasHasUnsavedEdits(stored, after)).toBe(true);
      }
    }
  });

  it.each([
    ["no routing intent", undefined, false],
    ["one route", { routes: [ROUTE] }, false],
    ["a malformed intent", { routes: null }, false],
    ["no routing intent and a stray device", undefined, true],
    ["one route and a stray device", { routes: [ROUTE] }, true],
    ["a malformed intent and a stray device", { routes: null }, true],
  ])("a network element with %s", async (_label, l3, strayDevice) => {
    useInventory("answers");
    const stored = storedCanvas(elementSubject(l3, strayDevice));
    const loaded = await load(stored);

    expect(subject(loaded)).toStrictEqual(subject(stored));
    expectNoChange(stored, loaded);
    expectNoChange(stored, sendOf(loaded));
    // The editor's diff never reads routes on an element as a device's. A booking
    // does when the element carries a device, as cabling's `walk_l3_nodes` does.
    const edited = withSubjectRoutes(loaded, [{ ...ROUTE, interface: "eth9" }]);
    expect(diffForkCanvases(stored, edited).routingChangedNodes).toEqual([]);
    expect(bookingDiffers(stored, edited)).toBe(strayDevice);
  });
});
