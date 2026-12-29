import { render, screen, fireEvent, within } from "@testing-library/react";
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

const mockUsePorts = vi.fn();
const mockUseDeviceConnections = vi.fn();

vi.mock("@/api/ports", () => ({
  usePorts: (...args: unknown[]) => mockUsePorts(...args),
}));
vi.mock("@/api/connections", () => ({
  useDeviceConnections: (...args: unknown[]) => mockUseDeviceConnections(...args),
}));

import { WiringDialog } from "@/components/topology-editor/WiringDialog";

const OTHER_DEVICE = "device-other";

// The HERD fabric shape (issue #517 review item 1): DUT ports patch into an
// L1 edge switch, so a DUT-to-DUT canvas edge's ports are each cabled to a
// THIRD device, never directly to each other. eth2 and 0/0/3 are both
// cabled to OTHER_DEVICE below, not to SOURCE_DEVICE/TARGET_DEVICE.
const SOURCE_CONNS = [connectionFixture("c1", SOURCE_DEVICE, "eth2", OTHER_DEVICE, "x1")];
const TARGET_CONNS = [connectionFixture("c2", OTHER_DEVICE, "y1", TARGET_DEVICE, "0/0/3")];

function baseProps(overrides: Partial<React.ComponentProps<typeof WiringDialog>> = {}) {
  return {
    open: true,
    sourceDeviceId: SOURCE_DEVICE,
    sourceDeviceName: "dut-01",
    sourceTopologyType: "PHYSICAL" as const,
    targetDeviceId: TARGET_DEVICE,
    targetDeviceName: "switch-01",
    targetTopologyType: "PHYSICAL" as const,
    defaultLayer: "L2" as const,
    onConfirm: vi.fn(),
    onCancel: vi.fn(),
    ...overrides,
  };
}

// A port named in a message or title sits in that sentence's <bdi> too (issue #1854).
function rowFor(text: string): HTMLElement {
  return screen.getByText(text, { ignore: "script, style, bdi" }).closest("[data-port-id]") as HTMLElement;
}

// Full mousedown/mouseup/click sequence on the SAME row, with no intervening
// mousemove (issue #517 review item 2): this is what a real plain click
// dispatches, and is the only path the component treats as "click to
// arm/complete", so tests exercise the actual gesture instead of relying on
// a bare fireEvent.click (which the previous, buggy implementation's tests
// masked a real re-arm/disarm bug).
function clickPort(text: string) {
  const row = rowFor(text);
  fireEvent.mouseDown(row, { clientX: 0, clientY: 0 });
  fireEvent.mouseUp(row, { clientX: 0, clientY: 0 });
  fireEvent.click(row);
}

function connectViaClick(sourceText: string, targetText: string) {
  clickPort(sourceText);
  clickPort(targetText);
}

// mousedown on the source row, a mousemove past the drag threshold, then
// mouseup on the target row: the actual drag path, distinct from a click.
function dragPort(fromText: string, toText: string) {
  const fromRow = rowFor(fromText);
  const toRow = rowFor(toText);
  fireEvent.mouseDown(fromRow, { clientX: 0, clientY: 0 });
  fireEvent.mouseMove(window, { clientX: 50, clientY: 50 });
  fireEvent.mouseUp(toRow, { clientX: 50, clientY: 50 });
}

describe("WiringDialog", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: SOURCE_CONNS, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: TARGET_CONNS, isLoading: false };
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
  });

  it("renders both port columns with monospace rows; a cabled port carries an informational CABLED tag but stays selectable", () => {
    render(<WiringDialog {...baseProps()} />);
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(screen.getByText("0/0/1")).toBeInTheDocument();

    const eth2Row = screen.getByTestId("port-row-sp2");
    expect(within(eth2Row).getByText("CABLED")).toBeInTheDocument();
    expect(eth2Row.getAttribute("data-status")).toBe("free");
    expect(eth2Row).toHaveAttribute("tabindex", "0");
  });

  it("an uncabled free port carries the quiet informational 'no cable' tag (review round 3 item 6)", () => {
    render(<WiringDialog {...baseProps()} />);
    // eth1 has no registered connection at all in this fixture set.
    const eth1Row = screen.getByTestId("port-row-sp1");
    expect(within(eth1Row).getByText("no cable")).toBeInTheDocument();
    expect(within(eth1Row).queryByText("CABLED")).not.toBeInTheDocument();
    // eth2 IS cabled: the two tags are mutually exclusive.
    const eth2Row = screen.getByTestId("port-row-sp2");
    expect(within(eth2Row).queryByText("no cable")).not.toBeInTheDocument();
  });

  it("each tag explains itself on hover and to a screen reader: the row's title is its accessible description", () => {
    render(<WiringDialog {...baseProps()} />);
    const cabled = screen.getByTestId("port-row-sp2");
    expect(cabled).toHaveAttribute(
      "title",
      "Cabled: patched into the lab, so a line on this port can be wired",
    );
    expect(cabled).toHaveAccessibleDescription(
      "Cabled: patched into the lab, so a line on this port can be wired",
    );
    const uncabled = screen.getByTestId("port-row-sp1");
    expect(uncabled).toHaveAttribute(
      "title",
      "No cable: nothing is patched to this port, so a line on it cannot be wired",
    );
    expect(uncabled).toHaveAccessibleDescription(
      "No cable: nothing is patched to this port, so a line on it cannot be wired",
    );
  });

  it("the review strip shows the uncabled status label restored via resolveEdgeStroke (review round 3 item 6)", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1"); // both uncabled
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    const strip = screen.getByTestId("review-strip");
    expect(within(strip).getByText("uncabled port")).toBeInTheDocument();
  });

  it("a cabled port is fully wireable (not blocked): the fabric shape lands portsCabled true", () => {
    const onConfirm = vi.fn();
    render(<WiringDialog {...baseProps({ onConfirm })} />);
    connectViaClick("eth2", "0/0/3");
    fireEvent.click(screen.getByRole("button", { name: "Add 1 connection" }));

    expect(onConfirm).toHaveBeenCalledWith([
      expect.objectContaining({ sourcePortId: "sp2", targetPortId: "tp3", portsCabled: true }),
    ]);
  });

  it("an uncabled pair still lands portsCabled false, the existing soft warning", () => {
    const onConfirm = vi.fn();
    render(<WiringDialog {...baseProps({ onConfirm })} />);
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Add 1 connection" }));

    expect(onConfirm).toHaveBeenCalledWith([
      expect.objectContaining({ sourcePortId: "sp1", targetPortId: "tp1", portsCabled: false }),
    ]);
  });

  it("click-to-connect: arming shows the hint, completing wires the pair and tags both ports WIRED", () => {
    render(<WiringDialog {...baseProps()} />);
    clickPort("eth1");
    expect(screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect"))).toBeInTheDocument();

    clickPort("0/0/1");
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();

    const sourceRow = screen.getByTestId("port-row-sp1");
    expect(within(sourceRow).getByText("WIRED")).toBeInTheDocument();
    const targetRow = screen.getByTestId("port-row-tp1");
    expect(within(targetRow).getByText("WIRED")).toBeInTheDocument();
  });

  it("clicking the armed port again disarms it", () => {
    render(<WiringDialog {...baseProps()} />);
    clickPort("eth1");
    expect(screen.getByText(/selected\. Click a port on the other side/)).toBeInTheDocument();
    clickPort("eth1");
    expect(
      screen.getByText("Drag from one port to another, or click one then the other"),
    ).toBeInTheDocument();
  });

  it("clicking a session-wired port a second time shows the session error and does not add another line", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");
    clickPort("eth1");
    expect(screen.getByText(wholeText("P", "eth1 already has a line in this session"))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();
  });

  it("keyboard: Enter on a free row arms it, Enter on the opposite free row completes the connection", () => {
    render(<WiringDialog {...baseProps()} />);
    const sourceRow = screen.getByTestId("port-row-sp1");
    sourceRow.focus();
    fireEvent.keyDown(sourceRow, { key: "Enter" });
    expect(screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect"))).toBeInTheDocument();

    const targetRow = screen.getByTestId("port-row-tp1");
    targetRow.focus();
    fireEvent.keyDown(targetRow, { key: " " });
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();
  });

  it("drag path (mousedown, mousemove past the threshold, mouseup on a free opposite port) completes a connection", () => {
    render(<WiringDialog {...baseProps()} />);
    dragPort("eth3", "0/0/2");
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();
  });

  it("mid-drag (past the threshold, before mouseup) shows the release hint, reachable now that a distinct dragging state exists (review item 9)", () => {
    render(<WiringDialog {...baseProps()} />);
    const fromRow = rowFor("eth1");
    fireEvent.mouseDown(fromRow, { clientX: 0, clientY: 0 });
    expect(
      screen.getByText("Drag from one port to another, or click one then the other"),
    ).toBeInTheDocument();

    fireEvent.mouseMove(window, { clientX: 50, clientY: 50 });
    expect(screen.getByText("Release on a highlighted port")).toBeInTheDocument();

    fireEvent.mouseUp(rowFor("0/0/1"), { clientX: 50, clientY: 50 });
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();
  });

  it("dragging and releasing off any port cancels without creating a connection", () => {
    render(<WiringDialog {...baseProps()} />);
    const fromRow = rowFor("eth1");
    fireEvent.mouseDown(fromRow, { clientX: 0, clientY: 0 });
    fireEvent.mouseMove(window, { clientX: 50, clientY: 50 });
    fireEvent.mouseUp(document.body, { clientX: 50, clientY: 50 });
    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();
  });

  it("each side's ports wired on the canvas are its own", () => {
    const wired = { existingWiredSourcePortIds: new Set(["sp1"]), existingWiredTargetPortIds: new Set(["tp2"]) };
    render(<WiringDialog {...baseProps(wired)} />);
    const statuses = screen.getAllByTestId(/^port-row-/).map((r) => [r.dataset.portId, r.dataset.status]);
    expect(statuses.filter(([, status]) => status !== "free")).toEqual([
      ["sp1", "canvas-wired"],
      ["tp2", "canvas-wired"],
    ]);
  });

  it("while connections are loading, ports are inert, 1:1 is disabled, and confirm stays disabled", () => {
    mockUseDeviceConnections.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: undefined, isLoading: true };
      if (deviceId === TARGET_DEVICE) return { data: EMPTY_CONNECTIONS, isLoading: false };
      return { data: EMPTY_CONNECTIONS, isLoading: false };
    });
    render(<WiringDialog {...baseProps()} />);
    expect(screen.getAllByText("Loading ports...")).toHaveLength(1);
    expect(rowFor("0/0/1")).toHaveAttribute("aria-disabled", "true");
    clickPort("0/0/1");
    expect(rowFor("0/0/1")).toHaveAttribute("aria-pressed", "false");
    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Connect 1:1 in order" })).toBeDisabled();
    expect(screen.queryByText("WIRED")).not.toBeInTheDocument();
  });

  it("mounts without an infinite render loop when data is undefined and isLoading is true on both hooks, before any query has resolved (review round 3 item 1)", () => {
    // This is the exact case every prior fixture missed: mockStandardPorts/
    // mockNoConnections (and every ad hoc override above) always return a
    // concrete `data` array. A real TanStack Query hook's FIRST render, before
    // the network request resolves, returns `data: undefined`. The
    // destructuring default `{ data: x = [] }` re-evaluates a fresh `[]` on
    // every render for as long as `data` stays undefined, which (before the
    // module-level NO_PORTS/NO_CONNECTIONS fix) made portIndexBySide churn
    // every render and crashed with "Maximum update depth exceeded" on the
    // very first mount.
    mockUsePorts.mockReturnValue({ data: undefined, isLoading: true });
    mockUseDeviceConnections.mockReturnValue({ data: undefined, isLoading: true });
    expect(() => render(<WiringDialog {...baseProps()} />)).not.toThrow();
    expect(screen.getAllByText("Loading ports...")).toHaveLength(2);
  });

  it("per-line layer control recolors the line and becomes the default for new lines", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");

    const [lineId] = Array.from(document.querySelectorAll("[data-testid^='line-pill-']")).map(
      (el) => el.getAttribute("data-testid")!.replace("line-pill-", ""),
    );
    fireEvent.click(screen.getByTestId(`line-pill-${lineId}`));
    fireEvent.click(screen.getByTestId(`line-layer-${lineId}-L3`));

    expect(screen.getByTestId(`line-layer-${lineId}-L3`)).toHaveAttribute("aria-pressed", "true");
    const sourceDot = screen.getByTestId("port-dot-sp1");
    // Read the longhand the shorthand sets: since jsdom 30.1.3 a computed
    // `background` serializes every layer default, so the shorthand never
    // equals a bare colour.
    expect(sourceDot).toHaveStyle({ backgroundColor: "rgb(34, 197, 94)" });

    connectViaClick("eth3", "0/0/2");
    const newPill = screen.getByTestId(
      Array.from(document.querySelectorAll("[data-testid^='line-pill-']"))
        .map((el) => el.getAttribute("data-testid")!)
        .find((id) => id !== `line-pill-${lineId}`)!,
    );
    expect(newPill).toHaveTextContent("L3");
  });

  it("deleting a line frees both ports for reselection", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");
    const [lineId] = Array.from(document.querySelectorAll("[data-testid^='line-pill-']")).map(
      (el) => el.getAttribute("data-testid")!.replace("line-pill-", ""),
    );
    fireEvent.click(screen.getByTestId(`line-pill-${lineId}`));
    fireEvent.click(screen.getByLabelText(`Delete line eth1 to 0/0/1`));

    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();
    const sourceRow = screen.getByTestId("port-row-sp1");
    expect(within(sourceRow).queryByText("WIRED")).not.toBeInTheDocument();
  });

  it("filters narrow a column, clearing restores it, and a no-match filter shows the quiet empty line", () => {
    render(<WiringDialog {...baseProps()} />);
    const filterInput = screen.getByLabelText("Filter source ports");
    fireEvent.change(filterInput, { target: { value: "eth1" } });
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(screen.queryByText("eth2")).not.toBeInTheDocument();

    fireEvent.change(filterInput, { target: { value: "zzz" } });
    expect(screen.getByText("No ports match")).toBeInTheDocument();

    fireEvent.change(filterInput, { target: { value: "" } });
    expect(screen.getByText("eth1")).toBeInTheDocument();
    expect(screen.getByText("eth2")).toBeInTheDocument();
  });

  it("a connection to a now-filtered-out port survives in the review list", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth3" } });
    expect(screen.queryByText("eth1")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    const strip = screen.getByTestId("review-strip");
    expect(within(strip).getByText("eth1")).toBeInTheDocument();
    expect(within(strip).getByText("0/0/1")).toBeInTheDocument();
  });

  it("connect 1:1 in order pairs free ports top to bottom, skipping session-wired", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByRole("button", { name: "Add 3 connections" })).toBeEnabled();
  });

  it("connect 1:1 in order shows the blunt error when nothing can pair", () => {
    mockUsePorts.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: SOURCE_PORTS, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: EMPTY_PORTS, isLoading: false };
      return { data: EMPTY_PORTS, isLoading: false };
    });
    render(<WiringDialog {...baseProps()} />);
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByText("No free ports left to pair")).toBeInTheDocument();
  });

  it("connect 1:1 in order respects each column's active filter (review item 7)", () => {
    render(<WiringDialog {...baseProps()} />);
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth1" } });
    fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "0/0/1" } });

    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));

    // Only the one visible pair on each side wires, not eth2/eth3 or 0/0/2/0/0/3
    // which are hidden by the filters.
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    const strip = screen.getByTestId("review-strip");
    expect(within(strip).getByText("eth1")).toBeInTheDocument();
    expect(within(strip).getByText("0/0/1")).toBeInTheDocument();
  });

  it("connect 1:1 in order clears a stale arm on success (review item 6)", () => {
    render(<WiringDialog {...baseProps()} />);
    // Arm eth1 (free) via a click, but do not complete it yet.
    clickPort("eth1");
    expect(screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect"))).toBeInTheDocument();

    // 1:1 in order wires everything free, including eth1; the stale arm
    // must not linger as if nothing happened.
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    expect(screen.getByRole("button", { name: "Add 3 connections" })).toBeEnabled();
    expect(
      screen.queryByText(wholeText("P", "eth1 selected. Click a port on the other side to connect")),
    ).not.toBeInTheDocument();
    expect(
      screen.getByText("Drag from one port to another, or click one then the other"),
    ).toBeInTheDocument();
  });

  it("the armed-port invariant: a port that became unavailable after being armed is re-validated, not silently reused (review item 6)", () => {
    // A port can go stale while armed without ever passing through this
    // dialog's own complete/1:1 paths, e.g. an existing canvas edge
    // appearing concurrently (the existingWiredSourcePortIds prop changing
    // while the dialog stays open).
    const { rerender } = render(<WiringDialog {...baseProps()} />);
    clickPort("eth1");
    expect(screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect"))).toBeInTheDocument();

    rerender(<WiringDialog {...baseProps({ existingWiredSourcePortIds: new Set(["sp1"]) })} />);

    clickPort("0/0/1");
    expect(
      screen.getByText(wholeText("P", "eth1 is no longer available; pick a port again")),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();
  });

  it("existing canvas-wired ports render WIRED and are unavailable, with a distinct tooltip and error (review item 8)", () => {
    render(
      <WiringDialog
        {...baseProps({
          existingWiredSourcePortIds: new Set(["sp1"]),
          existingWiredTargetPortIds: new Set(["tp1"]),
        })}
      />,
    );
    const sourceRow = screen.getByTestId("port-row-sp1");
    expect(within(sourceRow).getByText("WIRED")).toBeInTheDocument();
    expect(sourceRow).toHaveAttribute("title", "already connected on the canvas");

    clickPort("eth1");
    expect(screen.getByText(wholeText("P", "eth1 is already connected on the canvas"))).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();
  });

  it("existing canvas-wired ports are excluded from Connect 1:1 in order", () => {
    render(<WiringDialog {...baseProps({ existingWiredSourcePortIds: new Set(["sp1"]) })} />);
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    // eth1 is canvas-wired: only eth2/eth3 (2 free) pair, not 3.
    expect(screen.getByRole("button", { name: "Add 2 connections" })).toBeEnabled();
  });

  it("a device with no ports shows the empty state, not a blank list (review item 9)", () => {
    mockUsePorts.mockImplementation((deviceId: string) => {
      if (deviceId === SOURCE_DEVICE) return { data: EMPTY_PORTS, isLoading: false };
      if (deviceId === TARGET_DEVICE) return { data: TARGET_PORTS, isLoading: false };
      return { data: EMPTY_PORTS, isLoading: false };
    });
    render(<WiringDialog {...baseProps()} />);
    expect(screen.getByText("No ports configured")).toBeInTheDocument();
  });

  it("review strip toggles and its remove button removes a line", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    fireEvent.click(screen.getByLabelText("Remove eth1 to 0/0/1"));
    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();
  });

  it("the provisioning notice is gone now that per-edge ports are honored (issue #531)", () => {
    // Issue #531 made resolve_canvas_wiring honor each staged line's own ports,
    // so provisioning no longer collapses same-pair lines to one wire; the
    // stopgap notice from PR #530 must stay absent at any number of lines.
    render(<WiringDialog {...baseProps()} />);
    expect(screen.queryByTestId("provisioning-notice")).not.toBeInTheDocument();

    connectViaClick("eth1", "0/0/1");
    expect(screen.queryByTestId("provisioning-notice")).not.toBeInTheDocument();

    connectViaClick("eth3", "0/0/2");
    expect(screen.queryByTestId("provisioning-notice")).not.toBeInTheDocument();
  });

  it("staging more than one line no longer adds a caveat to the confirm button label (issue #531)", () => {
    render(<WiringDialog {...baseProps()} />);
    connectViaClick("eth1", "0/0/1");
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeInTheDocument();

    connectViaClick("eth3", "0/0/2");
    expect(
      screen.getByRole("button", { name: "Add 2 connections" }),
    ).toBeInTheDocument();
  });

  it("confirm is disabled at zero lines and labels pluralize correctly", () => {
    render(<WiringDialog {...baseProps()} />);
    expect(screen.getByRole("button", { name: "Add connections" })).toBeDisabled();

    connectViaClick("eth1", "0/0/1");
    expect(screen.getByRole("button", { name: "Add 1 connection" })).toBeEnabled();

    connectViaClick("eth3", "0/0/2");
    expect(screen.getByRole("button", { name: "Add 2 connections" })).toBeEnabled();
  });

  it("confirm calls onConfirm once with every session line's port ids, names, and layer", () => {
    const onConfirm = vi.fn();
    render(<WiringDialog {...baseProps({ onConfirm })} />);
    connectViaClick("eth1", "0/0/1");
    connectViaClick("eth3", "0/0/2");

    fireEvent.click(screen.getByRole("button", { name: "Add 2 connections" }));

    expect(onConfirm).toHaveBeenCalledTimes(1);
    const lines = onConfirm.mock.calls[0][0];
    expect(lines).toHaveLength(2);
    expect(lines).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          sourcePortId: "sp1",
          sourcePortName: "eth1",
          targetPortId: "tp1",
          targetPortName: "0/0/1",
          layer: "L2",
        }),
        expect.objectContaining({
          sourcePortId: "sp3",
          sourcePortName: "eth3",
          targetPortId: "tp2",
          targetPortName: "0/0/2",
          layer: "L2",
        }),
      ]),
    );
  });

  describe("a port or device name holding a stray U+2069, an open isolate, and a separator (issue #1854)", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const tricky = (name: string) => `${name}\u2069\u202E-1\u2029\u2067x`;
    const shown = (name: string) => `${name}\u202E-1 \u2067x\u2069`;
    const props = (overrides: Partial<React.ComponentProps<typeof WiringDialog>> = {}) =>
      baseProps({ sourceDeviceName: tricky("dut"), targetDeviceName: tricky("sw"), ...overrides });
    const clickSp1 = () => {
      const row = screen.getByTestId("port-row-sp1");
      fireEvent.mouseDown(row, { clientX: 0, clientY: 0 });
      fireEvent.mouseUp(row, { clientX: 0, clientY: 0 });
      fireEvent.click(row);
    };
    /** `element` holds each name in its own <bdi>, and reads `text` in all. */
    const contained = (element: Element, names: string[], text: string) => {
      const bdis = element.querySelectorAll("bdi");
      expect(Array.from(bdis, (b) => b.textContent)).toEqual(names);
      bdis.forEach((b) => expect(b).toHaveClass("[overflow-wrap:anywhere]"));
      expect(element.textContent).toBe(text);
    };

    beforeEach(() => {
      const sourcePorts = SOURCE_PORTS.map((p, i) => (i === 0 ? { ...p, name: tricky("eth") } : p));
      mockUsePorts.mockImplementation((deviceId: string) =>
        deviceId === SOURCE_DEVICE ? { data: sourcePorts, isLoading: false } : { data: TARGET_PORTS, isLoading: false },
      );
    });

    it("is contained in the title, the armed hint, and the line-in-session message", () => {
      render(<WiringDialog {...props()} />);
      contained(screen.getByRole("heading", { level: 2 }), [shown("dut"), shown("sw")], `Wire ${shown("dut")} to ${shown("sw")}`);

      clickSp1();
      const armed = `${shown("eth")} selected. Click a port on the other side to connect`;
      contained(screen.getByText(wholeText("P", armed)), [shown("eth")], armed);

      clickPort("0/0/1");
      clickSp1();
      const again = `${shown("eth")} already has a line in this session`;
      contained(screen.getByText(wholeText("P", again)), [shown("eth")], again);
    });

    it("the line's controls keep the raw name as their accessible name", () => {
      render(<WiringDialog {...props()} />);
      clickSp1();
      clickPort("0/0/1");
      fireEvent.click(screen.getByTestId(/^line-pill-/));
      expect(screen.getByRole("button", { name: `Delete line ${tricky("eth")} to 0/0/1` })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
      expect(
        within(screen.getByTestId("review-strip")).getByRole("button", { name: `Remove ${tricky("eth")} to 0/0/1` }),
      ).toBeInTheDocument();
    });

    it("is contained in the already-connected message", () => {
      render(<WiringDialog {...props({ existingWiredSourcePortIds: new Set(["sp1"]) })} />);
      clickSp1();
      const wired = `${shown("eth")} is already connected on the canvas`;
      contained(screen.getByText(wholeText("P", wired)), [shown("eth")], wired);
    });

    it("is contained in the no-longer-available message", () => {
      const { rerender } = render(<WiringDialog {...props()} />);
      clickSp1();
      rerender(<WiringDialog {...props({ existingWiredSourcePortIds: new Set(["sp1"]) })} />);
      clickPort("0/0/1");
      const gone = `${shown("eth")} is no longer available; pick a port again`;
      contained(screen.getByText(wholeText("P", gone)), [shown("eth")], gone);
    });
  });

  it("cancel invokes onCancel without confirming", () => {
    const onCancel = vi.fn();
    const onConfirm = vi.fn();
    render(<WiringDialog {...baseProps({ onCancel, onConfirm })} />);
    connectViaClick("eth1", "0/0/1");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(onCancel).toHaveBeenCalled();
    expect(onConfirm).not.toHaveBeenCalled();
  });
});

// Issue #1320: a side whose ports or connections failed to load shows that
// failure with Retry, never "No ports configured", and a failed connections
// read never leaves a port free to cable.
describe("WiringDialog load failures", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
  });

  it("a failed ports read shows the load error in that column, with Retry", () => {
    const refetch = vi.fn();
    const failed = failedQuery("inventory is down", refetch);
    mockUsePorts.mockImplementation((deviceId: string) =>
      deviceId === SOURCE_DEVICE ? failed : { data: TARGET_PORTS, isLoading: false },
    );
    render(<WiringDialog {...baseProps()} />);
    const column = screen.getByTestId("port-column-source");
    expect(within(column).getByRole("alert")).toHaveTextContent(
      "Could not load this device's ports. inventory is down",
    );
    expect(within(column).queryByText("No ports configured")).not.toBeInTheDocument();
    fireEvent.click(within(column).getByRole("button", { name: "Retry loading this device's ports" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });

  it("a failed connections read shows the load error and leaves no port free to cable", () => {
    const refetch = vi.fn();
    const failed = failedQuery("cabling is down", refetch);
    mockUseDeviceConnections.mockImplementation((deviceId: string) =>
      deviceId === SOURCE_DEVICE ? failed : { data: EMPTY_CONNECTIONS, isLoading: false },
    );
    const onConfirm = vi.fn();
    render(<WiringDialog {...baseProps({ onConfirm })} />);
    const column = screen.getByTestId("port-column-source");
    expect(within(column).getByRole("alert")).toHaveTextContent(
      "Could not load this device's connections. cabling is down",
    );
    // The source ports are not listed as free; the target side cannot arm.
    expect(within(column).queryByText("eth1")).not.toBeInTheDocument();
    clickPort("0/0/1");
    expect(screen.queryByText(/selected\. Click a port/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Connect 1:1 in order" })).toBeDisabled();
    fireEvent.click(within(column).getByRole("button", { name: "Retry loading this device's connections" }));
    expect(refetch).toHaveBeenCalledTimes(1);
  });
});
