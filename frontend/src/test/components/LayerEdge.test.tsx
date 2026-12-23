import { render, screen } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import type { CSSProperties, ReactNode } from "react";

// Mock React Flow primitives so we can render LayerEdge as plain DOM and
// assert directly on the props that drive the rendered cable.
vi.mock("@xyflow/react", () => ({
  BaseEdge: ({ style }: { style: CSSProperties }) => (
    <div
      data-testid="edge"
      data-stroke={String(style.stroke)}
      data-stroke-width={String(style.strokeWidth)}
      data-dash={String(style.strokeDasharray)}
      data-opacity={String(style.opacity)}
    />
  ),
  EdgeLabelRenderer: ({ children }: { children: ReactNode }) => <>{children}</>,
  getBezierPath: () => ["M0,0", 0, 0, 0, 0],
}));

import { LayerEdge } from "@/components/topology-editor/edges/LayerEdge";

function renderEdge(data: Record<string, unknown> | undefined) {
  const props = {
    id: "e1",
    sourceX: 0,
    sourceY: 0,
    targetX: 100,
    targetY: 0,
    sourcePosition: "right",
    targetPosition: "left",
    data,
  } as unknown as Parameters<typeof LayerEdge>[0];
  return render(<LayerEdge {...props} />);
}

describe("LayerEdge", () => {
  it("labels the cable with both port names, each contained in its <bdi>, even when one holds a stray U+2069, an open isolate, or a separator (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    renderEdge({ layer: "L2", source_port_name: "eth\u2069\u202E1", target_port_name: "0/0\u2029\u2067x" });
    const label = Array.from(document.querySelectorAll("span")).find((span) => span.querySelector("bdi")) as HTMLElement;
    const bdis = label.querySelectorAll("bdi");
    expect(Array.from(bdis, (b) => b.textContent)).toEqual(["eth\u202E1", "0/0 \u2067x\u2069"]);
    bdis.forEach((b) => expect(b).toHaveClass("[overflow-wrap:anywhere]"));
    expect(label.textContent).toBe("eth\u202E1 - 0/0 \u2067x\u2069");
  });

  it("labels the cable with the one port name it has, as it is", () => {
    renderEdge({ layer: "L2", source_port_name: "eth1" });
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(document.querySelector("bdi")).toBeNull();
  });

  it("uses a thicker stroke (3px) so cables read clearly on the canvas", () => {
    renderEdge({ layer: "L2" });
    expect(screen.getByTestId("edge").getAttribute("data-stroke-width")).toBe("3");
  });

  it.each(["isProposal", "isPreview"])("draws a line marked %s as a ghost: dashed and faded (issue #2228)", (mark) => {
    renderEdge({ layer: "L1", [mark]: true });
    expect(screen.getByTestId("edge")).toHaveAttribute("data-dash", "4 3");
    expect(screen.getByTestId("edge")).toHaveAttribute("data-opacity", "0.6");
  });

  it("renders red on any layer when pathValid is false", () => {
    renderEdge({ layer: "L2", pathValid: false });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#ef4444");
    expect(screen.getByText("no path")).toBeTruthy();
  });

  it("renders red on L3 too when pathValid is false", () => {
    renderEdge({ layer: "L3", pathValid: false });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#ef4444");
  });

  it("renders green on L2 when pathValid is true", () => {
    renderEdge({ layer: "L2", pathValid: true, pathHopCount: 3 });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#22c55e");
    expect(screen.getByText("3 hops")).toBeTruthy();
  });

  it("falls back to the L3 base color when pathValid is unresolved", () => {
    renderEdge({ layer: "L3" });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#22c55e");
  });

  it("portsCabled=false reds the edge regardless of pathValid", () => {
    renderEdge({ layer: "L2", pathValid: true, portsCabled: false });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#ef4444");
    expect(screen.getByText("uncabled port")).toBeTruthy();
  });

  it("renders without throwing and defaults to L2 gray-blue when data is entirely missing (review item 3)", () => {
    expect(() => renderEdge(undefined)).not.toThrow();
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#3b82f6");
    expect(screen.getByText("L2")).toBeInTheDocument();
  });

  // Issue #1066: the fork's draft check reported this line (render-only
  // serverInvalidReason). It paints red with the reason, and the reason is on
  // hover, even when the device pair itself is reachable.
  it("renders red with the server's reason, above a reachable device pair", () => {
    renderEdge({ layer: "L1", pathValid: true, pathHopCount: 1, serverInvalidReason: "no_port_path" });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#ef4444");
    const label = screen.getByText("no cable path on the chosen ports");
    expect(label.getAttribute("title")).toBe(
      "The last draft check reported this line: no cable path on the chosen ports. Committing does not wire it.",
    );
    expect(screen.queryByText("1 hops")).not.toBeInTheDocument();
  });

  it("keeps the uncabled-port label first when a server reason is also present", () => {
    renderEdge({ layer: "L1", portsCabled: false, serverInvalidReason: "no_port_path" });
    expect(screen.getByText("uncabled port")).toBeInTheDocument();
    expect(screen.getByText("uncabled port").getAttribute("title")).toBeNull();
  });

  it("shows an unknown server reason as its raw text rather than hiding it", () => {
    renderEdge({ layer: "L2", serverInvalidReason: "some_new_reason" });
    expect(screen.getByTestId("edge").getAttribute("data-stroke")).toBe("#ef4444");
    expect(screen.getByText("some_new_reason")).toBeInTheDocument();
  });
});
