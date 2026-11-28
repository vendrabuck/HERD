import { render } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

// Issue #1323: facingHandles names handle ids; this pins them to the ids the
// node components really declare, so a renamed handle fails here instead of
// leaving Connect selected lines that React Flow cannot draw.
const declared = vi.hoisted(() => ({ handles: [] as Array<{ id: string; type: string }> }));
vi.mock("@xyflow/react", () => ({
  Handle: ({ id, type }: { id: string; type: string }) => {
    declared.handles.push({ id, type });
    return null;
  },
  Position: { Top: "top", Right: "right", Bottom: "bottom", Left: "left" },
}));

import { DeviceNode } from "@/components/topology-editor/nodes/DeviceNode";
import { NetworkElementNode } from "@/components/topology-editor/nodes/NetworkElementNode";
import { NETWORK_ELEMENT_HANDLE_ID, SIDE_HANDLE_IDS } from "@/lib/canvasConnect";

function handlesOf(element: React.ReactElement): Array<{ id: string; type: string }> {
  declared.handles = [];
  const view = render(element);
  const seen = [...declared.handles];
  view.unmount();
  // One render pass's worth: React may render a component more than once.
  const unique = new Map(seen.map((h) => [h.id, h]));
  return [...unique.values()];
}

type AnyProps = Record<string, unknown>;

describe("the handle ids facingHandles uses (issue #1323)", () => {
  it("a device node declares one source handle per side, with or without a device", () => {
    const Device = DeviceNode as unknown as (p: AnyProps) => React.ReactElement;
    const withDevice = handlesOf(
      <Device
        id="n1"
        selected={false}
        data={{
          device: { id: "d1", name: "fw-1", topology_type: "PHYSICAL", status: "AVAILABLE", field_data: {} },
          label: "fw-1",
          topologyType: "PHYSICAL",
        }}
      />,
    );
    const withoutDevice = handlesOf(<Device id="n2" selected={false} data={{}} />);
    for (const handles of [withDevice, withoutDevice]) {
      expect(handles.map((h) => h.id).sort()).toEqual([...SIDE_HANDLE_IDS].sort());
      expect(new Set(handles.map((h) => h.type))).toEqual(new Set(["source"]));
    }
  });

  it("a network element node declares exactly one handle, the element id, of type target", () => {
    const Element = NetworkElementNode as unknown as (p: AnyProps) => React.ReactElement;
    const handles = handlesOf(
      <Element
        id="e1"
        selected={false}
        data={{ element: { id: "x", element_type: "vlan_segment", label: "VLAN A", attrs: {} } }}
      />,
    );
    expect(handles).toEqual([{ id: NETWORK_ELEMENT_HANDLE_ID, type: "target" }]);
  });
});
