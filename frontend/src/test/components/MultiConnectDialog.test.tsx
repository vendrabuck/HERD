import { render, screen, fireEvent, waitFor, within } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  SOURCE_DEVICE,
  TARGET_DEVICE,
  SOURCE_PORTS,
  TARGET_PORTS,
  EMPTY_PORTS,
  EMPTY_CONNECTIONS,
  mockStandardPorts,
  connectionFixture,
  failedQuery,
  wholeText,
} from "../fixtures/wiringFixtures";
import type { BulkConnectionResult } from "@/types/connection.types";
import type { Port } from "@/types/port.types";

const mockUsePorts = vi.fn();
const mockUseDeviceConnections = vi.fn();
const mockUsePaginatedDevices = vi.fn();

vi.mock("@/api/ports", () => ({
  usePorts: (...args: unknown[]) => mockUsePorts(...args),
}));
vi.mock("@/api/connections", () => ({
  BULK_CONNECTION_LIMIT: 200,
  useDeviceConnections: (...args: unknown[]) => mockUseDeviceConnections(...args),
}));
// The pickers query through useDeviceSearch (issue #1590); the mock keeps its
// two-character threshold and hands back the same stubbed device page.
vi.mock("@/api/inventory", () => ({
  usePaginatedDevices: (...args: unknown[]) => mockUsePaginatedDevices(...args),
  useDeviceSearch: (term: string) => {
    const active = term.trim().length >= 2;
    return { active, query: mockUsePaginatedDevices(active ? { search: term.trim() } : undefined) };
  },
}));

import { MultiConnectDialog } from "@/components/admin/connections/MultiConnectDialog";

const DEVICE_A_NAME = "spine-1";
const DEVICE_B_NAME = "leaf-2";

// Stable reference: a fresh object per mock call would churn every consumer
// memo the way a genuinely broken query client does.
const DEVICE_RESULTS = {
  data: {
    items: [
      { id: SOURCE_DEVICE, name: DEVICE_A_NAME, topology_type: "PHYSICAL" },
      { id: TARGET_DEVICE, name: DEVICE_B_NAME, topology_type: "PHYSICAL" },
    ],
  },
};

// Stable module-level slice, never a fresh literal inside a mock body: an
// array rebuilt per mock call is exactly the instability that loops the
// geometry effect.
const SOURCE_PORTS_MINUS_ETH1 = SOURCE_PORTS.slice(1);

const ALL_CREATED: BulkConnectionResult = {
  created: 1,
  rejected: 0,
  rows: [{ index: 0, status: "created", connection_id: "c1", error: null }],
};

function createdResult(n: number): BulkConnectionResult {
  return {
    created: n,
    rejected: 0,
    rows: Array.from({ length: n }, (_, index) => ({
      index,
      status: "created" as const,
      connection_id: `c${index}`,
      error: null,
    })),
  };
}

function baseProps(overrides: Partial<React.ComponentProps<typeof MultiConnectDialog>> = {}) {
  return {
    open: true,
    onSubmit: vi.fn().mockResolvedValue(ALL_CREATED),
    onReadAgain: vi.fn().mockResolvedValue(EMPTY_CONNECTIONS),
    onSuccess: vi.fn(),
    onCancel: vi.fn(),
    ...overrides,
  };
}

// A port named in a message or title sits in that sentence's <bdi> too (issue #1854).
function rowFor(text: string): HTMLElement {
  return screen.getByText(text, { ignore: "script, style, bdi" }).closest("[data-port-id]") as HTMLElement;
}

// The full mousedown/mouseup/click sequence a real plain click dispatches, with
// no intervening mousemove: the only path the dialog treats as a click.
function clickRow(row: HTMLElement) {
  fireEvent.mouseDown(row, { clientX: 0, clientY: 0 });
  fireEvent.mouseUp(row, { clientX: 0, clientY: 0 });
  fireEvent.click(row);
}

function clickPort(text: string) {
  clickRow(rowFor(text));
}

function connectViaClick(sourceText: string, targetText: string) {
  clickPort(sourceText);
  clickPort(targetText);
}

function dragPort(fromText: string, toText: string) {
  const fromRow = rowFor(fromText);
  const toRow = rowFor(toText);
  fireEvent.mouseDown(fromRow, { clientX: 0, clientY: 0 });
  fireEvent.mouseMove(window, { clientX: 50, clientY: 50 });
  fireEvent.mouseUp(toRow, { clientX: 50, clientY: 50 });
}

function pickDevice(label: string, name: string) {
  fireEvent.change(screen.getByLabelText(`Search ${label}`), { target: { value: "de" } });
  fireEvent.click(screen.getByRole("button", { name }));
}

function pickBothDevices(aName = DEVICE_A_NAME, bName = DEVICE_B_NAME) {
  pickDevice("Device A", aName);
  pickDevice("Device B", bName);
}

function ports(count: number, deviceId: string, prefix: string): Port[] {
  return Array.from({ length: count }, (_, i) => ({
    id: `${prefix}${i}`,
    device_id: deviceId,
    name: `${prefix}-${i}`,
    template_id: "t",
    template_name: null,
    template_icon: null,
    exclusive: true,
    field_data: {},
    field_data_withheld: false,
    created_at: "2026-01-01T00:00:00Z",
    updated_at: "2026-01-01T00:00:00Z",
  }));
}

// Five ports on ONE device, for the same-device ("loopback") 1:1 pairing
// tests below: enough ports to exercise adjacency, an odd leftover, and a
// manual line that consumes non-adjacent ports first.
const LOOPBACK_PORTS = ports(5, SOURCE_DEVICE, "lb");

// A single free port on one device: never enough to form one pair.
const SOLO_LOOPBACK_PORT = ports(1, SOURCE_DEVICE, "solo");

// Three ports on one device, named so a substring filter can hide exactly
// one of them (the renamed "bb-3") from a single column.
const FILTER_LOOPBACK_PORTS: Port[] = ports(3, SOURCE_DEVICE, "aa").map((p, i) =>
  i === 2 ? { ...p, name: "bb-3" } : p,
);

function mockLoopbackPorts(list: Port[]) {
  mockUsePorts.mockImplementation((deviceId: string) =>
    deviceId === SOURCE_DEVICE
      ? { data: list, isLoading: false }
      : { data: EMPTY_PORTS, isLoading: false },
  );
}

describe("MultiConnectDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
    mockUsePaginatedDevices.mockReturnValue(DEVICE_RESULTS);
  });

  it("before any device is picked, both columns are empty and nothing can be created", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    expect(screen.getAllByText("No device selected")).toHaveLength(2);
    expect(screen.getByText("Pick a device on each side to list its ports")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });

  it("Connect 1:1 in order refuses before both devices are picked", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByText("Pick a device on each side first")).toBeInTheDocument();
  });

  it("picking both devices lists their ports in two columns", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(screen.getByText("0/0/1")).toBeInTheDocument();
    expect(screen.queryByText("No device selected")).not.toBeInTheDocument();
  });

  it("click-to-connect stages a line and marks both ports used for the session", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();

    clickPort("eth1");
    expect(
      screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect")),
    ).toBeInTheDocument();

    clickPort("0/0/1");
    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
    expect(within(screen.getByTestId("port-row-sp1")).getByText("WIRED")).toBeInTheDocument();
    expect(within(screen.getByTestId("port-row-tp1")).getByText("WIRED")).toBeInTheDocument();
  });

  it("drag (mousedown, move past the threshold, mouseup on the other column) stages a line", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    dragPort("eth3", "0/0/2");
    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
  });

  it("the session-used hard block: a port already carrying a staged line refuses a second one", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");

    clickPort("eth1");
    expect(screen.getByText(wholeText("P", "eth1 already has a line in this session"))).toBeInTheDocument();
    // Still exactly one line: the refusal staged nothing.
    expect(screen.getByRole("button", { name: "Review (1)" })).toBeInTheDocument();
  });

  it("an already-cabled port is flagged CABLED but stays fully selectable (warn, never block)", async () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) {
        return {
          data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", "device-other", "x1")],
          isLoading: false,
        };
      }
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
    const onSubmit = vi.fn().mockResolvedValue(ALL_CREATED);
    render(<MultiConnectDialog {...baseProps({ onSubmit })} />);
    pickBothDevices();

    const eth1Row = screen.getByTestId("port-row-sp1");
    expect(within(eth1Row).getByText("CABLED")).toBeInTheDocument();
    expect(eth1Row.getAttribute("data-status")).toBe("free");
    expect(eth1Row).toHaveAttribute("tabindex", "0");

    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit.mock.calls[0][0]).toEqual([
      expect.objectContaining({ port_a: "eth1", port_b: "0/0/1" }),
    ]);
  });

  it("a port of a shared connection takes a cable: cabling decides on the chain, not the dialog", () => {
    const shared = [{ ...connectionFixture("c1", SOURCE_DEVICE, "eth1", "device-other", "x"), sharing: "shared" as const }];
    mockUseDeviceConnections.mockImplementation((id: string | undefined) => ({
      data: id === SOURCE_DEVICE ? shared : EMPTY_CONNECTIONS,
      isLoading: false,
    }));
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
  });

  it("a pair duplicating an existing connection is flagged, and is still confirmable", async () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) {
        return {
          data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", TARGET_DEVICE, "0/0/1")],
          isLoading: false,
        };
      }
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
    const onSubmit = vi.fn().mockResolvedValue(ALL_CREATED);
    const onSuccess = vi.fn();
    render(<MultiConnectDialog {...baseProps({ onSubmit, onSuccess })} />);
    pickBothDevices();

    connectViaClick("eth1", "0/0/1");
    expect(screen.getByTestId("duplicate-notice")).toHaveTextContent(
      "1 staged pair duplicates an existing connection",
    );
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    expect(within(screen.getByTestId("review-strip")).getByText("duplicate")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith(1));
  });

  it("a pair that does not match an existing connection is NOT flagged as a duplicate", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) {
        return {
          data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", TARGET_DEVICE, "0/0/1")],
          isLoading: false,
        };
      }
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    // Same source port, DIFFERENT target port: not the registered pair.
    connectViaClick("eth1", "0/0/2");
    expect(screen.queryByTestId("duplicate-notice")).not.toBeInTheDocument();
  });

  it("while connections are loading every path is inert: staging, 1:1, and confirm", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) return { data: undefined, isLoading: true };
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();

    expect(screen.getAllByText("Loading ports...")).toHaveLength(1);
    expect(rowFor("0/0/1")).toHaveAttribute("aria-disabled", "true");
    clickPort("0/0/1");
    expect(rowFor("0/0/1")).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Connect 1:1 in order" })).toBeDisabled();
    expect(screen.queryByText("WIRED")).not.toBeInTheDocument();
  });

  it("mounts without an infinite render loop when both queries are still undefined", () => {
    // The regression guard: a per-render `= []` default for undefined query
    // data churns the geometry effect's dependencies forever. jsdom never
    // caught this class of bug by layout, only by the update-depth crash.
    mockUsePorts.mockReturnValue({ data: undefined, isLoading: true });
    mockUseDeviceConnections.mockReturnValue({ data: undefined, isLoading: true });
    render(<MultiConnectDialog {...baseProps()} />);
    expect(() => pickBothDevices()).not.toThrow();
    expect(screen.getAllByText("Loading ports...")).toHaveLength(2);
  });

  it("filtering narrows a column, and the two empty states are distinct", () => {
    mockUsePorts.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) return { data: SOURCE_PORTS, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: EMPTY_PORTS, isLoading: false };
      return { data: EMPTY_PORTS, isLoading: false };
    });
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();

    // Device B has no ports at all.
    expect(screen.getByText("No ports configured")).toBeInTheDocument();

    const filterInput = screen.getByLabelText("Filter source ports");
    fireEvent.change(filterInput, { target: { value: "eth1" } });
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(screen.queryByText("eth2")).not.toBeInTheDocument();

    // Filtered to nothing is NOT the same state as no ports configured.
    fireEvent.change(filterInput, { target: { value: "zzz" } });
    expect(screen.getByText("No ports match")).toBeInTheDocument();

    fireEvent.change(filterInput, { target: { value: "" } });
    expect(screen.getByText("eth2")).toBeInTheDocument();
  });

  it("Connect 1:1 in order pairs only the ports the active filters leave visible", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth1" } });
    fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "0/0/1" } });

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    const strip = screen.getByTestId("review-strip");
    expect(within(strip).getByText("eth1")).toBeInTheDocument();
    expect(within(strip).getByText("0/0/1")).toBeInTheDocument();
  });

  it("Connect 1:1 in order pairs the remaining free ports and skips staged ones", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByRole("button", { name: "Create 3 connections" })).toBeEnabled();
  });

  it("Connect 1:1 in order states plainly when nothing is left to pair", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByText("No free ports left to pair")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create 3 connections" })).toBeEnabled();
  });

  it("removing a line frees both of its ports again", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");

    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    fireEvent.click(screen.getByLabelText("Remove eth1 to 0/0/1"));

    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
    expect(within(screen.getByTestId("port-row-sp1")).queryByText("WIRED")).not.toBeInTheDocument();
    // Freed means re-stageable.
    connectViaClick("eth1", "0/0/1");
    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
  });

  it("the line pill selects a line and its delete button removes it", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");

    fireEvent.click(screen.getByLabelText("Select line eth1 to 0/0/1"));
    fireEvent.click(screen.getByLabelText("Delete line eth1 to 0/0/1"));
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });

  it("the same port cannot be connected to itself when one device is on both sides", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices(DEVICE_A_NAME, DEVICE_A_NAME);
    // Both columns list the same device's ports, so the row testids repeat.
    const [sourceEth1, targetEth1] = screen.getAllByTestId("port-row-sp1");
    clickRow(sourceEth1);
    clickRow(targetEth1);

    expect(screen.getByText("Cannot connect a port to itself")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });

  it("Connect 1:1 in order pairs adjacent free ports when the same device is picked on both sides", () => {
    // Both columns list the same device's ports (loopback cabling): pairing
    // by column index would connect every port to itself (issue #585), so
    // instead the free ports are paired ADJACENTLY: (eth1, eth2), with the
    // odd eth3 left over.
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices(DEVICE_A_NAME, DEVICE_A_NAME);

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
    expect(screen.getByLabelText("Select line eth1 to eth2")).toBeInTheDocument();
    expect(screen.getAllByLabelText(/^Select line /)).toHaveLength(1);
    // eth3 is the odd leftover: still free, in neither staged line.
    const [eth3Row] = screen.getAllByTestId("port-row-sp3");
    expect(eth3Row.getAttribute("data-status")).toBe("free");
  });

  it("Connect 1:1 in order leaves an odd free port unpaired on a same-device pick", () => {
    mockLoopbackPorts(LOOPBACK_PORTS);
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices(DEVICE_A_NAME, DEVICE_A_NAME);

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    expect(screen.getByRole("button", { name: "Create 2 connections" })).toBeEnabled();
    expect(screen.getByLabelText("Select line lb-0 to lb-1")).toBeInTheDocument();
    expect(screen.getByLabelText("Select line lb-2 to lb-3")).toBeInTheDocument();
    expect(screen.getAllByLabelText(/^Select line /)).toHaveLength(2);
    // lb-4 is the odd leftover: still free, in neither staged line.
    const [lb4Row] = screen.getAllByTestId("port-row-lb4");
    expect(lb4Row.getAttribute("data-status")).toBe("free");
  });

  it("Connect 1:1 in order pairs the remaining free ports adjacently after a manual asymmetric line, never reusing a used port", () => {
    // Stage lb0(source) <-> lb2(target) manually first (a non-adjacent pair,
    // so the remaining free ports are lb1, lb3, lb4, not a clean prefix).
    // Both lb0 and lb2 become unavailable on BOTH sides (same device), so the
    // bulk pairing must skip them entirely rather than reusing either, and
    // pair what remains ADJACENTLY: (lb1, lb3), with lb4 left over.
    mockLoopbackPorts(LOOPBACK_PORTS);
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices(DEVICE_A_NAME, DEVICE_A_NAME);
    const [sourceLb0] = screen.getAllByTestId("port-row-lb0");
    const [, targetLb2] = screen.getAllByTestId("port-row-lb2");
    clickRow(sourceLb0);
    clickRow(targetLb2);
    expect(screen.getByRole("button", { name: "Review (1)" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    expect(screen.getByRole("button", { name: "Create 2 connections" })).toBeEnabled();
    expect(screen.getByLabelText("Select line lb-0 to lb-2")).toBeInTheDocument();
    expect(screen.getByLabelText("Select line lb-1 to lb-3")).toBeInTheDocument();
    expect(screen.getAllByLabelText(/^Select line /)).toHaveLength(2);
    const [lb4Row] = screen.getAllByTestId("port-row-lb4");
    expect(lb4Row.getAttribute("data-status")).toBe("free");
  });

  it("Connect 1:1 in order requires at least two free ports on a same-device pick", () => {
    mockLoopbackPorts(SOLO_LOOPBACK_PORT);
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices(DEVICE_A_NAME, DEVICE_A_NAME);

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    expect(screen.getByText("Need at least two free ports to pair")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });

  it("Connect 1:1 in order intersects the two columns' filters before pairing on a same-device pick", () => {
    // FILTER_LOOPBACK_PORTS is aa-0, aa-1, bb-3. Filtering the target column
    // to "aa" hides bb-3 there while it stays visible (and free) in the
    // unfiltered source column: bb-3 must NOT be paired, since a port only
    // visible in one column is not pairable in either direction.
    mockLoopbackPorts(FILTER_LOOPBACK_PORTS);
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices(DEVICE_A_NAME, DEVICE_A_NAME);
    fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "aa" } });

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
    expect(screen.getByLabelText("Select line aa-0 to aa-1")).toBeInTheDocument();
    expect(screen.getAllByLabelText(/^Select line /)).toHaveLength(1);
    // bb-3 only renders in the (unfiltered) source column now.
    const bb3Row = screen.getByTestId("port-row-aa2");
    expect(bb3Row.getAttribute("data-status")).toBe("free");
  });

  it("stamps the batch connection type and notes onto every submitted item", async () => {
    const onSubmit = vi.fn().mockResolvedValue(createdResult(2));
    render(<MultiConnectDialog {...baseProps({ onSubmit })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    connectViaClick("eth3", "0/0/2");

    fireEvent.change(screen.getByLabelText("Connection type"), { target: { value: "fiber" } });
    fireEvent.change(screen.getByLabelText("Notes"), { target: { value: "rack 4 recable" } });
    fireEvent.click(screen.getByRole("button", { name: "Create 2 connections" }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    expect(onSubmit.mock.calls[0][0]).toEqual([
      {
        device_a_id: SOURCE_DEVICE,
        port_a: "eth1",
        device_b_id: TARGET_DEVICE,
        port_b: "0/0/1",
        connection_type: "fiber",
        notes: "rack 4 recable",
      },
      {
        device_a_id: SOURCE_DEVICE,
        port_a: "eth3",
        device_b_id: TARGET_DEVICE,
        port_b: "0/0/2",
        connection_type: "fiber",
        notes: "rack 4 recable",
      },
    ]);
  });

  it("defaults the type to ethernet and omits notes when the field is blank", async () => {
    const onSubmit = vi.fn().mockResolvedValue(ALL_CREATED);
    render(<MultiConnectDialog {...baseProps({ onSubmit })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    fireEvent.change(screen.getByLabelText("Connection type"), { target: { value: "  " } });
    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));

    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(1));
    const [item] = onSubmit.mock.calls[0][0];
    expect(item.connection_type).toBe("ethernet");
    expect("notes" in item).toBe(false);
  });

  it("a fully created batch reports the created count and clears staging", async () => {
    const onSubmit = vi.fn().mockResolvedValue(createdResult(2));
    const onSuccess = vi.fn();
    render(<MultiConnectDialog {...baseProps({ onSubmit, onSuccess })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    connectViaClick("eth3", "0/0/2");
    fireEvent.click(screen.getByRole("button", { name: "Create 2 connections" }));

    await waitFor(() => expect(onSuccess).toHaveBeenCalledWith(2));
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
    expect(screen.queryByTestId("submit-summary")).not.toBeInTheDocument();
  });

  it("PARTIAL SUCCESS is never reported as success: rejected rows stay staged with their reason", async () => {
    const onSubmit = vi.fn().mockResolvedValue({
      created: 1,
      rejected: 1,
      rows: [
        { index: 0, status: "created", connection_id: "c1", error: null },
        {
          index: 1,
          status: "rejected",
          connection_id: null,
          error: "Cannot connect a port to itself",
        },
      ],
    } satisfies BulkConnectionResult);
    const onSuccess = vi.fn();
    render(<MultiConnectDialog {...baseProps({ onSubmit, onSuccess })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    connectViaClick("eth3", "0/0/2");
    fireEvent.click(screen.getByRole("button", { name: "Create 2 connections" }));

    await waitFor(() =>
      expect(screen.getByTestId("submit-summary")).toHaveTextContent(
        "Created 1 of 2 connections, 1 rejected. Fix the flagged lines and retry.",
      ),
    );
    // The success channel never fires for a partial batch.
    expect(onSuccess).not.toHaveBeenCalled();

    // Only the rejected pair is still staged, carrying the server's reason,
    // so a retry re-sends the failure and not the created row.
    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();
    const strip = screen.getByTestId("review-strip");
    expect(within(strip).getByText("eth3")).toBeInTheDocument();
    expect(within(strip).queryByText("eth1")).not.toBeInTheDocument();
    expect(within(strip).getByText("Cannot connect a port to itself")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    await waitFor(() => expect(onSubmit).toHaveBeenCalledTimes(2));
    expect(onSubmit.mock.calls[1][0]).toEqual([
      expect.objectContaining({ port_a: "eth3", port_b: "0/0/2" }),
    ]);
  });

  it("a request failure surfaces the server detail and keeps every line staged", async () => {
    const onSubmit = vi
      .fn()
      .mockRejectedValue({ response: { status: 409, data: { detail: "Admin role required" } } });
    const onSuccess = vi.fn();
    render(<MultiConnectDialog {...baseProps({ onSubmit, onSuccess })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    connectViaClick("eth3", "0/0/2");
    fireEvent.click(screen.getByRole("button", { name: "Create 2 connections" }));

    await waitFor(() => expect(screen.getByText("Admin role required")).toBeInTheDocument());
    expect(onSuccess).not.toHaveBeenCalled();
    expect(screen.getByRole("button", { name: "Create 2 connections" })).toBeEnabled();
  });

  // What Create ends in is read out once, and again after each retry (issue #2508).
  it("each refused or partly refused batch, and each failed request, is one new alert", async () => {
    const refused = (created: number): BulkConnectionResult => ({
      created,
      rejected: 1,
      rows: [0, 1].slice(0, created + 1).map((index) => ({
        index,
        status: index < created ? ("created" as const) : ("rejected" as const),
        connection_id: index < created ? "c" : null,
        error: index < created ? null : "no",
      })),
    });
    const onSubmit = vi
      .fn()
      .mockResolvedValueOnce(refused(1))
      .mockResolvedValueOnce(refused(0))
      .mockResolvedValueOnce(refused(0))
      .mockRejectedValueOnce({ response: { status: 503, data: { detail: "cabling is down" } } })
      .mockRejectedValueOnce({ response: { status: 503, data: { detail: "cabling is down" } } });
    render(<MultiConnectDialog {...baseProps({ onSubmit })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    connectViaClick("eth2", "0/0/2");
    const seen = new Set<Element>();
    const words = [
      "Created 1 of 2 connections, 1 rejected. Fix the flagged lines and retry.",
      "Created 0 of 1 connection, 1 rejected. Fix the flagged lines and retry.",
      "Created 0 of 1 connection, 1 rejected. Fix the flagged lines and retry.",
      "cabling is down",
      "cabling is down",
    ];
    for (const text of words) {
      fireEvent.click(screen.getByRole("button", { name: /^Create \d connections?$/ }));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      expect(await screen.findByRole("alert")).toHaveTextContent(text);
      seen.add(screen.getByRole("alert"));
      await screen.findByRole("button", { name: "Create 1 connection" });
    }
    expect(seen.size).toBe(words.length);
    // Another device takes the last word back: it was about the lines that went.
    onSubmit.mockResolvedValueOnce(refused(0));
    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    await screen.findByTestId("submit-summary");
    fireEvent.click(screen.getAllByRole("button", { name: "Change" })[0]);
    expect(screen.queryByTestId("submit-summary")).not.toBeInTheDocument();
  });

  it("each refusal of its own is an alert, gone when it is answered", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByRole("alert")).toHaveTextContent("Pick a device on each side first");
    pickBothDevices();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getAllByRole("button", { name: "Change" })[0]);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Staged connections were cleared because the device changed",
    );
    pickDevice("Device A", DEVICE_A_NAME);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("refuses to submit a batch past the server cap instead of letting the whole batch fail", async () => {
    const bigSource = ports(210, SOURCE_DEVICE, "sa");
    const bigTarget = ports(210, TARGET_DEVICE, "tb");
    mockUsePorts.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) return { data: bigSource, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: bigTarget, isLoading: false };
      return { data: EMPTY_PORTS, isLoading: false };
    });
    const onSubmit = vi.fn().mockResolvedValue(ALL_CREATED);
    render(<MultiConnectDialog {...baseProps({ onSubmit })} />);
    pickBothDevices();
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    fireEvent.click(screen.getByRole("button", { name: "Create 210 connections" }));
    expect(
      within(screen.getByRole("alert")).getByText("Batches are capped at 200 connections; remove some lines"),
    ).toBeInTheDocument();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("changing a device clears the staged lines and says so", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    expect(screen.getByRole("button", { name: "Create 1 connection" })).toBeEnabled();

    // The Change button on the A-side picker; the staged port ids belong to
    // the device being replaced, so they cannot survive.
    fireEvent.click(screen.getAllByRole("button", { name: "Change" })[0]);
    expect(
      screen.getByText("Staged connections were cleared because the device changed"),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });

  it("cancel closes without submitting", () => {
    const onCancel = vi.fn();
    const onSubmit = vi.fn();
    render(<MultiConnectDialog {...baseProps({ onCancel, onSubmit })} />);
    pickBothDevices();
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalled();
    expect(onSubmit).not.toHaveBeenCalled();
  });

  it("re-arming: clicking the armed port again disarms it", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    clickPort("eth1");
    expect(screen.getByText(/selected\. Click a port on the other side/)).toBeInTheDocument();
    clickPort("eth1");
    expect(
      screen.getByText("Drag from one port to another, or click one then the other"),
    ).toBeInTheDocument();
  });

  it("Connect 1:1 in order drops a stale arm instead of leaving it dangling", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    clickPort("eth1");
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    // eth1 was wired by the bulk action, so the arm pointing at it must go.
    expect(
      screen.queryByText(wholeText("P", "eth1 selected. Click a port on the other side to connect")),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create 3 connections" })).toBeEnabled();
  });

  it("an armed port that went away in a refetch is re-validated at completion time", () => {
    const props = baseProps();
    const { rerender } = render(<MultiConnectDialog {...props} />);
    pickBothDevices();
    clickPort("eth1");
    expect(
      screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect")),
    ).toBeInTheDocument();

    // eth1 is deleted from the device and the ports query refetches. The arm
    // still points at it, so completion must refuse rather than stage a line
    // against a port that no longer exists.
    mockUsePorts.mockImplementation((deviceId: string | undefined) => {
      if (deviceId === SOURCE_DEVICE) return { data: SOURCE_PORTS_MINUS_ETH1, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: TARGET_PORTS, isLoading: false };
      return { data: EMPTY_PORTS, isLoading: false };
    });
    rerender(<MultiConnectDialog {...props} />);

    clickPort("0/0/1");
    expect(
      screen.getByText(wholeText("P", "eth1 is no longer available; pick a port again")),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });

  describe("a port name holding a stray U+2069, an open isolate, and a separator (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const TRICKY = "eth\u2069\u202E-1\u2029\u2067x";
    const SHOWN = "eth\u202E-1 \u2067x\u2069";
    const trickySource = SOURCE_PORTS.map((p, i) => (i === 0 ? { ...p, name: TRICKY } : p));
    const clickSp1 = () => clickRow(screen.getByTestId("port-row-sp1"));
    /** `element` holds each name in its own <bdi>, and reads `text` in all. */
    const contained = (element: Element, names: string[], text: string) => {
      const bdis = element.querySelectorAll("bdi");
      expect(Array.from(bdis, (b) => b.textContent)).toEqual(names);
      bdis.forEach((b) => expect(b).toHaveClass("[overflow-wrap:anywhere]"));
      expect(element.textContent).toBe(text);
    };

    beforeEach(() => {
      mockUsePorts.mockImplementation((deviceId: string | undefined) => {
        if (deviceId === SOURCE_DEVICE) return { data: trickySource, isLoading: false };
        if (deviceId === TARGET_DEVICE) return { data: TARGET_PORTS, isLoading: false };
        return { data: EMPTY_PORTS, isLoading: false };
      });
    });

    it("is contained in the armed hint, the line-in-session message, and the selected line", () => {
      render(<MultiConnectDialog {...baseProps()} />);
      pickBothDevices();
      clickSp1();
      const armed = `${SHOWN} selected. Click a port on the other side to connect`;
      contained(screen.getByText(wholeText("P", armed)), [SHOWN], armed);

      clickPort("0/0/1");
      clickSp1();
      const again = `${SHOWN} already has a line in this session`;
      contained(screen.getByText(wholeText("P", again)), [SHOWN], again);

      // Each control's accessible name keeps the raw text.
      fireEvent.click(screen.getByRole("button", { name: `Select line ${TRICKY} to 0/0/1` }));
      const line = `${SHOWN} to 0/0/1`;
      contained(screen.getByText(wholeText("SPAN", line)), [SHOWN, "0/0/1"], line);
      expect(screen.getByRole("button", { name: `Delete line ${TRICKY} to 0/0/1` })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
      expect(
        within(screen.getByTestId("review-strip")).getByRole("button", { name: `Remove ${TRICKY} to 0/0/1` }),
      ).toBeInTheDocument();
    });

    it("is contained in the no-longer-available message", () => {
      const props = baseProps();
      const { rerender } = render(<MultiConnectDialog {...props} />);
      pickBothDevices();
      clickSp1();
      mockUsePorts.mockImplementation((deviceId: string | undefined) => {
        if (deviceId === SOURCE_DEVICE) return { data: SOURCE_PORTS_MINUS_ETH1, isLoading: false };
        if (deviceId === TARGET_DEVICE) return { data: TARGET_PORTS, isLoading: false };
        return { data: EMPTY_PORTS, isLoading: false };
      });
      rerender(<MultiConnectDialog {...props} />);
      clickPort("0/0/1");
      const gone = `${SHOWN} is no longer available; pick a port again`;
      contained(screen.getByText(wholeText("P", gone)), [SHOWN], gone);
    });
  });

  it("target ports come from device B, not device A", () => {
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    const targetColumn = screen.getByTestId("port-column-target");
    expect(within(targetColumn).getByText("0/0/1")).toBeInTheDocument();
    expect(within(targetColumn).queryByText("eth1")).not.toBeInTheDocument();
    expect(TARGET_PORTS.map((p) => p.name)).toContain("0/0/1");
  });
});

// Issue #1320: the default create surface on the Connections page shows a
// failed ports or connections read as a load error with Retry, never as "No
// ports configured" or as every port free to cable.
describe("MultiConnectDialog load failures", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
    mockUsePaginatedDevices.mockReturnValue(DEVICE_RESULTS);
  });

  it("a failed ports read on Device A shows the load error in its column", () => {
    const refetch = vi.fn();
    const failed = failedQuery("inventory is down", refetch);
    mockUsePorts.mockImplementation((deviceId: string) =>
      deviceId === SOURCE_DEVICE ? failed : { data: TARGET_PORTS, isLoading: false },
    );
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    const column = screen.getByTestId("port-column-source");
    expect(within(column).getByRole("alert")).toHaveTextContent(
      "Could not load this device's ports. inventory is down",
    );
    expect(within(column).queryByText("No ports configured")).not.toBeInTheDocument();
    fireEvent.click(within(column).getByRole("button", { name: "Retry loading this device's ports" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("a failed connections read on Device B leaves nothing to stage", () => {
    const refetch = vi.fn();
    const failed = failedQuery("cabling is down", refetch);
    mockUseDeviceConnections.mockImplementation((deviceId: string | undefined) =>
      deviceId === TARGET_DEVICE ? failed : { data: EMPTY_CONNECTIONS, isLoading: false },
    );
    render(<MultiConnectDialog {...baseProps()} />);
    pickBothDevices();
    const column = screen.getByTestId("port-column-target");
    expect(within(column).getByRole("alert")).toHaveTextContent(
      "Could not load this device's connections. cabling is down",
    );
    expect(within(column).queryByText("0/0/1")).not.toBeInTheDocument();
    clickPort("eth1");
    expect(screen.queryByText(/selected\. Click a port/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create connections" })).toBeDisabled();
  });
});
