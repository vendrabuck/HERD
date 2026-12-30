import { render, screen, fireEvent, within } from "@testing-library/react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  SOURCE_DEVICE,
  SOURCE_PORTS,
  EMPTY_CONNECTIONS,
  mockStandardPorts,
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

import { ElementAttachDialog } from "@/components/topology-editor/ElementAttachDialog";
import { NETWORK_ELEMENT_TYPES } from "@/lib/networkElements";
import { INHERITED_MEMBER_NAMES } from "../inheritedMemberNames";

const OTHER_DEVICE = "device-other";
const SOURCE_CONNS = [connectionFixture("c1", SOURCE_DEVICE, "eth2", OTHER_DEVICE, "x1")];

function baseProps(overrides: Partial<React.ComponentProps<typeof ElementAttachDialog>> = {}) {
  return {
    open: true,
    deviceId: SOURCE_DEVICE,
    deviceName: "dut-01",
    deviceTopologyType: "PHYSICAL" as const,
    elementLabel: "Mgmt VLAN",
    elementType: "vlan_segment" as const,
    onConfirm: vi.fn(),
    onCancel: vi.fn(),
    ...overrides,
  };
}

// A port named in a message or title sits in that sentence's <bdi> too (issue #1854).
function rowFor(text: string): HTMLElement {
  return screen.getByText(text, { ignore: "script, style, bdi" }).closest("[data-port-id]") as HTMLElement;
}

// ElementAttachDialog toggles selection directly on mousedown (PortColumn's
// row wires onPortMouseDown there; onPortActivate itself only fires on
// keyboard Enter/Space, see WiringDialog's own window-level press tracking
// for the click/drag arbitration this dialog does not need).
function clickPort(text: string) {
  fireEvent.mouseDown(rowFor(text), { clientX: 0, clientY: 0 });
}

describe("ElementAttachDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: SOURCE_CONNS, isLoading: false };
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
  });

  it("renders the device's port column and the element as a static target card, not a port list", () => {
    render(<ElementAttachDialog {...baseProps()} />);
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(screen.getByText("eth2")).toBeInTheDocument();
    expect(screen.getByText("eth3")).toBeInTheDocument();
    // The element side shows its label as a card, never a second PortColumn.
    expect(screen.getByText("Mgmt VLAN", { ignore: "script, style, bdi" })).toBeInTheDocument();
    expect(screen.queryByTestId("port-column-target")).not.toBeInTheDocument();
  });

  it("filters the device's ports via the search box (shared filterPorts)", () => {
    render(<ElementAttachDialog {...baseProps()} />);
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth2" } });
    expect(screen.getByText("eth2")).toBeInTheDocument();
    expect(screen.queryByText("eth1")).not.toBeInTheDocument();
  });

  it("a cabled port carries the informational CABLED tag but is still selectable", () => {
    render(<ElementAttachDialog {...baseProps()} />);
    const eth2Row = screen.getByTestId("port-row-sp2");
    expect(within(eth2Row).getByText("CABLED")).toBeInTheDocument();
    expect(eth2Row.getAttribute("data-status")).toBe("free");
  });

  it("a port already wired on the canvas (existingWiredPortIds) is unavailable", () => {
    render(<ElementAttachDialog {...baseProps({ existingWiredPortIds: new Set(["sp1"]) })} />);
    const eth1Row = screen.getByTestId("port-row-sp1");
    expect(eth1Row.getAttribute("data-status")).toBe("canvas-wired");
    expect(within(eth1Row).getByText("WIRED")).toBeInTheDocument();
  });

  it("multi-select: clicking multiple ports selects all of them (not an arm-then-pair single selection)", () => {
    render(<ElementAttachDialog {...baseProps()} />);
    clickPort("eth1");
    clickPort("eth2");
    clickPort("eth3");

    expect(screen.getByTestId("port-row-sp1").getAttribute("data-status")).toBe("session-wired");
    expect(screen.getByTestId("port-row-sp2").getAttribute("data-status")).toBe("session-wired");
    expect(screen.getByTestId("port-row-sp3").getAttribute("data-status")).toBe("session-wired");
    expect(screen.getByText("3 ports selected")).toBeInTheDocument();
  });

  it("clicking a selected port again deselects it", () => {
    render(<ElementAttachDialog {...baseProps()} />);
    clickPort("eth1");
    expect(screen.getByTestId("port-row-sp1").getAttribute("data-status")).toBe("session-wired");
    clickPort("eth1");
    expect(screen.getByTestId("port-row-sp1").getAttribute("data-status")).toBe("free");
  });

  it("two rows of one name are one port: the second is not ticked beside the first", () => {
    const twins = SOURCE_PORTS.map((p, i) => (i === 1 ? { ...p, name: "eth1" } : p));
    mockUsePorts.mockReturnValue({ data: twins, isLoading: false });
    render(<ElementAttachDialog {...baseProps()} />);
    const [first, second] = [screen.getByTestId("port-row-sp1"), screen.getByTestId("port-row-sp2")];
    fireEvent.mouseDown(first);
    fireEvent.mouseDown(second);
    expect(screen.getByText("1 port selected")).toBeInTheDocument();
    expect(second).toHaveAttribute("data-status", "session-wired");
    fireEvent.mouseDown(first);
    expect(screen.getByText("0 ports selected")).toBeInTheDocument();
  });

  it("Confirm is disabled with zero ports selected and enabled once one is", () => {
    render(<ElementAttachDialog {...baseProps()} />);
    expect(screen.getByRole("button", { name: "Attach" })).toBeDisabled();
    clickPort("eth1");
    expect(screen.getByRole("button", { name: "Attach 1 port" })).toBeEnabled();
  });

  it("Confirm emits every selected port as one attach selection in a single onConfirm call", () => {
    const onConfirm = vi.fn();
    render(<ElementAttachDialog {...baseProps({ onConfirm })} />);
    clickPort("eth1");
    clickPort("eth3");
    fireEvent.click(screen.getByRole("button", { name: "Attach 2 ports" }));

    expect(onConfirm).toHaveBeenCalledTimes(1);
    const selections = onConfirm.mock.calls[0][0];
    expect(selections).toHaveLength(2);
    expect(selections).toEqual(
      expect.arrayContaining([
        { portId: "sp1", portName: "eth1" },
        { portId: "sp3", portName: "eth3" },
      ]),
    );
  });

  it("Cancel calls onCancel without confirming", () => {
    const onConfirm = vi.fn();
    const onCancel = vi.fn();
    render(<ElementAttachDialog {...baseProps({ onConfirm, onCancel })} />);
    clickPort("eth1");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalledTimes(1);
    expect(onConfirm).not.toHaveBeenCalled();
  });

  it("shows the element's icon-per-type card for each of the four element types without throwing", () => {
    for (const elementType of ["vlan_segment", "subnet", "external_cloud", "patch_trunk"] as const) {
      const { unmount } = render(<ElementAttachDialog {...baseProps({ elementType })} />);
      expect(screen.getByText("Mgmt VLAN", { ignore: "script, style, bdi" })).toBeInTheDocument();
      unmount();
    }
  });
});

// Issue #1320: the attach dialog's port column shows a failed ports or
// connections read as a load error with Retry, and nothing can be attached.
describe("ElementAttachDialog load failures", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
  });

  it("a failed ports read shows the load error, never No ports configured", () => {
    const refetch = vi.fn();
    const failed = failedQuery("inventory is down", refetch);
    mockUsePorts.mockReturnValue(failed);
    render(<ElementAttachDialog {...baseProps()} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load this device's ports. inventory is down",
    );
    expect(screen.queryByText("No ports configured")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry loading this device's ports" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("a failed connections read shows the load error and lists no port to attach", () => {
    const refetch = vi.fn();
    const failed = failedQuery("cabling is down", refetch);
    mockUseDeviceConnections.mockReturnValue(failed);
    render(<ElementAttachDialog {...baseProps()} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Could not load this device's connections. cabling is down",
    );
    expect(screen.queryByText("eth1")).not.toBeInTheDocument();
  });
});

// Issue #1784: the element's type comes from stored canvas data, which can
// hold any string; an unknown one, a name every object inherits included,
// shows the generic element icon and the dialog still opens.
describe("ElementAttachDialog names (issue #1854)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
  });

  it("the title holds a device name and an element label with a stray U+2069, an open isolate, and a separator, each contained in its <bdi>", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    render(
      <ElementAttachDialog
        {...baseProps({ deviceName: "dut\u2069\u202E-1\u2029\u2067x", elementLabel: "Mgmt\u2069\u202E VLAN\u2029\u2067x" })}
      />,
    );
    const title = screen.getByRole("heading", { level: 2 });
    const bdis = title.querySelectorAll("bdi");
    expect(Array.from(bdis, (b) => b.textContent)).toEqual(["dut\u202E-1 \u2067x\u2069", "Mgmt\u202E VLAN \u2067x\u2069"]);
    bdis.forEach((b) => expect(b).toHaveClass("[overflow-wrap:anywhere]"));
    expect(title.textContent).toBe("Attach dut\u202E-1 \u2067x\u2069 to Mgmt\u202E VLAN \u2067x\u2069");
  });
});

describe("ElementAttachDialog with an element type it does not know (issue #1784)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
  });

  it.each(["bogus_kind", ...INHERITED_MEMBER_NAMES])("element type %s shows the generic icon", (name) => {
    const { container } = render(<ElementAttachDialog {...baseProps({ elementType: name })} />);
    expect(screen.getByRole("heading", { name: "Attach dut-01 to Mgmt VLAN" })).toBeInTheDocument();
    expect(container.ownerDocument.querySelector("svg.lucide-shapes")).not.toBeNull();
  });

  it("each known type shows its own icon, not the generic one", () => {
    for (const entry of NETWORK_ELEMENT_TYPES) {
      const { unmount } = render(<ElementAttachDialog {...baseProps({ elementType: entry.type })} />);
      expect(document.querySelector("svg.lucide-shapes")).toBeNull();
      unmount();
    }
  });
});
