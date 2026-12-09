import { http, HttpResponse } from "msw";
import { fireEvent, render, screen } from "@testing-library/react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createQueryClient } from "@/lib/createQueryClient";
import { Routes, Route } from "react-router-dom";
import { MemoryDataRouter } from "../dataRouter";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

// TOPO-UI-38: both History panels are `absolute right-0 top-0 h-full`, so the box
// they cover is the box of their nearest positioned ancestor. Before the fix the
// page gave them none, so in a browser they took the viewport: the panel covered
// the right end of the editor toolbar (Save, History, Save as Template, Clear
// canvas) and the app header. jsdom lays nothing out and applies no stylesheet,
// so these tests read the DOM facts the layout follows from: the panel itself is
// `absolute right-0 top-0 h-full` and not `fixed` (a fixed or `h-screen` panel
// takes the viewport whatever its ancestors are), its nearest ancestor with a
// Tailwind position class (`relative`, `absolute`, `fixed`, `sticky`) or an inline
// `position` is the canvas area, which holds the React Flow canvas and no toolbar
// control, and the panel is not inside the React Flow element.
//
// Two limits of the reading. The React Flow mock below renders a bare div and
// leaves out React Flow's real wrapper, which has an inline `position: relative;
// z-index: 0`: a panel moved inside <ReactFlow> would stack under the z-10 bars in
// a browser, so the test refuses that placement by name rather than through the
// ancestor walk. And the walk recognises only the four position classes and an
// inline `position`: an honest refactor that positions the canvas area through an
// arbitrary-value class (`[position:relative]`) or a CSS module, or that puts the
// panels in an overlay wrapper of their own, needs this test updated with it.
// The geometry itself is checked by the browser journey that clicks Save with the
// panel open (tests/e2e/test_topology_version_restore_playwright.py).

vi.mock("react-hot-toast", () => ({
  default: Object.assign(vi.fn(), {
    error: vi.fn(),
    success: vi.fn(),
    custom: vi.fn(),
    dismiss: vi.fn(),
  }),
}));

vi.mock("@xyflow/react", async () => {
  const actual = await vi.importActual<typeof import("@xyflow/react")>("@xyflow/react");
  return {
    ...actual,
    ReactFlow: (props: { children?: React.ReactNode }) => (
      <div data-testid="react-flow">{props.children}</div>
    ),
    Background: () => <div data-testid="rf-background" />,
    Controls: () => <div data-testid="rf-controls" />,
    MiniMap: () => <div data-testid="rf-minimap" />,
  };
});

vi.mock("@/api/inventory", async () => {
  const actual = await vi.importActual<typeof import("@/api/inventory")>("@/api/inventory");
  return {
    ...actual,
    hydrateCanvasNodes: (d: Parameters<typeof actual.hydrateCanvasNodes>[0]) => Promise.resolve(d),
  };
});

vi.mock("@/components/equipment-browser/EquipmentBrowser", () => ({
  EquipmentBrowser: () => <div data-testid="equipment-browser" />,
}));

import { server } from "../mocks/server";
import { waitForCanvasReady } from "../canvasReady";
import { TopologyEditorPage } from "@/pages/TopologyEditorPage";
import { useTopologyStore } from "@/stores/topologyStore";

const TOPO_ID = "topo-panel-1";
const RES_ID = "res-panel-1";

function deviceNode(id: string, deviceId: string) {
  return {
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id: deviceId, name: deviceId, topology_type: "PHYSICAL" },
      label: deviceId,
      topologyType: "PHYSICAL",
    },
  };
}

const TOPOLOGY = {
  id: TOPO_ID,
  name: "Panel topology",
  created_by: "u",
  owner_name: "u",
  created_at: "2026-05-01T00:00:00Z",
  updated_at: "2026-05-01T00:00:00Z",
  modified_by: null,
  revision: 2,
  canvas_data: { nodes: [deviceNode("n-a", "d-a")], edges: [], selectedEdgeLayer: "L2" },
};

const VERSION_1 = {
  id: "v-1",
  topology_id: TOPO_ID,
  version_number: 1,
  name: "Panel topology",
  description: "first save",
  created_by: "u",
  author_name: "u",
  created_at: "2026-05-02T00:00:00Z",
  restored_from_id: null,
};

const FORK = {
  id: "fork-panel-1",
  reservation_id: RES_ID,
  parent_topology_id: TOPO_ID,
  parent_version_id: null,
  status: "ACTIVE",
  canvas_data: { nodes: [deviceNode("fork-node", "d-fork")], edges: [], selectedEdgeLayer: "L2" },
  created_at: "2026-06-01T00:00:00Z",
  updated_at: "2026-06-01T00:00:00Z",
  connections: [],
  versions: [
    {
      id: "fv-1",
      fork_id: "fork-panel-1",
      version_number: 1,
      restored_from_id: null,
      created_at: "2026-06-01T00:00:00Z",
    },
  ],
  draft_restored_from_id: null,
};

const RESERVATION = {
  id: RES_ID,
  user_id: "u",
  owner_name: "u",
  device_ids: ["d-fork"],
  topology_id: TOPO_ID,
  topology_type: "PHYSICAL",
  purpose: "panel test",
  start_time: "2026-06-01T00:00:00Z",
  end_time: "2026-06-02T00:00:00Z",
  status: "ACTIVE",
  created_at: "2026-05-01T00:00:00Z",
};

function renderEditor(path: string) {
  const client = createQueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryDataRouter initialEntries={[path]}>
        <Routes>
          <Route path="/topology/:id" element={<TopologyEditorPage />} />
        </Routes>
      </MemoryDataRouter>
    </QueryClientProvider>,
  );
}

const POSITION_CLASSES = ["relative", "absolute", "fixed", "sticky"];

/** The element an absolutely positioned child of `el` is laid out against: its
 *  nearest ancestor with a position class or an inline position, or null for
 *  none (in a browser, the viewport). */
function positionedAncestor(el: HTMLElement): HTMLElement | null {
  for (let node = el.parentElement; node; node = node.parentElement) {
    if (POSITION_CLASSES.some((c) => node.classList.contains(c))) return node;
    if (node.style.position && node.style.position !== "static") return node;
  }
  return null;
}

/** The toolbar row: the nearest element that holds both its first control
 *  (Back) and History. */
function toolbar(): HTMLElement {
  const back = screen.getByRole("button", { name: "Back" });
  const history = screen.getByRole("button", { name: "History" });
  let node: HTMLElement | null = back.parentElement;
  while (node && !node.contains(history)) node = node.parentElement;
  if (!node) throw new Error("no element holds both Back and History");
  return node;
}

function expectPanelInsideTheCanvasArea(panel: HTMLElement) {
  // The panel's own classes: laid out against its positioned ancestor, at its
  // right edge, its full height. `fixed` or `h-screen` would take the viewport.
  for (const cls of ["absolute", "right-0", "top-0", "h-full"]) {
    expect(panel.classList.contains(cls), cls).toBe(true);
  }
  for (const cls of ["fixed", "h-screen"]) {
    expect(panel.classList.contains(cls), cls).toBe(false);
  }
  // Not inside React Flow, whose real wrapper (left out by the mock) is a
  // positioned box at z-index 0 that the canvas bars stack above.
  expect(screen.getByTestId("react-flow").contains(panel)).toBe(false);

  const box = positionedAncestor(panel);
  // A panel with no positioned ancestor covers the viewport's right side.
  expect(box).not.toBeNull();
  expect(box!.contains(screen.getByTestId("react-flow"))).toBe(true);

  const bar = toolbar();
  const controls = Array.from(bar.querySelectorAll<HTMLElement>("button, input"));
  // The enumeration is the whole toolbar, Save and History among it.
  expect(controls).toContain(screen.getByRole("button", { name: "History" }));
  expect(controls.length).toBeGreaterThan(5);
  for (const control of controls) {
    const label = control.textContent || control.getAttribute("aria-label") || control.tagName;
    expect(box!.contains(control), label).toBe(false);
  }
  // The box is not the toolbar's container either, and comes after it: the
  // canvas area is the flex row below the toolbar.
  expect(box!.contains(bar)).toBe(false);
  expect(bar.compareDocumentPosition(box!) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
}

beforeAll(() => {
  HTMLDialogElement.prototype.showModal = vi.fn(function (this: HTMLDialogElement) {
    this.open = true;
  });
  HTMLDialogElement.prototype.close = vi.fn(function (this: HTMLDialogElement) {
    this.open = false;
  });
});

beforeEach(() => {
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

afterEach(() => {
  vi.clearAllMocks();
  useTopologyStore.setState({ nodes: [], edges: [], selectedEdgeLayer: "L2" });
});

describe("TopologyEditorPage History panel placement (TOPO-UI-38)", () => {
  it("a plain topology's History panel is laid out against the canvas area, which holds no toolbar control", async () => {
    server.use(
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(TOPOLOGY)),
      http.get("/api/ai/status", () => HttpResponse.json({ enabled: true })),
      http.get(`/api/cabling/topologies/${TOPO_ID}/versions`, () =>
        HttpResponse.json({ items: [VERSION_1], total: 1, skip: 0, limit: 500 }),
      ),
    );
    renderEditor(`/topology/${TOPO_ID}`);
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const panel = screen.getByRole("complementary", { name: "Version history panel" });
    await screen.findByRole("checkbox", { name: "Select version 1" });

    // Every control of a plain topology's toolbar is enumerated, the ones the
    // panel used to cover by name.
    for (const name of ["Use AI", "Save", "History", "Save as Template", "Clear canvas"]) {
      expect(toolbar().contains(screen.getByRole("button", { name }))).toBe(true);
    }
    expect(toolbar().contains(screen.getByRole("textbox", { name: "Version description" }))).toBe(
      true,
    );
    expectPanelInsideTheCanvasArea(panel);
  });

  it("a live edit's fork History panel is laid out against the canvas area, which holds no toolbar control", async () => {
    server.use(
      http.get(`/api/reservations/${RES_ID}/fork`, () => HttpResponse.json(FORK)),
      http.get(`/api/cabling/topologies/${TOPO_ID}`, () => HttpResponse.json(TOPOLOGY)),
      http.get(`/api/reservations/${RES_ID}`, () => HttpResponse.json(RESERVATION)),
      http.get("/api/ai/status", () => HttpResponse.json({ enabled: false })),
    );
    renderEditor(`/topology/${TOPO_ID}?reservationId=${RES_ID}`);
    await screen.findByText("EDITING LIVE RESERVATION");
    await waitForCanvasReady();

    fireEvent.click(screen.getByRole("button", { name: "History" }));
    const panel = screen.getByRole("complementary", { name: "Fork version history panel" });

    for (const name of ["History", "Clear canvas"]) {
      expect(toolbar().contains(screen.getByRole("button", { name }))).toBe(true);
    }
    expectPanelInsideTheCanvasArea(panel);
  });
});
