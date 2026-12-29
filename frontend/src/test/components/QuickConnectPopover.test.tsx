import { render, screen, fireEvent } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  SOURCE_DEVICE,
  TARGET_DEVICE,
  OTHER_DEVICE,
  SOURCE_PORTS,
  TARGET_PORTS,
  EMPTY_PORTS,
  EMPTY_CONNECTIONS,
  mockStandardPorts,
  mockNoConnections,
  connectionFixture,
  failedQuery,
} from "../fixtures/wiringFixtures";

const mockUsePorts = vi.fn();
const mockUseDeviceConnections = vi.fn();

vi.mock("@/api/ports", () => ({
  usePorts: (...args: unknown[]) => mockUsePorts(...args),
}));
vi.mock("@/api/connections", () => ({
  useDeviceConnections: (...args: unknown[]) => mockUseDeviceConnections(...args),
}));

import { QuickConnectPopover } from "@/components/topology-editor/QuickConnectPopover";

function baseProps(overrides: Partial<React.ComponentProps<typeof QuickConnectPopover>> = {}) {
  return {
    open: true,
    sourceDeviceId: SOURCE_DEVICE,
    sourceDeviceName: "dut-01",
    targetDeviceId: TARGET_DEVICE,
    targetDeviceName: "switch-01",
    defaultLayer: "L1" as const,
    onConfirm: vi.fn(),
    onCancel: vi.fn(),
    onEscalate: vi.fn(),
    ...overrides,
  };
}

// Restores the OLD ConnectionModal semantics (issue #517 review item 1): a
// port with ANY registered physical connection, cabled to any device at
// all, is selectable and carries no suffix; an uncabled port is selectable
// too but flagged "(no cable)". Nothing is disabled by cabling state.
describe("QuickConnectPopover - cabling semantics", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockNoConnections(mockUseDeviceConnections);
  });

  it("appends '(no cable)' to ports with no physical connection", () => {
    render(<QuickConnectPopover {...baseProps()} />);
    const labels = screen.getAllByRole("option", { hidden: true }).map((o) => o.textContent);
    expect(labels).toContain("\u2068eth1\u2069 (no cable)");
    expect(labels).toContain("\u2068eth2\u2069 (no cable)");
    expect(labels).toContain("\u20680/0/1\u2069 (no cable)");
    expect(labels).toContain("\u20680/0/2\u2069 (no cable)");
  });

  it("omits '(no cable)' for a port with an existing physical connection, to ANY device (HERD fabric shape: DUT through an L1 switch, not directly to the counterpart)", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) {
        return { data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", OTHER_DEVICE, "eth9")], isLoading: false };
      }
      return { data: [], isLoading: false };
    });
    render(<QuickConnectPopover {...baseProps()} />);
    const labels = screen.getAllByRole("option", { hidden: true }).map((o) => o.textContent);
    expect(labels).toContain("\u2068eth1\u2069"); // cabled (to a third device), no suffix
    expect(labels).toContain("\u2068eth2\u2069 (no cable)");
  });

  it("no option is ever disabled by cabling state alone", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) {
        return { data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", OTHER_DEVICE, "x1")], isLoading: false };
      }
      return { data: [], isLoading: false };
    });
    render(<QuickConnectPopover {...baseProps()} />);
    const options = screen.getAllByRole("option", { hidden: true }) as HTMLOptionElement[];
    expect(options.every((o) => !o.disabled)).toBe(true);
  });

  it("shows warning text when a selected source port is uncabled", () => {
    render(<QuickConnectPopover {...baseProps()} />);
    const [sourceSelect] = screen.getAllByRole("combobox", { hidden: true });
    fireEvent.change(sourceSelect, { target: { value: "sp1" } });
    expect(screen.getByText("This port has no physical cable connected")).toBeInTheDocument();
  });

  it("shows no warning for a selected port that is cabled", () => {
    const cabled = [connectionFixture("c1", SOURCE_DEVICE, "eth1", OTHER_DEVICE, "eth9")];
    mockUseDeviceConnections.mockImplementation((id: string) => ({
      data: id === SOURCE_DEVICE ? cabled : EMPTY_CONNECTIONS,
      isLoading: false,
    }));
    render(<QuickConnectPopover {...baseProps()} />);
    fireEvent.change(screen.getAllByRole("combobox")[0], { target: { value: "sp1" } });
    expect(screen.queryByText("This port has no physical cable connected")).not.toBeInTheDocument();
  });

  it("sets portsCabled=false on the edge data when either port is uncabled", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) {
        return { data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", OTHER_DEVICE, "eth9")], isLoading: false };
      }
      return { data: [], isLoading: false };
    });
    const props = baseProps();
    render(<QuickConnectPopover {...props} />);
    const [sourceSelect, targetSelect] = screen.getAllByRole("combobox", { hidden: true });
    fireEvent.change(sourceSelect, { target: { value: "sp1" } }); // cabled
    fireEvent.change(targetSelect, { target: { value: "tp1" } }); // uncabled

    fireEvent.click(screen.getByText("Connect", { selector: "button" }));
    expect(props.onConfirm).toHaveBeenCalledWith(expect.objectContaining({ portsCabled: false }));
  });

  it("sets portsCabled=true when both ports have cables, restoring the intent of the ported-forward ConnectionModal test", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) {
        return { data: [connectionFixture("c1", SOURCE_DEVICE, "eth1", OTHER_DEVICE, "eth9")], isLoading: false };
      }
      if (deviceId === TARGET_DEVICE) {
        return { data: [connectionFixture("c2", OTHER_DEVICE, "eth7", TARGET_DEVICE, "0/0/1")], isLoading: false };
      }
      return { data: [], isLoading: false };
    });
    const props = baseProps();
    render(<QuickConnectPopover {...props} />);
    const [sourceSelect, targetSelect] = screen.getAllByRole("combobox", { hidden: true });
    fireEvent.change(sourceSelect, { target: { value: "sp1" } });
    fireEvent.change(targetSelect, { target: { value: "tp1" } });
    fireEvent.click(screen.getByText("Connect", { selector: "button" }));
    expect(props.onConfirm).toHaveBeenCalledWith(expect.objectContaining({ portsCabled: true }));
  });

  it("disables Connect until both ports are selected", () => {
    render(<QuickConnectPopover {...baseProps()} />);
    const connect = screen.getByText("Connect", { selector: "button" }) as HTMLButtonElement;
    expect(connect.disabled).toBe(true);
    const [sourceSelect, targetSelect] = screen.getAllByRole("combobox", { hidden: true });
    fireEvent.change(sourceSelect, { target: { value: "sp1" } });
    expect(connect.disabled).toBe(true);
    fireEvent.change(targetSelect, { target: { value: "tp1" } });
    expect(connect.disabled).toBe(false);
  });

  it("while connections are loading, neither side can be picked and Connect stays disabled", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: undefined, isLoading: true };
      return { data: [], isLoading: false };
    });
    render(<QuickConnectPopover {...baseProps()} />);
    expect(screen.getByText("Loading ports...")).toBeInTheDocument();
    const targetSelect = screen.getByRole("combobox", { hidden: true });
    expect(targetSelect).toBeDisabled();
    fireEvent.change(targetSelect, { target: { value: "tp1" } });
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
  });

  it("confirming emits the picked ports, names, and layer", () => {
    const onConfirm = vi.fn();
    render(<QuickConnectPopover {...baseProps({ onConfirm })} />);
    const [sourceSelect, targetSelect] = screen.getAllByRole("combobox", { hidden: true });
    fireEvent.change(sourceSelect, { target: { value: "sp1" } });
    fireEvent.change(targetSelect, { target: { value: "tp1" } });
    fireEvent.click(screen.getByRole("button", { name: "L3" }));
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));

    expect(onConfirm).toHaveBeenCalledWith(
      expect.objectContaining({
        source_port_id: "sp1",
        source_port_name: "eth1",
        target_port_id: "tp1",
        target_port_name: "0/0/1",
        layer: "L3",
      }),
    );
  });

  it("Open wiring dialog invokes the escalation callback", () => {
    const onEscalate = vi.fn();
    render(<QuickConnectPopover {...baseProps({ onEscalate })} />);
    fireEvent.click(screen.getByRole("button", { name: "Open wiring dialog" }));
    expect(onEscalate).toHaveBeenCalled();
  });

  it("a port already wired to the counterpart by an existing canvas edge is disabled with '(already connected)' (review item 8)", () => {
    render(
      <QuickConnectPopover
        {...baseProps({
          existingWiredSourcePortIds: new Set(["sp1"]),
          existingWiredTargetPortIds: new Set(["tp1"]),
        })}
      />,
    );
    const options = screen.getAllByRole("option", { hidden: true }) as HTMLOptionElement[];
    const sourceDisabled = options.find((o) => o.value === "sp1")!;
    expect(sourceDisabled.disabled).toBe(true);
    expect(sourceDisabled.textContent).toBe("\u2068eth1\u2069 (already connected)");
    const targetDisabled = options.find((o) => o.value === "tp1")!;
    expect(targetDisabled.disabled).toBe(true);
    expect(targetDisabled.textContent).toBe("\u20680/0/1\u2069 (already connected)");

    const freeOption = options.find((o) => o.value === "sp2")!;
    expect(freeOption.disabled).toBe(false);
  });

  describe("with one device on both sides", () => {
    const oneDevice = (overrides = {}) =>
      baseProps({ targetDeviceId: SOURCE_DEVICE, targetDeviceName: "dut-01", ...overrides });
    const optionsOf = (select: HTMLElement) =>
      Array.from(select.querySelectorAll("option"), (o) => [o.value, o.disabled, o.textContent]);

    it("the port picked on either side is not offered on the other, and is on its own", () => {
      render(<QuickConnectPopover {...oneDevice()} />);
      const selects = screen.getAllByRole("combobox");
      for (const [here, there] of [selects, [...selects].reverse()]) {
        fireEvent.change(here, { target: { value: "sp1" } });
        expect(optionsOf(there)[1]).toEqual(["sp1", true, "\u2068eth1\u2069 (already picked)"]);
        expect(optionsOf(there)[2]).toEqual(["sp2", false, "\u2068eth2\u2069 (no cable)"]);
        expect(optionsOf(here)[1]).toEqual(["sp1", false, "\u2068eth1\u2069 (no cable)"]);
        fireEvent.change(here, { target: { value: "" } });
      }
    });

    it("a port picked on both sides some other way than an option is not connected", () => {
      const onConfirm = vi.fn();
      render(<QuickConnectPopover {...oneDevice({ onConfirm })} />);
      const [source, target] = screen.getAllByRole("combobox");
      fireEvent.change(source, { target: { value: "sp1" } });
      fireEvent.change(target, { target: { value: "sp1" } });
      expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
      fireEvent.change(target, { target: { value: "sp2" } });
      fireEvent.click(screen.getByRole("button", { name: "Connect" }));
      expect(onConfirm).toHaveBeenCalledTimes(1);
    });
  });

  it("two devices may join ports of one name", () => {
    const twins = [{ ...TARGET_PORTS[0], name: "eth1" }];
    mockUsePorts.mockImplementation((id: string) => ({
      data: id === SOURCE_DEVICE ? SOURCE_PORTS : twins,
      isLoading: false,
    }));
    render(<QuickConnectPopover {...baseProps()} />);
    const [source, target] = screen.getAllByRole("combobox");
    fireEvent.change(source, { target: { value: "sp1" } });
    fireEvent.change(target, { target: { value: "tp1" } });
    expect(screen.getByRole("button", { name: "Connect" })).toBeEnabled();
  });

  it.each([
    ["left the list", { ports: SOURCE_PORTS.slice(1), connections: EMPTY_CONNECTIONS }],
    [
      "became a backbone port",
      {
        ports: SOURCE_PORTS,
        connections: [
          { ...connectionFixture("c1", SOURCE_DEVICE, "eth1", OTHER_DEVICE, "x"), sharing: "shared" as const },
        ],
      },
    ],
  ])("a picked port that %s before Connect is not connected", (_what, now) => {
    render(<QuickConnectPopover {...baseProps()} />);
    const [source, target] = screen.getAllByRole("combobox");
    fireEvent.change(source, { target: { value: "sp1" } });
    mockUsePorts.mockImplementation((id: string) => ({
      data: id === SOURCE_DEVICE ? now.ports : TARGET_PORTS,
      isLoading: false,
    }));
    mockUseDeviceConnections.mockImplementation((id: string) => ({
      data: id === SOURCE_DEVICE ? now.connections : EMPTY_CONNECTIONS,
      isLoading: false,
    }));
    fireEvent.change(target, { target: { value: "tp1" } });
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
  });

  it("a device with no ports shows the disabled empty-state select (review item 9)", () => {
    mockUsePorts.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: EMPTY_PORTS, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: TARGET_PORTS, isLoading: false };
      return { data: EMPTY_PORTS, isLoading: false };
    });
    render(<QuickConnectPopover {...baseProps()} />);
    expect(screen.getByText("No ports configured")).toBeInTheDocument();
    const selects = screen.getAllByRole("combobox", { hidden: true }) as HTMLSelectElement[];
    expect(selects[0]).toBeDisabled();
  });
});

// Issue #1854: a device's name in a field label sits in its own <bdi>, and a
// port's name in an option's label goes through `isolated`; the option's value
// and the emitted edge keep the raw text.
describe("QuickConnectPopover operator names (issue #1854)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockNoConnections(mockUseDeviceConnections);
  });

  it("holds each device name in its label's <bdi> and each port name isolated in its option, values and the edge raw", () => {
    // One stable array, as the real query returns (see the fixtures' note).
    const sourcePorts = [{ ...SOURCE_PORTS[0], id: "sx", name: "et\u2069\u202E1\u2029\u2067x" }];
    mockUsePorts.mockImplementation((deviceId: string) =>
      deviceId === SOURCE_DEVICE
        ? { data: sourcePorts, isLoading: false }
        : { data: TARGET_PORTS, isLoading: false },
    );
    const onConfirm = vi.fn();
    render(
      <QuickConnectPopover
        {...baseProps({ sourceDeviceName: "dut\u2069\u202E-01", targetDeviceName: "sw\u2067-01", onConfirm })}
      />,
    );
    const labels = Array.from(document.querySelectorAll("label")).filter((l) => l.querySelector("bdi"));
    expect(labels.map((l) => l.textContent)).toEqual([
      "Source port (dut\u202E-01)",
      "Target port (sw\u2067-01\u2069)",
    ]);
    for (const label of labels) expect(label.querySelector("bdi")).toHaveClass("[overflow-wrap:anywhere]");

    const option = (screen.getAllByRole("option", { hidden: true }) as HTMLOptionElement[]).find(
      (o) => o.value === "sx",
    )!;
    expect(option.textContent).toBe("\u2068et\u202E1 \u2067x\u2069\u2069 (no cable)");

    const [sourceSelect, targetSelect] = screen.getAllByRole("combobox", { hidden: true });
    fireEvent.change(sourceSelect, { target: { value: "sx" } });
    fireEvent.change(targetSelect, { target: { value: "tp1" } });
    fireEvent.click(screen.getByRole("button", { name: "Connect" }));
    expect(onConfirm).toHaveBeenCalledWith(
      expect.objectContaining({ source_port_id: "sx", source_port_name: "et\u2069\u202E1\u2029\u2067x" }),
    );
  });
});

// Issue #1320: a failed ports or connections read is a load error with Retry,
// never "No ports configured" or every port labelled "(no cable)".
describe("QuickConnectPopover load failures", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockNoConnections(mockUseDeviceConnections);
  });

  it("a failed ports read shows the load error for that side", () => {
    const refetch = vi.fn();
    const failed = failedQuery("inventory is down", refetch);
    mockUsePorts.mockImplementation((deviceId: string) =>
      deviceId === SOURCE_DEVICE ? failed : { data: TARGET_PORTS, isLoading: false },
    );
    render(<QuickConnectPopover {...baseProps()} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load this device's ports. inventory is down",
    );
    expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this device's ports" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("a failed connections read shows the load error and Connect stays disabled", () => {
    const refetch = vi.fn();
    const failed = failedQuery("cabling is down", refetch);
    mockUseDeviceConnections.mockImplementation((deviceId: string) =>
      deviceId === TARGET_DEVICE ? failed : { data: EMPTY_PORTS, isLoading: false },
    );
    render(<QuickConnectPopover {...baseProps()} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load this device's connections. cabling is down",
    );
    // The target side lists no ports at all, so none reads "(no cable)" there.
    const labels = screen.queryAllByRole("option", { hidden: true }).map((o) => o.textContent);
    expect(labels.some((l) => l?.includes("0/0/"))).toBe(false);
    // The source select is not usable while cabling is unknown.
    for (const select of screen.queryAllByRole("combobox")) expect(select).toBeDisabled();
    expect(screen.getByRole("button", { name: "Connect" })).toBeDisabled();
  });
});
