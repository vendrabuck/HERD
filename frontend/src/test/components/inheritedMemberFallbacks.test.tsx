import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import type { ReactNode } from "react";

// Issue #1772: a lookup table keyed by a value that arrives in canvas data, a
// stored row, or a server response, and that has a fallback for a value it
// does not list, gives that same fallback for every name a plain object
// inherits (`toString`, `constructor`, `__proto__`, ...), never the inherited
// member. Each site is driven with every such name and with one ordinary
// unlisted string, and the two must agree.

vi.mock("@xyflow/react", () => ({
  BaseEdge: ({ style }: { style?: { strokeDasharray?: string } }) => (
    <div data-testid="edge" data-dash={style?.strokeDasharray ?? "none"} />
  ),
  EdgeLabelRenderer: ({ children }: { children: ReactNode }) => <div data-testid="labels">{children}</div>,
  getBezierPath: () => ["M0,0", 0, 0, 0, 0],
  Handle: () => <span data-testid="rf-handle" />,
  Position: { Top: "top", Right: "right", Bottom: "bottom", Left: "left" },
}));

vi.mock("@/stores/topologyStore", () => ({
  useTopologyStore: (selector: (s: { removeEdge: () => void }) => unknown) => selector({ removeEdge: () => {} }),
}));

import { LayerEdge } from "@/components/topology-editor/edges/LayerEdge";
import { BundledEdge } from "@/components/topology-editor/edges/BundledEdge";
import { LAYER_STYLES } from "@/components/topology-editor/edges/layerStyles";
import { resolveEdgeStroke, resolveLayerEdgeLabel } from "@/components/topology-editor/edges/edgeStatus";
import { DeviceNode } from "@/components/topology-editor/nodes/DeviceNode";
import { TopoBadge } from "@/components/ui/TopoBadge";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { invalidEdgeReasonText } from "@/lib/edgeProblems";
import { routeProblemField } from "@/lib/l3";
import { forkSaveDeviceLabels, skippedEdgeText } from "@/lib/forkSaveResult";
import { reservationInFlightSince } from "@/lib/statusPolling";
import { profileSaveErrorText } from "@/lib/errors";
import { purposeClassifySuccessMessage } from "@/lib/purposeClassify";
import { humanizePurposeCategory } from "@/lib/purposeCategories";
import type { Device } from "@/types/device.types";
import type { LayerEdgeData } from "@/types/topology.types";
import type { PurposeClassification } from "@/types/reservation.types";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

/** An ordinary string no table lists: the fallback every inherited name must match. */
const UNLISTED = "unlisted_value";

function layerData(layer: string): LayerEdgeData {
  return { layer, source_port_name: "eth1", target_port_name: "eth2" } as unknown as LayerEdgeData;
}

function renderLayerEdge(layer: string) {
  const props = {
    id: "e1",
    sourceX: 0,
    sourceY: 0,
    targetX: 100,
    targetY: 0,
    sourcePosition: "right",
    targetPosition: "left",
    data: layerData(layer),
  } as unknown as Parameters<typeof LayerEdge>[0];
  return render(<LayerEdge {...props} />);
}

describe("lookup tables give their fallback for a key named like an inherited member", () => {
  it("the unlisted string takes the L2 style at every edge site", () => {
    expect(resolveEdgeStroke(layerData(UNLISTED)).stroke).toBe(LAYER_STYLES.L2.stroke);
    expect(resolveLayerEdgeLabel(layerData(UNLISTED)).layerLabel).toBe(LAYER_STYLES.L2.label);
  });

  it.each(INHERITED_MEMBER_NAMES)("edge stroke and label for layer %s are the unlisted layer's", (name) => {
    expect(resolveEdgeStroke(layerData(name))).toEqual(resolveEdgeStroke(layerData(UNLISTED)));
    expect(resolveLayerEdgeLabel(layerData(name))).toEqual(resolveLayerEdgeLabel(layerData(UNLISTED)));
  });

  it.each(INHERITED_MEMBER_NAMES)("a canvas line of layer %s renders as the unlisted layer's", (name) => {
    const expected = renderLayerEdge(UNLISTED);
    const expectedLabels = expected.getByTestId("labels").innerHTML;
    const expectedDash = expected.getByTestId("edge").getAttribute("data-dash");
    expected.unmount();
    renderLayerEdge(name);
    expect(screen.getByTestId("labels").innerHTML).toBe(expectedLabels);
    expect(screen.getByTestId("edge").getAttribute("data-dash")).toBe(expectedDash);
  });

  it("a bundle member pill of an inherited or unlisted layer takes the L2 text color", () => {
    const layers = [...INHERITED_MEMBER_NAMES, UNLISTED];
    const members = layers.map((layer, i) => ({ id: `m${i}`, data: layerData(layer) }));
    const props = {
      id: "bundle",
      source: "a",
      target: "b",
      sourceX: 0,
      sourceY: 0,
      targetX: 100,
      targetY: 0,
      sourcePosition: "right",
      targetPosition: "left",
      data: { members, isReadOnly: false },
    } as unknown as Parameters<typeof BundledEdge>[0];
    render(<BundledEdge {...props} />);
    fireEvent.click(screen.getByRole("button", { name: `${members.length} connections` }));
    const l2Color = (() => {
      const probe = document.createElement("span");
      probe.style.color = LAYER_STYLES.L2.labelText;
      return probe.style.color;
    })();
    for (const layer of layers) {
      expect(screen.getByText(layer, { exact: true }).style.color, layer).toBe(l2Color);
    }
  });

  it.each(INHERITED_MEMBER_NAMES)("a device node of topology type %s takes the unlisted type's colors", (name) => {
    const nodeClasses = (topologyType: string) => {
      const data = {
        device: {
          id: "dev-1",
          name: "edge-01",
          template_name: "Switch",
          template_icon: null,
          topology_type: topologyType,
          status: "AVAILABLE",
          field_data: {},
        } as unknown as Device,
        label: "edge-01",
      };
      const props = { data, selected: false } as unknown as Parameters<typeof DeviceNode>[0];
      const { container, unmount } = render(<DeviceNode {...props} />);
      const node = container.firstElementChild as HTMLElement;
      const badge = container.querySelector(`span.rounded.font-medium`) as HTMLElement | null;
      const out = {
        node: node.className.split(/\s+/).filter(Boolean),
        badge: badge?.className.split(/\s+/).filter((c) => c.startsWith("bg-") || c.startsWith("text-")),
      };
      unmount();
      return out;
    };
    const expected = nodeClasses(UNLISTED);
    expect(expected.node).toContain("bg-gray-100");
    expect(nodeClasses(name)).toEqual(expected);
  });

  it.each(INHERITED_MEMBER_NAMES)("TopoBadge and StatusBadge for %s take the unlisted value's colors", (name) => {
    for (const variant of ["default", "onCanvas"] as const) {
      const { container: unlisted, unmount } = render(<TopoBadge type={UNLISTED} variant={variant} />);
      const expected = (unlisted.firstElementChild as HTMLElement).className;
      unmount();
      const { container, unmount: done } = render(<TopoBadge type={name} variant={variant} />);
      expect((container.firstElementChild as HTMLElement).className).toBe(expected);
      done();
    }
    const { container: unlistedStatus, unmount } = render(<StatusBadge status={UNLISTED} />);
    const expectedStatus = (unlistedStatus.firstElementChild as HTMLElement).className;
    unmount();
    const { container } = render(<StatusBadge status={name} />);
    expect((container.firstElementChild as HTMLElement).className).toBe(expectedStatus);
  });

  it.each(INHERITED_MEMBER_NAMES)("reason and label texts for %s are the unlisted fallbacks", (name) => {
    // invalidEdgeReasonText shows an unlisted reason as itself.
    expect(invalidEdgeReasonText(UNLISTED)).toBe(UNLISTED);
    expect(invalidEdgeReasonText(name)).toBe(name);
    // routeProblemField names no field for an unlisted reason.
    expect(routeProblemField(UNLISTED)).toBeNull();
    expect(routeProblemField(name)).toBeNull();
    // A device missing from the label map reads as words, never its id (issue #2140).
    const edge = { source_device_id: name, source_port_name: "p1", target_device_id: UNLISTED, target_port_name: null };
    expect(skippedEdgeText(edge as never, {})).toBe("Unknown device \u2068p1\u2069 to Unknown device any port");
    // A stored fork device whose id is named like an inherited member is an own key of the map.
    const labels = forkSaveDeviceLabels({}, [
      { id: "n1", position: { x: 0, y: 0 }, data: { device: { id: name, name: "kept" } } } as never,
    ]);
    expect(Object.prototype.hasOwnProperty.call(labels, name)).toBe(true);
    expect(skippedEdgeText(edge as never, labels)).toBe("\u2068kept\u2069 \u2068p1\u2069 to Unknown device any port");
    // A profile 422 naming a field the form does not label falls back.
    const refusal = (field: string) => ({
      response: { status: 422, data: { detail: [{ type: "value_error", loc: ["body", field], msg: "bad" }] } },
    });
    expect(profileSaveErrorText(refusal(UNLISTED), "Save failed")).toBe("Save failed");
    expect(profileSaveErrorText(refusal(name), "Save failed")).toBe("Save failed");
    // The Classify now toast names the suggested category in words.
    const suggestion = { top_category: name } as unknown as PurposeClassification;
    expect(purposeClassifySuccessMessage(suggestion)).toBe(`Suggested category: ${humanizePurposeCategory(name)}.`);
  });

  it.each(INHERITED_MEMBER_NAMES)("a reservation in status %s is dated like an unlisted status", (name) => {
    const at = (status: string) =>
      reservationInFlightSince(
        {
          status: status as never,
          start_time: "2026-01-01T00:00:00Z",
          end_time: "2026-01-02T00:00:00Z",
          updated_at: "2026-01-01T06:00:00Z",
        },
        Date.parse("2026-01-01T12:00:00Z"),
      );
    expect(at(UNLISTED)).toBe(Date.parse("2026-01-01T06:00:00Z"));
    expect(at(name)).toBe(at(UNLISTED));
  });
});
