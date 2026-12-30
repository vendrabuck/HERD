import { act, cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { TopologyType } from "@/types/device.types";
import type { Port } from "@/types/port.types";
import {
  EMPTY_CONNECTIONS,
  EMPTY_PORTS,
  SOURCE_DEVICE,
  SOURCE_PORTS,
  TARGET_DEVICE,
  TARGET_PORTS,
  mockStandardPorts,
  wholeText,
} from "../fixtures/wiringFixtures";

const mockUsePorts = vi.fn();
const mockUseDeviceConnections = vi.fn();

vi.mock("@/api/ports", () => ({ usePorts: (...args: unknown[]) => mockUsePorts(...args) }));
vi.mock("@/api/connections", () => ({
  BULK_CONNECTION_LIMIT: 200,
  useDeviceConnections: (...args: unknown[]) => mockUseDeviceConnections(...args),
}));
vi.mock("@/api/inventory", () => ({
  useDeviceSearch: (term: string) => ({
    active: term.trim().length >= 2,
    query: {
      data: {
        items: [
          { id: SOURCE_DEVICE, name: "spine-1", topology_type: "PHYSICAL" },
          { id: TARGET_DEVICE, name: "leaf-2", topology_type: "PHYSICAL" },
        ],
      },
    },
  }),
}));

import { MultiConnectDialog } from "@/components/admin/connections/MultiConnectDialog";
import { WiringDialog } from "@/components/topology-editor/WiringDialog";
import { LAYER_STYLES } from "@/components/topology-editor/edges/layerStyles";

const DEVICE_NAMES: Record<string, string> = { [SOURCE_DEVICE]: "spine-1", [TARGET_DEVICE]: "leaf-2" };

function pickDevice(label: string, deviceId: string) {
  fireEvent.change(screen.getByLabelText(`Search ${label}`), { target: { value: "de" } });
  fireEvent.click(screen.getByRole("button", { name: DEVICE_NAMES[deviceId] }));
}

function openWiring(targetDeviceId = TARGET_DEVICE, topologyType: TopologyType = "PHYSICAL") {
  render(
    <WiringDialog
      open
      sourceDeviceId={SOURCE_DEVICE}
      sourceDeviceName="spine-1"
      sourceTopologyType={topologyType}
      targetDeviceId={targetDeviceId}
      targetDeviceName="leaf-2"
      targetTopologyType={topologyType}
      defaultLayer="L2"
      onConfirm={vi.fn()}
      onCancel={vi.fn()}
    />,
  );
}

function openMulti(targetDeviceId = TARGET_DEVICE) {
  // A submit that never answers: the batch stays out.
  const onSubmit = vi.fn(() => new Promise<never>(() => {}));
  render(<MultiConnectDialog open onSubmit={onSubmit} onReadAgain={vi.fn()} onSuccess={vi.fn()} onCancel={vi.fn()} />);
  pickDevice("Device A", SOURCE_DEVICE);
  pickDevice("Device B", targetDeviceId);
}

const row = (portId: string) => screen.getByTestId(`port-row-${portId}`);
const press = (el: Element, x = 0, y = 0) => fireEvent.mouseDown(el, { clientX: x, clientY: y });
const move = (x: number, y: number) => fireEvent.mouseMove(window, { clientX: x, clientY: y });
const release = (el: Element | Window) => fireEvent.mouseUp(el);

function click(el: Element) {
  press(el);
  release(el);
}

function drag(from: Element, onto: Element) {
  press(from);
  move(50, 50);
  release(onto);
}

const lineCount = () => Number(/\((\d+)\)/.exec(screen.getByRole("button", { name: /^Review/ }).textContent)![1]);
const DRAGGING = "Release on a highlighted port";

// Both dialogs show one port picker, so each rule of it is held in both.
describe.each([
  { dialog: "the wiring dialog", open: openWiring, lines: "wiring-line-" },
  { dialog: "the multi-connection dialog", open: openMulti, lines: "staged-line-" },
])("the port picker in $dialog", ({ open, lines }) => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
  });

  describe("the gesture", () => {
    it("a pointer that moves four pixels still clicks, and one that moves five drags", () => {
      open();
      press(row("sp1"), 10, 10);
      move(14, 10);
      expect(screen.queryByText(DRAGGING)).not.toBeInTheDocument();
      move(10, 15);
      expect(screen.getByText(DRAGGING)).toBeInTheDocument();
    });

    it("the distance counts both directions together", () => {
      open();
      press(row("sp1"));
      move(3, 3);
      expect(screen.getByText(DRAGGING)).toBeInTheDocument();
    });

    it("a drag that comes back near its start is still a drag", () => {
      open();
      press(row("sp1"));
      move(50, 50);
      move(0, 0);
      release(row("sp1"));
      expect(row("sp1")).toHaveAttribute("aria-pressed", "false");
      expect(lineCount()).toBe(0);
    });

    it("a drag marks its port pressed and highlights the free ports of the other side only", () => {
      open();
      press(row("sp1"));
      move(50, 50);
      expect(row("sp1")).toHaveAttribute("aria-pressed", "true");
      expect(row("tp1")).toHaveClass("bg-[#f0f6ff]");
      expect(row("sp2")).not.toHaveClass("bg-[#f0f6ff]");
      release(document.body);
      expect(row("sp1")).toHaveAttribute("aria-pressed", "false");
      expect(row("tp1")).not.toHaveClass("bg-[#f0f6ff]");
      expect(screen.queryByText(DRAGGING)).not.toBeInTheDocument();
    });

    it("a drag from the side across from an armed port marks both ports", () => {
      open();
      click(row("sp1"));
      press(row("tp2"));
      move(50, 50);
      expect(row("sp1")).toHaveAttribute("aria-pressed", "true");
      expect(row("tp2")).toHaveAttribute("aria-pressed", "true");
      expect(row("tp1")).toHaveClass("bg-[#f0f6ff]");
      expect(row("sp2")).not.toHaveClass("bg-[#f0f6ff]");
    });

    it("a drag from the right column to the left keeps source and target", () => {
      open();
      drag(row("tp2"), row("sp3"));
      fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
      expect(screen.getByRole("button", { name: "Remove eth3 to 0/0/2" })).toBeInTheDocument();
    });

    it("clicks from the right column to the left keep source and target", () => {
      open();
      click(row("tp2"));
      click(row("sp3"));
      fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
      expect(screen.getByRole("button", { name: "Remove eth3 to 0/0/2" })).toBeInTheDocument();
    });

    it.each([
      ["a port of its own side", () => row("sp2")],
      ["the port it began on", () => row("sp3")],
      ["no port", () => document.body],
    ])("a drop on %s adds no line and drops the armed port", (_where, onto) => {
      open();
      click(row("sp1"));
      drag(row("sp3"), onto());
      expect(lineCount()).toBe(0);
      expect(row("sp1")).toHaveAttribute("aria-pressed", "false");
    });

    it("a drop on a port in use adds no line", () => {
      open();
      drag(row("sp1"), row("tp1"));
      drag(row("sp2"), row("tp1"));
      expect(lineCount()).toBe(1);
    });

    it("a drag from a port in use adds no line and leaves the armed port", () => {
      open();
      drag(row("sp1"), row("tp1"));
      click(row("sp2"));
      drag(row("sp1"), row("tp2"));
      expect(lineCount()).toBe(1);
      expect(row("sp2")).toHaveAttribute("aria-pressed", "true");
    });

    it("a release with no press does nothing", () => {
      open();
      release(row("sp1"));
      expect(row("sp1")).toHaveAttribute("aria-pressed", "false");
      click(row("sp1"));
      release(row("sp1"));
      expect(row("sp1")).toHaveAttribute("aria-pressed", "true");
    });

    it("a click on another port of the same side arms that one instead", () => {
      open();
      click(row("sp1"));
      click(row("sp2"));
      expect(row("sp1")).toHaveAttribute("aria-pressed", "false");
      expect(row("sp2")).toHaveAttribute("aria-pressed", "true");
      expect(lineCount()).toBe(0);
    });

    it("arming a port clears the message about the last one", () => {
      open();
      drag(row("sp1"), row("tp1"));
      click(row("sp1"));
      const message = wholeText("P", "eth1 already has a line in this session");
      expect(screen.getByText(message)).toBeInTheDocument();
      click(row("sp2"));
      expect(screen.queryByText(message)).not.toBeInTheDocument();
    });

    it("a click on a port in use, on either side, leaves the armed port", () => {
      open();
      drag(row("sp1"), row("tp1"));
      click(row("sp2"));
      click(row("sp1"));
      click(row("tp1"));
      expect(screen.getByText(wholeText("P", "0/0/1 already has a line in this session"))).toBeInTheDocument();
      expect(row("sp2")).toHaveAttribute("aria-pressed", "true");
    });

    it("a drop that adds no line leaves the message about the last port", () => {
      open();
      drag(row("sp1"), row("tp1"));
      click(row("sp1"));
      drag(row("sp2"), document.body);
      expect(screen.getByText(wholeText("P", "eth1 already has a line in this session"))).toBeInTheDocument();
    });

    it("a drag released outside every element ends", () => {
      open();
      press(row("sp1"));
      move(50, 50);
      fireEvent.mouseUp(document);
      expect(screen.queryByText(DRAGGING)).not.toBeInTheDocument();
      expect(lineCount()).toBe(0);
    });

    it("an armed port stays the marked one while another port of its side is dragged", () => {
      open();
      click(row("sp1"));
      press(row("sp3"));
      move(50, 50);
      expect(row("sp1")).toHaveAttribute("aria-pressed", "true");
      expect(row("sp3")).toHaveAttribute("aria-pressed", "false");
    });

    it("a completed line clears the message about the last port", () => {
      open();
      drag(row("sp1"), row("tp1"));
      click(row("sp1"));
      drag(row("sp2"), row("tp2"));
      expect(screen.queryByText(wholeText("P", "eth1 already has a line in this session"))).not.toBeInTheDocument();
    });

    it("no listener is left on the window once the dialog is gone", () => {
      const added = vi.spyOn(window, "addEventListener");
      const removed = vi.spyOn(window, "removeEventListener");
      open();
      click(row("sp1"));
      cleanup();
      for (const type of ["mousemove", "mouseup"]) {
        const on = added.mock.calls.filter(([t]) => t === type).map(([, listener]) => listener);
        const off = removed.mock.calls.filter(([t]) => t === type).map(([, listener]) => listener);
        expect(on.length).toBeGreaterThan(1);
        expect(off).toEqual(on);
      }
      added.mockRestore();
      removed.mockRestore();
    });
  });

  it("the hint names the picked port and no side, whichever column it is in", () => {
    open();
    expect(screen.getByText("Drag from one port to another, or click one then the other")).toBeInTheDocument();
    click(row("sp1"));
    expect(screen.getByText(wholeText("P", "eth1 selected. Click a port on the other side to connect"))).toBeInTheDocument();
    click(row("sp1"));
    click(row("tp1"));
    expect(screen.getByText(wholeText("P", "0/0/1 selected. Click a port on the other side to connect"))).toBeInTheDocument();
  });

  it.each([
    ["a click", () => {}],
    ["a drag", () => move(50, 50)],
  ])("%s begun before the cabling went unknown does nothing when it ends", (_gesture, onTheWay) => {
    open();
    click(row("sp1"));
    press(row("tp1"));
    onTheWay();
    mockUseDeviceConnections.mockReturnValue({ data: undefined, isLoading: true });
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth" } });
    expect(screen.getAllByText("Loading ports...")).toHaveLength(2);
    release(document.body);
    expect(lineCount()).toBe(0);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "" } });
    expect(row("sp1")).toHaveAttribute("aria-pressed", "true");
    expect(row("tp1")).toHaveAttribute("aria-pressed", "false");
  });

  it("with a line drawn, confirm is disabled while the cabling is not known, and the line stays", () => {
    open();
    drag(row("sp1"), row("tp1"));
    const confirm = () => screen.getByRole("button", { name: /^(Add|Create) 1 connection$/ });
    expect(confirm()).toBeEnabled();
    mockUseDeviceConnections.mockReturnValue({ data: undefined, isLoading: true });
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth" } });
    expect(confirm()).toBeDisabled();
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "" } });
    expect(confirm()).toBeEnabled();
  });

  it("Connect 1:1 in order never reaches past the left column's filter", () => {
    open();
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth3" } });
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    expect(screen.getByRole("button", { name: "Remove eth3 to 0/0/1" })).toBeInTheDocument();
  });

  it("Connect 1:1 in order starts at the first port each filter shows", () => {
    open();
    fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "0/0/3" } });
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    expect(screen.getByRole("button", { name: "Remove eth1 to 0/0/3" })).toBeInTheDocument();
  });

  it("the free counts follow the lines, whatever the filter hides", () => {
    const four = [...TARGET_PORTS, { ...TARGET_PORTS[0], id: "tp4", name: "0/0/4" }];
    mockUsePorts.mockImplementation((id: string) => ({
      data: { [SOURCE_DEVICE]: SOURCE_PORTS, [TARGET_DEVICE]: four }[id] ?? EMPTY_PORTS,
      isLoading: false,
    }));
    open();
    expect(screen.getByText(/^Free ports: 3 .*4 /)).toBeInTheDocument();
    drag(row("sp1"), row("tp1"));
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth2" } });
    expect(screen.getByText(/^Free ports: 2 .*3 /)).toBeInTheDocument();
    drag(row("sp2"), row("tp2"));
    expect(screen.getByText(/^Free ports: 1 .*2 /)).toBeInTheDocument();
  });

  it("each column counts its cabled ports, not the ones its filter leaves", () => {
    const cable = { id: "c1", device_a_id: SOURCE_DEVICE, port_a: "eth1", device_b_id: "device-other", port_b: "x" };
    const cabled = { data: [cable], isLoading: false };
    const none = { data: EMPTY_CONNECTIONS, isLoading: false };
    mockUseDeviceConnections.mockImplementation((id: string) => (id === SOURCE_DEVICE ? cabled : none));
    open();
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth2" } });
    expect(within(screen.getByTestId("port-column-source")).getByText("3 ports, 1 cabled")).toBeInTheDocument();
    expect(within(screen.getByTestId("port-column-target")).getByText("3 ports, 0 cabled")).toBeInTheDocument();
  });

  it("each column keeps its own filter", () => {
    open();
    fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "0/0/3" } });
    expect(screen.getByLabelText("Filter source ports")).toHaveValue("");
    expect(row("sp1")).toBeInTheDocument();
    expect(screen.queryByTestId("port-row-tp1")).not.toBeInTheDocument();
  });

  it("a click on the empty area lets go of the selected line, a click on its control does not", () => {
    open();
    drag(row("sp1"), row("tp1"));
    fireEvent.click(screen.getByTestId(/^line-pill-/));
    const remove = screen.getByRole("button", { name: "Delete line eth1 to 0/0/1" });
    const control = remove.parentElement!;
    fireEvent.click(control);
    expect(remove).toBeInTheDocument();
    fireEvent.click(control.parentElement!.parentElement!);
    expect(remove).not.toBeInTheDocument();
  });

  it("the review strip holds each port's name as the other sentences do, and its button keeps the raw names", () => {
    // The stray U+2069 is dropped, the U+2029 is a space, the open U+2067 is closed.
    const raw = "et\u2069h\u2029\u2067x";
    const held = "eth \u2067x\u2069";
    const named = SOURCE_PORTS.map((p, i) => (i === 0 ? { ...p, name: raw } : p));
    mockUsePorts.mockImplementation((id: string) => ({
      data: { [SOURCE_DEVICE]: named, [TARGET_DEVICE]: TARGET_PORTS }[id] ?? EMPTY_PORTS,
      isLoading: false,
    }));
    open();
    drag(row("sp1"), row("tp1"));
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    const strip = screen.getByTestId("review-strip");
    const names = Array.from(strip.querySelectorAll("bdi"));
    expect(names.map((el) => el.textContent)).toEqual([held, "0/0/1"]);
    for (const el of names) expect(el).toHaveClass("[overflow-wrap:anywhere]", "font-mono");
    expect(within(strip).getByRole("button")).toHaveAttribute("aria-label", `Remove ${raw} to 0/0/1`);
  });

  it("the review strip says there is nothing to list", () => {
    open();
    fireEvent.click(screen.getByRole("button", { name: "Review (0)" }));
    expect(within(screen.getByTestId("review-strip")).getByText(/^No connections/)).toBeInTheDocument();
  });

  // A refusal is in a live region, so a screen reader reads it out (issue #2508).
  describe("the message", () => {
    const wired = "eth1 already has a line in this session";

    it("is an alert while it is on screen, and none is there once it is cleared", () => {
      open();
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      drag(row("sp1"), row("tp1"));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
      click(row("sp1"));
      expect(screen.getByRole("alert")).toHaveTextContent(wired);
      expect(screen.getByRole("alert").querySelector("bdi")).toHaveTextContent("eth1");
      click(row("sp2"));
      expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    });

    it("the same refusal again is a new alert, so it is read out again", () => {
      open();
      drag(row("sp1"), row("tp1"));
      const seen = new Set<Element>();
      for (let i = 0; i < 3; i++) {
        click(row("sp1"));
        expect(screen.getByRole("alert")).toHaveTextContent(wired);
        seen.add(screen.getByRole("alert"));
      }
      expect(seen.size).toBe(3);
    });

    it("stays the same alert while the dialog renders again for another reason", () => {
      open();
      drag(row("sp1"), row("tp1"));
      click(row("sp1"));
      const alert = screen.getByRole("alert");
      fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth" } });
      expect(screen.getByRole("alert")).toBe(alert);
    });

    it("does not move the focus", () => {
      open();
      const button = screen.getByRole("button", { name: "Connect 1:1 in order" });
      button.focus();
      fireEvent.click(button);
      fireEvent.click(button);
      expect(screen.getByRole("alert")).toHaveTextContent("No free ports left to pair");
      expect(button).toHaveFocus();
    });

    it("the hint and the count of free ports are not announced", () => {
      open();
      click(row("sp1"));
      for (const text of [/ selected\. /, /^Free ports:/]) {
        const el = screen.getByText((_c, e) => e?.tagName === "P" && text.test(e.textContent ?? ""));
        expect(el.closest("[role=alert], [role=status], [aria-live]")).toBeNull();
      }
    });
  });

  it("two devices may join ports of one name, and that row is shown as a place for the line", () => {
    const twins = TARGET_PORTS.map((p, i) => ({ ...p, name: SOURCE_PORTS[i].name }));
    mockUsePorts.mockImplementation((id: string) => ({
      data: { [SOURCE_DEVICE]: SOURCE_PORTS, [TARGET_DEVICE]: twins }[id] ?? EMPTY_PORTS,
      isLoading: false,
    }));
    open();
    click(row("sp1"));
    expect(row("tp1")).toHaveClass("bg-[#f0f6ff]");
    click(row("tp1"));
    expect(lineCount()).toBe(1);
    expect(row("sp2")).toHaveAttribute("data-status", "free");
  });

  // Both devices are one (a loopback): each port is shown twice and is one port.
  describe("with one device on both sides", () => {
    const rows = (portId: string) => screen.getAllByTestId(`port-row-${portId}`);
    const SELF = "Cannot connect a port to itself";
    const oneToOne = () => fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    const removes = () =>
      screen.queryAllByRole("button", { name: /^Remove / }).map((b) => b.getAttribute("aria-label"));

    function openOneDevice(names = ["eth1", "eth2", "eth3"]) {
      const ports = names.map((name, i) => ({ ...SOURCE_PORTS[0], id: `sp${i + 1}`, name }));
      mockUsePorts.mockReturnValue({ data: ports, isLoading: false });
      open(SOURCE_DEVICE);
    }

    it.each([
      ["two clicks", (a: Element, b: Element) => { click(a); click(b); }],
      ["a drag", drag],
      ["the keyboard", (a: Element, b: Element) => {
        fireEvent.keyDown(a, { key: "Enter" });
        fireEvent.keyDown(b, { key: " " });
      }],
    ])("%s from a port to itself is refused in words, either way round", (_gesture, join) => {
      openOneDevice();
      for (const [from, to] of [rows("sp1"), [...rows("sp1")].reverse()]) {
        join(from, to);
        expect(screen.getByText(SELF)).toBeInTheDocument();
        expect(lineCount()).toBe(0);
        expect(from).toHaveAttribute("aria-pressed", "false");
        click(from);
        click(from);
        expect(screen.queryByText(SELF)).not.toBeInTheDocument();
      }
    });

    it("two rows with one name are one port, as cabling reads them", () => {
      openOneDevice(["eth1", "eth1", "eth2"]);
      click(rows("sp1")[0]);
      click(rows("sp2")[1]);
      expect(screen.getByText(SELF)).toBeInTheDocument();
      expect(lineCount()).toBe(0);
      drag(rows("sp1")[0], rows("sp3")[1]);
      expect(rows("sp2").map((r) => r.dataset.status)).toEqual(["session-wired", "session-wired"]);
    });

    it("a port in use is in use in both columns, whichever column its line starts in", () => {
      openOneDevice();
      drag(rows("sp2")[1], rows("sp1")[0]);
      for (const id of ["sp1", "sp2"]) {
        expect(rows(id).map((r) => r.dataset.status)).toEqual(["session-wired", "session-wired"]);
      }
      drag(rows("sp1")[1], rows("sp3")[0]);
      expect(lineCount()).toBe(1);
      expect(screen.getByText(/^Free ports: 1 .*1 /)).toBeInTheDocument();
    });

    it("the picked port's own row in the other column is not shown as a place for the line", () => {
      openOneDevice();
      click(rows("sp1")[0]);
      expect(rows("sp1")[1]).not.toHaveClass("bg-[#f0f6ff]");
      expect(rows("sp2")[1]).toHaveClass("bg-[#f0f6ff]");
      expect(rows("sp2")[0]).not.toHaveClass("bg-[#f0f6ff]");
    });

    it("Connect 1:1 in order joins neighbours, leaves an odd port, and then has none to join", () => {
      openOneDevice(["eth1", "eth2", "eth3", "eth4", "eth5"]);
      oneToOne();
      fireEvent.click(screen.getByRole("button", { name: "Review (2)" }));
      expect(removes()).toEqual(["Remove eth1 to eth2", "Remove eth3 to eth4"]);
      oneToOne();
      expect(screen.getByText("Need at least two free ports to pair")).toBeInTheDocument();
      expect(lineCount()).toBe(2);
    });

    it("Connect 1:1 in order never joins two rows with one name", () => {
      openOneDevice(["eth1", "eth1", "eth2", "eth2"]);
      oneToOne();
      fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
      expect(removes()).toEqual(["Remove eth1 to eth2"]);
    });

    it("Connect 1:1 in order joins only ports that both columns show", () => {
      openOneDevice();
      fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "eth3" } });
      oneToOne();
      expect(screen.getByText("Need at least two free ports to pair")).toBeInTheDocument();
      expect(lineCount()).toBe(0);
    });
  });

  // The list is read again at any time: between the two ends of a gesture a port
  // can go, or be taken.
  describe("a port that left the list during the gesture", () => {
    const GONE = "0/0/2 is no longer available; pick a port again";
    /** The next render shows no 0/0/2. */
    function takeAway() {
      const fewer = TARGET_PORTS.filter((p) => p.id !== "tp2");
      mockUsePorts.mockImplementation((id: string) => ({
        data: { [SOURCE_DEVICE]: SOURCE_PORTS, [TARGET_DEVICE]: fewer }[id] ?? EMPTY_PORTS,
        isLoading: false,
      }));
      fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth" } });
      expect(screen.queryByTestId("port-row-tp2")).not.toBeInTheDocument();
    }

    it("between a press and its release: no line, no armed port, and the reason", () => {
      open();
      click(row("sp1"));
      press(row("tp2"));
      takeAway();
      release(document.body);
      expect(screen.getByText(wholeText("P", GONE))).toBeInTheDocument();
      expect(lineCount()).toBe(0);
      expect(row("sp1")).toHaveAttribute("aria-pressed", "true");
    });

    it("between the press and the release of the first click: it is not armed", () => {
      open();
      press(row("tp2"));
      takeAway();
      release(document.body);
      expect(screen.getByText(wholeText("P", GONE))).toBeInTheDocument();
      expect(screen.queryByText(/ selected\. /)).not.toBeInTheDocument();
    });

    it("between the start and the end of a drag: no line", () => {
      open();
      press(row("tp2"));
      move(50, 50);
      takeAway();
      release(row("sp1"));
      expect(lineCount()).toBe(0);
    });

    it("between the two clicks: the second says so and drops the first", () => {
      open();
      click(row("tp2"));
      takeAway();
      click(row("sp1"));
      expect(screen.getByText(wholeText("P", GONE))).toBeInTheDocument();
      expect(lineCount()).toBe(0);
    });
  });

  it("two rows of one name on one side take one line between them", () => {
    const twins = SOURCE_PORTS.map((p, i) => (i === 1 ? { ...p, name: "eth1" } : p));
    mockUsePorts.mockImplementation((id: string) => ({
      data: { [SOURCE_DEVICE]: twins, [TARGET_DEVICE]: TARGET_PORTS }[id] ?? EMPTY_PORTS,
      isLoading: false,
    }));
    open();
    fireEvent.click(screen.getByRole("button", { name: "Connect 1:1 in order" }));
    fireEvent.click(screen.getByRole("button", { name: "Review (2)" }));
    expect(screen.getByRole("button", { name: "Remove eth1 to 0/0/1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove eth3 to 0/0/2" })).toBeInTheDocument();
    expect(row("sp2")).toHaveAttribute("data-status", "session-wired");
  });

  // jsdom lays nothing out: rows 28 pixels high from 100 down, under an area 300
  // wide and 260 high whose top is at 60.
  describe("the drawn line", () => {
    const AREA = { top: 60, width: 300, height: 260 };
    let area = AREA;
    let resized: (() => void)[] = [];
    const scrolled: Record<string, number> = {};

    beforeEach(() => {
      area = AREA;
      resized = [];
      scrolled.source = scrolled.target = 0;
      vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
        if (!this.dataset.portId) return area as DOMRect;
        const index = Number(this.dataset.portId.replace(/\D+/, "")) - 1;
        return { top: 100 + index * 28 - scrolled[this.dataset.side!], height: 28 } as DOMRect;
      });
      vi.stubGlobal(
        "ResizeObserver",
        class {
          private readonly callback: () => void;
          constructor(callback: () => void) {
            this.callback = callback;
          }
          observe(el: Element) {
            if (el.querySelector("svg path, p")) resized.push(this.callback);
          }
          unobserve() {}
          disconnect() {
            resized = resized.filter((callback) => callback !== this.callback);
          }
        },
      );
    });
    afterEach(() => {
      vi.restoreAllMocks();
      vi.unstubAllGlobals();
    });

    const drawn = () => screen.getByTestId(new RegExp(`^${lines}`));
    const curve = (y1: number, y2: number, width = 300) =>
      `M 0 ${y1} C ${width / 2} ${y1}, ${width / 2} ${y2}, ${width} ${y2}`;

    function scroll(side: "source" | "target", top: number) {
      scrolled[side] = top;
      const list = within(screen.getByTestId(`port-column-${side}`)).getByRole("list");
      fireEvent.scroll(list, { target: { scrollTop: top } });
    }

    /** Forty ports a side, more than a column shows. */
    function openLong() {
      const long = (prefix: string, like: Port[]) =>
        Array.from({ length: 40 }, (_, i) => ({ ...like[0], id: `${prefix}${i + 1}`, name: `${prefix}-${i + 1}` }));
      const byDevice: Record<string, Port[]> = { [SOURCE_DEVICE]: long("sp", SOURCE_PORTS), [TARGET_DEVICE]: long("tp", TARGET_PORTS) };
      mockUsePorts.mockImplementation((id: string) => ({ data: byDevice[id] ?? EMPTY_PORTS, isLoading: false }));
      open();
    }

    it("runs from the middle of one row to the middle of the other, its control halfway", () => {
      open();
      drag(row("sp1"), row("tp3"));
      expect(drawn()).toHaveAttribute("d", curve(54, 110));
      expect(drawn()).toHaveAttribute("opacity", "1");
      expect(drawn()).toHaveAttribute("stroke-width", "2");
      expect(drawn()).toHaveAttribute("fill", "none");
      expect(screen.getByTestId(/^line-pill-/).closest("[style*='top']")).toHaveStyle({ top: "82px" });
    });

    it("follows a scroll of either column", () => {
      openLong();
      drag(row("sp3"), row("tp4"));
      expect(drawn()).toHaveAttribute("d", curve(110, 138));
      scroll("source", 10);
      expect(drawn()).toHaveAttribute("d", curve(100, 138));
      scroll("target", 20);
      expect(drawn()).toHaveAttribute("d", curve(100, 118));
    });

    it("an end scrolled out above takes the area's top edge, faded", () => {
      openLong();
      drag(row("sp1"), row("tp2"));
      scroll("source", 700);
      expect(screen.queryByTestId("port-row-sp1")).not.toBeInTheDocument();
      expect(drawn()).toHaveAttribute("d", curve(0, 82));
      expect(drawn()).toHaveAttribute("opacity", "0.35");
    });

    it("an end of the right column scrolled out above takes the top edge too", () => {
      openLong();
      drag(row("sp1"), row("tp2"));
      scroll("target", 700);
      expect(drawn()).toHaveAttribute("d", curve(54, 0));
    });

    it("an end scrolled out below takes the area's bottom edge", () => {
      openLong();
      scroll("target", 860);
      const far = row("tp35");
      drag(row("sp1"), far);
      scroll("target", 100);
      expect(screen.queryByTestId("port-row-tp35")).not.toBeInTheDocument();
      expect(drawn()).toHaveAttribute("d", curve(54, 260));
      expect(drawn()).toHaveAttribute("opacity", "0.35");
    });

    it("an end the filter hides takes an edge", () => {
      open();
      drag(row("sp1"), row("tp2"));
      fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "0/0/3" } });
      expect(drawn()).toHaveAttribute("d", curve(54, 260));
      expect(drawn()).toHaveAttribute("opacity", "0.35");
    });

    it("a first port the filter hides ends at the bottom edge, on the left too", () => {
      open();
      drag(row("sp1"), row("tp1"));
      fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth3" } });
      expect(drawn()).toHaveAttribute("d", curve(260, 54));
      expect(drawn()).toHaveAttribute("opacity", "0.35");
    });

    it("an end whose port left the list is measured again and takes the bottom edge", () => {
      open();
      drag(row("sp1"), row("tp3"));
      const fewer = TARGET_PORTS.slice(0, 2);
      mockUsePorts.mockImplementation((id: string) => ({
        data: { [SOURCE_DEVICE]: SOURCE_PORTS, [TARGET_DEVICE]: fewer }[id] ?? EMPTY_PORTS,
        isLoading: false,
      }));
      click(row("sp2"));
      expect(screen.queryByTestId("port-row-tp3")).not.toBeInTheDocument();
      expect(drawn()).toHaveAttribute("d", curve(54, 260));
    });

    it("takes no pointer, is hidden from a screen reader, and centers its control", () => {
      open();
      drag(row("sp1"), row("tp1"));
      expect(drawn().parentElement).toHaveClass("pointer-events-none");
      expect(drawn().parentElement).toHaveAttribute("aria-hidden", "true");
      expect(screen.getByTestId(/^line-pill-/).closest("[style*='top']")).toHaveStyle({
        left: "50%",
        transform: "translate(-50%, -50%)",
      });
    });

    it("the area is not watched once the dialog is gone", () => {
      open();
      expect(resized).toHaveLength(1);
      cleanup();
      expect(resized).toHaveLength(0);
    });

    it.each([
      ["source", "eth3", curve(260, 82)],
      ["target", "0/0/3", curve(54, 260)],
    ] as const)("an end of the %s column ends at its port again as soon as a cleared filter brings the row back", (side, other, hidden) => {
      open();
      drag(row("sp1"), row("tp2"));
      const filter = screen.getByLabelText(`Filter ${side} ports`);
      fireEvent.change(filter, { target: { value: other } });
      expect(drawn()).toHaveAttribute("d", hidden);
      fireEvent.change(filter, { target: { value: "" } });
      expect(drawn()).toHaveAttribute("d", curve(54, 82));
      expect(drawn()).toHaveAttribute("opacity", "1");
    });

    it("rows that only come, below one that stays, are measured too", () => {
      open();
      drag(row("sp1"), row("tp2"));
      const filter = screen.getByLabelText("Filter target ports");
      fireEvent.change(filter, { target: { value: "0/0/1" } });
      expect(drawn()).toHaveAttribute("d", curve(54, 260));
      fireEvent.change(filter, { target: { value: "" } });
      expect(drawn()).toHaveAttribute("d", curve(54, 82));
      expect(drawn()).toHaveAttribute("opacity", "1");
    });

    it("rows that come and go in one step are measured in a bounded number of rounds", () => {
      openLong();
      drag(row("sp1"), row("tp2"));
      const measure = vi.mocked(HTMLElement.prototype.getBoundingClientRect);
      measure.mockClear();
      fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "tp-39" } });
      fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "" } });
      const rounds = measure.mock.contexts.filter((el) => !(el as HTMLElement).dataset.portId).length;
      expect(rounds).toBeGreaterThan(0);
      expect(rounds).toBeLessThanOrEqual(8);
    });

    it("is measured again when the area changes size", () => {
      open();
      drag(row("sp1"), row("tp1"));
      area = { top: 50, width: 400, height: 200 };
      act(() => resized.forEach((callback) => callback()));
      expect(drawn()).toHaveAttribute("d", curve(64, 64, 400));
    });
  });
});

// What the two dialogs do differently today, each in the words of its own dialog.
describe("where the dialogs differ", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockStandardPorts(mockUsePorts);
    mockUseDeviceConnections.mockReturnValue({ data: EMPTY_CONNECTIONS, isLoading: false });
  });

  it("the multi-connection dialog takes no port while its batch is out", () => {
    openMulti();
    drag(row("sp1"), row("tp1"));
    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    expect(row("sp2")).toHaveAttribute("aria-disabled", "true");
    fireEvent.keyDown(row("sp2"), { key: "Enter" });
    drag(row("sp2"), row("tp2"));
    expect(lineCount()).toBe(1);
    expect(row("sp2")).toHaveAttribute("aria-pressed", "false");
  });

  it("while its batch is out the multi-connection dialog keeps its lines and its devices", () => {
    openMulti();
    drag(row("sp1"), row("tp1"));
    fireEvent.click(screen.getByRole("button", { name: "Review (1)" }));
    fireEvent.click(screen.getByTestId(/^line-pill-/));
    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    expect(screen.getByRole("button", { name: "Remove eth1 to 0/0/1" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Delete line eth1 to 0/0/1" })).toBeDisabled();
    for (const change of screen.getAllByRole("button", { name: "Change" })) expect(change).toBeDisabled();
    expect(screen.getByRole("button", { name: "Connect 1:1 in order" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Creating..." })).toBeDisabled();
  });

  it("a drag begun before the batch went out adds no line when it ends", () => {
    openMulti();
    drag(row("sp1"), row("tp1"));
    press(row("sp2"));
    move(50, 50);
    fireEvent.click(screen.getByRole("button", { name: "Create 1 connection" }));
    release(row("tp2"));
    expect(lineCount()).toBe(1);
  });

  it("the wiring dialog draws a line in its layer's dash, the multi-connection dialog a duplicate's", () => {
    openWiring();
    fireEvent.click(screen.getByTestId("new-line-layer-L3"));
    drag(row("sp1"), row("tp1"));
    expect(screen.getByTestId(/^wiring-line-/)).toHaveAttribute("stroke-dasharray", LAYER_STYLES.L3.strokeDasharray);
    cleanup();

    const cable = { id: "c1", device_a_id: SOURCE_DEVICE, port_a: "eth1", device_b_id: TARGET_DEVICE, port_b: "0/0/1" };
    mockUseDeviceConnections.mockReturnValue({ data: [cable], isLoading: false });
    openMulti();
    drag(row("sp1"), row("tp1"));
    drag(row("sp2"), row("tp2"));
    const [duplicate, plain] = screen.getAllByTestId(/^staged-line-/);
    expect(duplicate).toHaveAttribute("stroke-dasharray", "4 3");
    expect(plain).not.toHaveAttribute("stroke-dasharray");
  });

  it("each column of the wiring dialog names its device's topology type", () => {
    openWiring(TARGET_DEVICE, "CLOUD");
    for (const side of ["source", "target"]) {
      expect(within(screen.getByTestId(`port-column-${side}`)).getByText("CLOUD")).toBeInTheDocument();
    }
  });

  it("a change of device clears that side's filter and the armed port, and keeps the other filter", () => {
    openMulti();
    fireEvent.change(screen.getByLabelText("Filter source ports"), { target: { value: "eth" } });
    fireEvent.change(screen.getByLabelText("Filter target ports"), { target: { value: "0/0" } });
    click(row("tp1"));
    fireEvent.click(screen.getAllByRole("button", { name: "Change" })[0]);
    pickDevice("Device A", SOURCE_DEVICE);
    expect(screen.getByLabelText("Filter source ports")).toHaveValue("");
    expect(screen.getByLabelText("Filter target ports")).toHaveValue("0/0");
    expect(row("tp1")).toHaveAttribute("aria-pressed", "false");
  });
});
