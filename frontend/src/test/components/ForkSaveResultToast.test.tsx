import { cleanup, render, screen, fireEvent, within } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";

import { ForkSaveResultToast } from "@/components/topology-editor/ForkSaveResultToast";
import { forkDeviceText, forkSaveDeviceLabels, skippedEdgeText } from "@/lib/forkSaveResult";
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

/**
 * Each per-connection delta line, in order: in each list item, the span that
 * reads "<device>/<port> to <device>/<port>", found by its text, not its style.
 */
function deltaLineElements(): HTMLElement[] {
  return screen
    .getAllByRole("listitem")
    .map((item) => within(item).getByText((_content, element) => element?.tagName === "SPAN" && / to /.test(element.textContent ?? "")));
}

/** The text of each per-connection delta line, in order. */
function deltaLines(): string[] {
  return deltaLineElements().map((line) => line.textContent ?? "");
}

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
    // With no label map every device reads as words, never its id (issue #2140).
    expect(deltaLines()).toEqual([
      "Unknown device eth1 to Unknown device eth2",
      "Unknown device eth1 to Unknown device eth3",
    ]);

    fireEvent.click(screen.getByRole("button", { name: "Hide detail" }));
    expect(screen.queryByText("Released")).not.toBeInTheDocument();
  });

  it("holds a port name with a stray U+2069, an open isolate, or a separator in its <bdi>, the line around it exact (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const delta = {
      ...RESULT.released[0],
      port_a: "eth\u2069\u202E1",
      port_b: "eth\u2029\u2067x",
    };
    render(<ForkSaveResultToast result={{ ...RESULT, released: [delta], built: [] }} onDismiss={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Show detail" }));
    const [line] = deltaLineElements();
    const bdis = line.querySelectorAll("bdi");
    expect(Array.from(bdis, (b) => b.textContent)).toEqual(["eth\u202E1", "eth \u2067x\u2069"]);
    bdis.forEach((b) => expect(b).toHaveClass("[overflow-wrap:anywhere]"));
    expect(line.textContent).toBe("Unknown device eth\u202E1 to Unknown device eth \u2067x\u2069");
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
    expect(screen.getByText("\u2068leaf-1\u2069 \u2068eth9\u2069 to \u2068spine-1\u2069 \u2068eth8\u2069")).toBeInTheDocument();
  });

  it("pluralizes and falls back to 'Unknown device' and 'any port', never an id (issue #2140)", () => {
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
    expect(screen.getByText("Unknown device \u2068eth9\u2069 to Unknown device any port")).toBeInTheDocument();
    expect(screen.getByText("Unknown device any port to Unknown device \u2068eth3\u2069")).toBeInTheDocument();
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
    // Operator text (a label, a port name) sits between U+2068 and U+2069; the words do not.
    expect(skippedEdgeText(edge)).toBe("Unknown device \u2068p1\u2069 to Unknown device \u2068p2\u2069");
    expect(skippedEdgeText(edge, { "dev-a": "A", "0123456789ab": "B" })).toBe(
      "\u2068A\u2069 \u2068p1\u2069 to \u2068B\u2069 \u2068p2\u2069",
    );
  });

  it("skippedEdgeText reads an empty port name as 'any port' and an empty label as 'Unnamed device', never an empty isolate (issues #1854, #2140)", () => {
    const edge = {
      edge_id: "e1",
      source_device_id: "0123456789ab",
      target_device_id: "dev-b",
      source_port_name: "",
      target_port_name: "p2",
    };
    expect(skippedEdgeText(edge, { "0123456789ab": "", "dev-b": "B" })).toBe(
      "Unnamed device any port to \u2068B\u2069 \u2068p2\u2069",
    );
  });

  it("skippedEdgeText holds a name with a stray U+2069, an open isolate, or a separator inside its isolate (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const edge = {
      edge_id: "e1",
      source_device_id: "dev-a",
      target_device_id: "dev-b",
      source_port_name: "p\u2069\u202E1\u2029\u2067x",
      target_port_name: null,
    };
    expect(skippedEdgeText(edge, { "dev-a": "sw\u2069\u202E-1", "dev-b": "B\n\u2066" })).toBe(
      "\u2068sw\u202E-1\u2069 \u2068p\u202E1 \u2067x\u2069\u2069 to \u2068B \u2066\u2069\u2069 any port",
    );
  });
});

// Issue #2140: the released and built lists name each end by its device's
// name and its port, as a skipped line does; an id is never shown.
describe("ForkSaveResultToast names devices in the detail lists (issue #2140)", () => {
  const LABELS = { aaaaaaaa1111: "leaf-1", bbbbbbbb2222: "spine-1", cccccccc3333: "spine-2" };

  it("names each end of a released and a built line by its device's name, each name in its own <bdi>", () => {
    render(<ForkSaveResultToast result={RESULT} deviceLabels={LABELS} onDismiss={vi.fn()} />);
    fireEvent.click(screen.getByRole("button", { name: "Show detail" }));
    expect(deltaLines()).toEqual(["leaf-1 eth1 to spine-1 eth2", "leaf-1 eth1 to spine-2 eth3"]);
    const [released] = deltaLineElements();
    const bdis = Array.from(released.querySelectorAll("bdi"), (b) => b.textContent);
    expect(bdis).toEqual(["leaf-1", "eth1", "spine-1", "eth2"]);
  });

  it.each([
    ["missing from the map", {}, "Unknown device"],
    ["labelled with an empty name", { aaaaaaaa1111: "", bbbbbbbb2222: "" }, "Unnamed device"],
  ])("a device %s reads as words outside any <bdi>, never its id", (_case, labels, words) => {
    const { container } = render(
      <ForkSaveResultToast
        result={{ ...RESULT, built: [] }}
        deviceLabels={labels}
        onDismiss={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Show detail" }));
    const [line] = deltaLineElements();
    expect(line.textContent).toBe(`${words} eth1 to ${words} eth2`);
    expect(Array.from(line.querySelectorAll("bdi"), (b) => b.textContent)).toEqual(["eth1", "eth2"]);
    expect(container.textContent).not.toMatch(/aaaaaaaa|bbbbbbbb/);
  });

  it("names one end and words the other when the map holds only one", () => {
    render(
      <ForkSaveResultToast
        result={{ ...RESULT, built: [] }}
        deviceLabels={{ bbbbbbbb2222: "spine-1" }}
        onDismiss={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Show detail" }));
    expect(deltaLines()).toEqual(["Unknown device eth1 to spine-1 eth2"]);
  });

  it("forkDeviceText answers a name, or words for a missing, empty, or non-own label", () => {
    expect(forkDeviceText("a", { a: "leaf-1" })).toEqual({ name: "leaf-1" });
    expect(forkDeviceText("a", { a: "" })).toEqual({ words: "Unnamed device" });
    expect(forkDeviceText("a", {})).toEqual({ words: "Unknown device" });
    expect(forkDeviceText("a")).toEqual({ words: "Unknown device" });
    expect(forkDeviceText("toString", {})).toEqual({ words: "Unknown device" });
  });

  const node = (data: unknown, type?: string) =>
    ({ id: "n", position: { x: 0, y: 0 }, data, ...(type ? { type } : {}) }) as never;

  it("forkSaveDeviceLabels keeps a stored device the save took off, and a saved label wins", () => {
    const labels = forkSaveDeviceLabels({ a: "leaf-1 renamed" }, [
      node({ device: { id: "a", name: "leaf-1" } }, "deviceNode"),
      node({ device: { id: "gone", name: "spine-9" } }),
    ]);
    expect(labels).toEqual({ a: "leaf-1 renamed", gone: "spine-9" });
  });

  it("forkSaveDeviceLabels reads stored nodes by shape: no element, no node without a device id, a name only as text", () => {
    const labels = forkSaveDeviceLabels({}, [
      node({ element: { label: "cloud" }, device: { id: "el", name: "x" } }, "networkElementNode"),
      node({ device: { name: "no id" } }),
      node({ device: { id: "" } }),
      node({ device: { id: "n1", name: null } }),
      node({ device: { id: "n2", name: { nested: true } } }),
      node({ device: { id: "n3", name: 7 } }),
      node({ templateName: "t" }, "dynamicPlaceholderNode"),
    ]);
    expect(labels).toEqual({ n1: "Unnamed device", n2: "Unnamed device", n3: "7" });
  });

  it("forkSaveDeviceLabels with no stored canvas is the saved labels", () => {
    expect(forkSaveDeviceLabels({ a: "A" }, null)).toEqual({ a: "A" });
    expect(forkSaveDeviceLabels({ a: "A" }, undefined)).toEqual({ a: "A" });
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
