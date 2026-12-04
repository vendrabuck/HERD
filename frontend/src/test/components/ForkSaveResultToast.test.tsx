import { cleanup, render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

import { ForkSaveResultToast } from "@/components/topology-editor/ForkSaveResultToast";
import { skippedEdgeText } from "@/lib/forkSaveResult";
import type { ForkSaveResult } from "@/types/reservation.types";

const RESULT: ForkSaveResult = {
  fork_id: "f-1",
  version_number: 2,
  released: [
    { device_a_id: "aaaaaaaa1111", port_a: "eth1", device_b_id: "bbbbbbbb2222", port_b: "eth2", layer: "L2",
      physical_connection_id: null, edge_key: null },
  ],
  built: [
    { device_a_id: "aaaaaaaa1111", port_a: "eth1", device_b_id: "cccccccc3333", port_b: "eth3", layer: "L3",
      physical_connection_id: null, edge_key: null },
  ],
  unchanged_count: 4,
};

describe("ForkSaveResultToast", () => {
  it("shows the version and released/built/unchanged counts", () => {
    render(<ForkSaveResultToast result={RESULT} onDismiss={vi.fn()} />);
    expect(screen.getByText("Fork saved as v2")).toBeInTheDocument();
    expect(screen.getByText("Released 1, built 1, unchanged 4")).toBeInTheDocument();
    // Collapsed by default: no per-connection detail yet.
    expect(screen.queryByText("Released")).not.toBeInTheDocument();
  });

  it("expands to a per-connection release and build detail list", () => {
    render(<ForkSaveResultToast result={RESULT} onDismiss={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Show detail" }));

    expect(screen.getByText("Released")).toBeInTheDocument();
    expect(screen.getByText("Built")).toBeInTheDocument();
    // Endpoints are rendered as shortId/port to shortId/port, one per delta.
    expect(screen.getByText("aaaaaaaa/eth1 to bbbbbbbb/eth2")).toBeInTheDocument();
    expect(screen.getByText("aaaaaaaa/eth1 to cccccccc/eth3")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Hide detail" }));
    expect(screen.queryByText("Released")).not.toBeInTheDocument();
  });

  it("fires onDismiss from the close button", () => {
    const onDismiss = vi.fn();
    render(<ForkSaveResultToast result={RESULT} onDismiss={onDismiss} />);
    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(onDismiss).toHaveBeenCalledTimes(1);
  });

  it("omits the detail toggle when there is nothing released or built", () => {
    render(
      <ForkSaveResultToast
        result={{ ...RESULT, released: [], built: [] }}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Show detail" })).not.toBeInTheDocument();
  });

  it("omits the element attachments clause when the count is undefined or zero", () => {
    const { rerender } = render(<ForkSaveResultToast result={RESULT} onDismiss={vi.fn()} />);
    expect(screen.queryByText(/element attachment/)).not.toBeInTheDocument();

    rerender(
      <ForkSaveResultToast
        result={{ ...RESULT, element_attachments_skipped: 0 }}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.queryByText(/element attachment/)).not.toBeInTheDocument();
  });

  it("shows the element attachments clause when the count is greater than zero", () => {
    render(
      <ForkSaveResultToast
        result={{ ...RESULT, element_attachments_skipped: 3 }}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.getByText("3 element attachments recorded (not wired)")).toBeInTheDocument();
  });

  it("names each line the save could not wire on its chosen ports (issue #1007)", () => {
    render(
      <ForkSaveResultToast
        result={{
          ...RESULT,
          constrained_edges_skipped: [
            {
              edge_id: "e1",
              source_device_id: "aaaaaaaa1111",
              target_device_id: "bbbbbbbb2222",
              source_port_name: "eth9",
              target_port_name: "eth8",
            },
          ],
        }}
        deviceLabels={{ aaaaaaaa1111: "leaf-1", bbbbbbbb2222: "spine-1" }}
        onDismiss={vi.fn()}
      />,
    );
    // Shown without expanding the detail, as an alert.
    expect(screen.getByRole("alert")).toBeInTheDocument();
    expect(
      screen.getByText("1 line not wired: no cable path on the chosen ports"),
    ).toBeInTheDocument();
    expect(screen.getByText("leaf-1 eth9 to spine-1 eth8")).toBeInTheDocument();
  });

  it("pluralizes and falls back to short ids and 'any port'", () => {
    render(
      <ForkSaveResultToast
        result={{
          ...RESULT,
          constrained_edges_skipped: [
            {
              edge_id: "e1",
              source_device_id: "aaaaaaaa1111",
              target_device_id: "bbbbbbbb2222",
              source_port_name: "eth9",
              target_port_name: null,
            },
            {
              edge_id: null,
              source_device_id: "aaaaaaaa1111",
              target_device_id: "cccccccc3333",
              source_port_name: null,
              target_port_name: "eth3",
            },
          ],
        }}
        onDismiss={vi.fn()}
      />,
    );
    expect(
      screen.getByText("2 lines not wired: no cable path on the chosen ports"),
    ).toBeInTheDocument();
    expect(screen.getByText("aaaaaaaa eth9 to bbbbbbbb any port")).toBeInTheDocument();
    expect(screen.getByText("aaaaaaaa any port to cccccccc eth3")).toBeInTheDocument();
  });

  it("omits the not-wired block when the list is absent or empty", () => {
    const { rerender } = render(<ForkSaveResultToast result={RESULT} onDismiss={vi.fn()} />);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    rerender(
      <ForkSaveResultToast
        result={{ ...RESULT, constrained_edges_skipped: [] }}
        onDismiss={vi.fn()}
      />,
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.queryByText(/not wired/)).not.toBeInTheDocument();
  });

  it("skippedEdgeText uses the label map and defaults to an empty one", () => {
    const edge = {
      edge_id: "e1",
      source_device_id: "dev-a",
      target_device_id: "0123456789ab",
      source_port_name: "p1",
      target_port_name: "p2",
    };
    expect(skippedEdgeText(edge)).toBe("dev-a p1 to 01234567 p2");
    expect(skippedEdgeText(edge, { "dev-a": "A", "0123456789ab": "B" })).toBe("A p1 to B p2");
  });
});

// Issue #1321: the summary reports every layer the save reports. Connection
// deltas (L1, L2, and L3 wires alike) count in the first line; the routing
// intent reconcile's l3_routes_built and l3_routes_released get a line of
// their own whenever either is non-zero.
describe("ForkSaveResultToast layer summary (issue #1321)", () => {
  const EMPTY: ForkSaveResult = {
    fork_id: "f-1",
    version_number: 7,
    released: [],
    built: [],
    unchanged_count: 3,
    l3_routes_built: 0,
    l3_routes_released: 0,
  };
  const wire = (layer: string) => ({
    device_a_id: "aaaaaaaa1111",
    port_a: "eth1",
    device_b_id: "bbbbbbbb2222",
    port_b: "eth2",
    layer,
    physical_connection_id: null,
    edge_key: null,
  });

  function summary(result: ForkSaveResult): string[] {
    const { container } = render(<ForkSaveResultToast result={result} onDismiss={vi.fn()} />);
    return Array.from(container.querySelectorAll("p.text-xs")).map((p) => p.textContent ?? "");
  }

  it("L1 only: the connection line counts the wire, no route line", () => {
    expect(summary({ ...EMPTY, built: [wire("L1")] })).toEqual([
      "Released 0, built 1, unchanged 3",
    ]);
  });

  it("L2 only: the connection line counts the wire, no route line", () => {
    expect(summary({ ...EMPTY, released: [wire("L2")] })).toEqual([
      "Released 1, built 0, unchanged 3",
    ]);
  });

  it("L3 routes only: a routing-only commit reports the routes it built and released", () => {
    expect(summary({ ...EMPTY, l3_routes_built: 2 })).toEqual([
      "Released 0, built 0, unchanged 3",
      "Routes released 0, built 2",
    ]);
    cleanup();
    expect(summary({ ...EMPTY, l3_routes_released: 1 })).toEqual([
      "Released 0, built 0, unchanged 3",
      "Routes released 1, built 0",
    ]);
  });

  it("mixed: wires on every layer plus routes are all reported", () => {
    expect(
      summary({
        ...EMPTY,
        released: [wire("L1"), wire("L3")],
        built: [wire("L2")],
        l3_routes_built: 3,
        l3_routes_released: 2,
      }),
    ).toEqual(["Released 2, built 1, unchanged 3", "Routes released 2, built 3"]);
  });

  it("all zero: only the connection line, no route line", () => {
    expect(summary(EMPTY)).toEqual(["Released 0, built 0, unchanged 3"]);
    expect(screen.queryByText(/Routes/)).not.toBeInTheDocument();
  });

  it("an older response without the route fields reads as zero routes", () => {
    const {
      l3_routes_built: _built,
      l3_routes_released: _released,
      ...older
    } = { ...EMPTY, built: [wire("L2")] };
    expect(summary(older)).toEqual(["Released 0, built 1, unchanged 3"]);
    expect(screen.queryByText(/Routes/)).not.toBeInTheDocument();
  });
});
