import { useTopologyStore } from "@/stores/topologyStore";
import { useAuthStore } from "@/stores/authStore";
import { EdgeChangeset, NodeChangeset, type Node, type Edge } from "@xyflow/react";
import type {
  CanvasNodeData,
  DeviceNodeData,
  L3RouteIntent,
  LayerEdgeData,
  CanvasData,
  NetworkElementNodeData,
} from "@/types/topology.types";

const makeNode = (id: string): Node<DeviceNodeData> =>
  ({
    id,
    type: "deviceNode",
    position: { x: 0, y: 0 },
    data: {
      device: { id, name: `device-${id}` },
      label: `device-${id}`,
      topologyType: "PHYSICAL",
    },
  }) as Node<DeviceNodeData>;

const makeElementNode = (id: string, label = "VLAN segment"): Node<NetworkElementNodeData> =>
  ({
    id,
    type: "networkElementNode",
    position: { x: 0, y: 0 },
    data: {
      element: { id: `elem-${id}`, element_type: "vlan_segment", label, attrs: {} },
    },
  }) as Node<NetworkElementNodeData>;

const makeEdge = (id: string, source: string, target: string): Edge<LayerEdgeData> =>
  ({
    id,
    source,
    target,
    type: "layerEdge",
    data: { layer: "L2" },
  }) as Edge<LayerEdgeData>;

describe("topologyStore", () => {
  beforeEach(() => {
    useTopologyStore.getState().clearTopology();
  });

  it("initializes with empty nodes and edges", () => {
    const state = useTopologyStore.getState();
    expect(state.nodes).toEqual([]);
    expect(state.edges).toEqual([]);
    expect(state.selectedEdgeLayer).toBe("L2");
  });

  it("addDeviceNode adds a node", () => {
    const node = makeNode("n1");
    useTopologyStore.getState().addDeviceNode(node);
    const state = useTopologyStore.getState();
    expect(state.nodes).toHaveLength(1);
    expect(state.nodes[0].id).toBe("n1");
  });

  it("clearTopology resets state", () => {
    useTopologyStore.getState().addDeviceNode(makeNode("n1"));
    useTopologyStore.getState().setSelectedEdgeLayer("L3");
    useTopologyStore.getState().clearTopology();
    const state = useTopologyStore.getState();
    expect(state.nodes).toEqual([]);
    expect(state.edges).toEqual([]);
    expect(state.selectedEdgeLayer).toBe("L2");
  });

  it("setSelectedEdgeLayer updates layer", () => {
    useTopologyStore.getState().setSelectedEdgeLayer("L1");
    expect(useTopologyStore.getState().selectedEdgeLayer).toBe("L1");
  });

  it("onConnect creates an edge with current layer", () => {
    useTopologyStore.getState().addDeviceNode(makeNode("a"));
    useTopologyStore.getState().addDeviceNode(makeNode("b"));
    useTopologyStore.getState().setSelectedEdgeLayer("L3");
    useTopologyStore.getState().onConnect({ source: "a", target: "b", sourceHandle: null, targetHandle: null });
    const edges = useTopologyStore.getState().edges;
    expect(edges).toHaveLength(1);
    expect(edges[0].source).toBe("a");
    expect(edges[0].target).toBe("b");
    expect(edges[0].data?.layer).toBe("L3");
  });

  it("loadCanvas sets nodes and edges from data", () => {
    const canvasData: CanvasData = {
      nodes: [makeNode("x")],
      edges: [makeEdge("e1", "x", "x")],
      selectedEdgeLayer: "L1",
    };
    useTopologyStore.getState().loadCanvas(canvasData);
    const state = useTopologyStore.getState();
    expect(state.nodes).toHaveLength(1);
    expect(state.edges).toHaveLength(1);
    expect(state.selectedEdgeLayer).toBe("L1");
  });

  it("loadCanvas falls back to empty/L2 when fields are missing", () => {
    // CanvasData with absent nodes/edges/layer exercises the ?? defaults.
    useTopologyStore.getState().loadCanvas({} as CanvasData);
    const state = useTopologyStore.getState();
    expect(state.nodes).toEqual([]);
    expect(state.edges).toEqual([]);
    expect(state.selectedEdgeLayer).toBe("L2");
  });

  // @xyflow/react 13 hands onNodesChange / onEdgesChange a changeset, so these
  // build the library's own NodeChangeset / EdgeChangeset, never an array or a
  // hand-rolled object shaped like one.
  it("onNodesChange applies a position change", () => {
    useTopologyStore.getState().addDeviceNode(makeNode("a"));
    useTopologyStore
      .getState()
      .onNodesChange(
        new NodeChangeset([{ id: "a", type: "position", position: { x: 42, y: 99 }, dragging: false }]),
      );
    const node = useTopologyStore.getState().nodes[0];
    expect(node.position).toEqual({ x: 42, y: 99 });
  });

  it("onNodesChange applies a remove change", () => {
    useTopologyStore.getState().addDeviceNode(makeNode("a"));
    useTopologyStore.getState().addDeviceNode(makeNode("b"));
    useTopologyStore.getState().onNodesChange(new NodeChangeset([{ id: "a", type: "remove" }]));
    const ids = useTopologyStore.getState().nodes.map((n) => n.id);
    expect(ids).toEqual(["b"]);
  });

  it("onEdgesChange applies a remove change", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b")],
      edges: [makeEdge("e1", "a", "b")],
      selectedEdgeLayer: "L2",
    });
    useTopologyStore.getState().onEdgesChange(new EdgeChangeset([{ id: "e1", type: "remove" }]));
    expect(useTopologyStore.getState().edges).toEqual([]);
  });

  it("onNodesChange applies a whole changeset: every change, every node, order and untouched nodes kept", () => {
    const store = useTopologyStore.getState();
    store.addDeviceNode(makeNode("a"));
    store.addDeviceNode(makeNode("b"));
    store.addDeviceNode(makeNode("c"));
    store.addDeviceNode(makeNode("d"));
    const untouched = useTopologyStore.getState().nodes[3];
    const changes = new NodeChangeset<Node<CanvasNodeData>>([
      { id: "c", type: "select", selected: true },
      { id: "a", type: "position", position: { x: 5, y: 6 } },
      { id: "b", type: "remove" },
      // Two changes on one node apply in the order given, the later one last.
      { id: "c", type: "position", position: { x: 1, y: 1 } },
      { id: "c", type: "position", position: { x: 7, y: 8 } },
    ]);
    useTopologyStore.getState().onNodesChange(changes);
    const nodes = useTopologyStore.getState().nodes;
    expect(nodes.map((n) => n.id)).toEqual(["a", "c", "d"]);
    expect(nodes[0].position).toEqual({ x: 5, y: 6 });
    expect(nodes[1].selected).toBe(true);
    expect(nodes[1].position).toEqual({ x: 7, y: 8 });
    // A node with no change is passed through by reference, as v12 did.
    expect(nodes[2]).toBe(untouched);
  });

  it("onEdgesChange applies a whole changeset: select one edge, remove another, keep the rest", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b")],
      edges: [makeEdge("e1", "a", "b"), makeEdge("e2", "a", "b"), makeEdge("e3", "a", "b")],
      selectedEdgeLayer: "L2",
    });
    const changes = new EdgeChangeset<Edge<LayerEdgeData>>([
      { id: "e3", type: "select", selected: true },
      { id: "e1", type: "remove" },
    ]);
    useTopologyStore.getState().onEdgesChange(changes);
    const edges = useTopologyStore.getState().edges;
    expect(edges.map((e) => [e.id, e.selected])).toEqual([
      ["e2", undefined],
      ["e3", true],
    ]);
    // The edge data rides along untouched.
    expect(edges[1].data).toEqual({ layer: "L2" });
  });

  it("addEnrichedEdge adds an edge carrying the supplied layer data", () => {
    useTopologyStore.getState().addDeviceNode(makeNode("a"));
    useTopologyStore.getState().addDeviceNode(makeNode("b"));
    const data: LayerEdgeData = { layer: "L1", pathValid: true, pathHopCount: 3 };
    useTopologyStore
      .getState()
      .addEnrichedEdge({ source: "a", target: "b", sourceHandle: null, targetHandle: null }, data);
    const edges = useTopologyStore.getState().edges;
    expect(edges).toHaveLength(1);
    expect(edges[0].type).toBe("layerEdge");
    expect(edges[0].data).toMatchObject({ layer: "L1", pathValid: true, pathHopCount: 3 });
  });

  it("addEnrichedEdge never dedupes: two same-pair, same-handle edges (e.g. an AI proposal with two role-pair edges) both land (review round 3 item 9)", () => {
    useTopologyStore.getState().addDeviceNode(makeNode("a"));
    useTopologyStore.getState().addDeviceNode(makeNode("b"));
    const connection = { source: "a", target: "b", sourceHandle: null, targetHandle: null };
    useTopologyStore.getState().addEnrichedEdge(connection, { layer: "L1", isProposal: true });
    // addEdge's connectionExists guard (the old implementation) would refuse
    // this second call outright, since it is identical source/target/handles.
    useTopologyStore.getState().addEnrichedEdge(connection, { layer: "L2", isProposal: true });

    const edges = useTopologyStore.getState().edges;
    expect(edges).toHaveLength(2);
    const ids = edges.map((e) => e.id);
    expect(new Set(ids).size).toBe(2);
    expect(edges.map((e) => e.data?.layer).sort()).toEqual(["L1", "L2"]);
  });

  it("acceptProposalNodes clears isProposal on proposal nodes and edges", () => {
    const proposalNode = {
      ...makeNode("p"),
      data: { ...makeNode("p").data, isProposal: true },
    } as Node<DeviceNodeData>;
    const proposalEdge = {
      ...makeEdge("pe", "p", "p"),
      data: { layer: "L2", isProposal: true },
    } as Edge<LayerEdgeData>;
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("keep"), proposalNode],
      edges: [makeEdge("ke", "keep", "keep"), proposalEdge],
      selectedEdgeLayer: "L2",
    });

    useTopologyStore.getState().acceptProposalNodes();

    const state = useTopologyStore.getState();
    // All nodes/edges remain, but none are still flagged as a proposal.
    expect(state.nodes).toHaveLength(2);
    expect(state.edges).toHaveLength(2);
    expect(state.nodes.every((n) => !n.data?.isProposal)).toBe(true);
    expect(state.edges.every((e) => !e.data?.isProposal)).toBe(true);
  });

  it("updateEdgePathStatuses commits every update in a single set() call (review item 10a)", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b"), makeNode("c")],
      edges: [makeEdge("e1", "a", "b"), makeEdge("e2", "b", "c")],
      selectedEdgeLayer: "L2",
    });
    const updates = new Map<string, { pathValid: boolean | null; hopCount?: number }>([
      ["e1", { pathValid: true, hopCount: 2 }],
      ["e2", { pathValid: false }],
    ]);
    useTopologyStore.getState().updateEdgePathStatuses(updates);
    const edges = useTopologyStore.getState().edges;
    const e1 = edges.find((e) => e.id === "e1");
    const e2 = edges.find((e) => e.id === "e2");
    expect(e1?.data?.pathValid).toBe(true);
    expect(e1?.data?.pathHopCount).toBe(2);
    expect(e2?.data?.pathValid).toBe(false);
    expect(e2?.data?.pathHopCount).toBeUndefined();
  });

  // Issue #1658: cabling's save projection drops exactly these keys from a line
  // (PATH_CHECK_EDGE_DATA_KEYS in services/cabling/app/services/canvas_nodes.py);
  // a new key the path check writes must be added there too.
  it("updateEdgePathStatuses writes pathValid and pathHopCount on the line's data and nothing else (issue #1658)", () => {
    const line = makeEdge("e1", "a", "b");
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b")],
      edges: [line],
      selectedEdgeLayer: "L2",
    });
    useTopologyStore.getState().updateEdgePathStatuses(new Map([["e1", { pathValid: false, hopCount: 3 }]]));
    const after = useTopologyStore.getState().edges[0];
    const { data: afterData, ...afterRest } = after;
    const { data: beforeData, ...beforeRest } = line;
    expect(afterRest).toEqual(beforeRest);
    expect(afterData).toEqual({ ...beforeData, pathValid: false, pathHopCount: 3 });
  });

  it("updateEdgePathStatuses is a no-op for an empty update map", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b")],
      edges: [makeEdge("e1", "a", "b")],
      selectedEdgeLayer: "L2",
    });
    const before = useTopologyStore.getState().edges;
    useTopologyStore.getState().updateEdgePathStatuses(new Map());
    expect(useTopologyStore.getState().edges).toBe(before);
  });

  it("updateEdgePathStatuses leaves an edge with no matching update completely untouched", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b"), makeNode("c")],
      edges: [makeEdge("e1", "a", "b"), makeEdge("e2", "b", "c")],
      selectedEdgeLayer: "L2",
    });
    const edgesBefore = useTopologyStore.getState().edges;
    const e2Before = edgesBefore.find((e) => e.id === "e2");
    // Only e1 is updated; e2 has no entry in the map at all (the `!update`
    // passthrough branch), not merely an update that happens to match its
    // current values.
    const updates = new Map<string, { pathValid: boolean | null; hopCount?: number }>([
      ["e1", { pathValid: true, hopCount: 5 }],
    ]);

    useTopologyStore.getState().updateEdgePathStatuses(updates);

    const edgesAfter = useTopologyStore.getState().edges;
    const e1After = edgesAfter.find((e) => e.id === "e1");
    const e2After = edgesAfter.find((e) => e.id === "e2");
    expect(e1After?.data?.pathValid).toBe(true);
    expect(e1After?.data?.pathHopCount).toBe(5);
    // The untouched edge is the SAME object reference, not just equal data:
    // the map() passthrough returns `e` itself for a non-matching id.
    expect(e2After).toBe(e2Before);
    expect(e2After?.data).toBe(e2Before?.data);
  });

  it("removeEdge removes exactly the one edge (review item 2)", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b"), makeNode("c")],
      edges: [makeEdge("e1", "a", "b"), makeEdge("e2", "b", "c")],
      selectedEdgeLayer: "L2",
    });
    useTopologyStore.getState().removeEdge("e1");
    expect(useTopologyStore.getState().edges.map((e) => e.id)).toEqual(["e2"]);
  });

  it("removeEdgesIncidentToNodes removes every edge touching any given node id", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b"), makeNode("c")],
      edges: [makeEdge("e1", "a", "b"), makeEdge("e2", "b", "c"), makeEdge("e3", "a", "c")],
      selectedEdgeLayer: "L2",
    });
    useTopologyStore.getState().removeEdgesIncidentToNodes(["a"]);
    expect(useTopologyStore.getState().edges.map((e) => e.id)).toEqual(["e2"]);
  });

  it("removeEdgesIncidentToNodes is a no-op for an empty node list", () => {
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("a"), makeNode("b")],
      edges: [makeEdge("e1", "a", "b")],
      selectedEdgeLayer: "L2",
    });
    const before = useTopologyStore.getState();
    useTopologyStore.getState().removeEdgesIncidentToNodes([]);
    expect(useTopologyStore.getState()).toBe(before);
  });

  it("rejectProposalNodes drops proposal nodes and edges, keeping the rest", () => {
    const proposalNode = {
      ...makeNode("p"),
      data: { ...makeNode("p").data, isProposal: true },
    } as Node<DeviceNodeData>;
    const proposalEdge = {
      ...makeEdge("pe", "p", "p"),
      data: { layer: "L2", isProposal: true },
    } as Edge<LayerEdgeData>;
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("keep"), proposalNode],
      edges: [makeEdge("ke", "keep", "keep"), proposalEdge],
      selectedEdgeLayer: "L2",
    });

    useTopologyStore.getState().rejectProposalNodes();

    const state = useTopologyStore.getState();
    expect(state.nodes.map((n) => n.id)).toEqual(["keep"]);
    expect(state.edges.map((e) => e.id)).toEqual(["ke"]);
  });

  it("rejectProposalNodes takes a line a person drew to a proposed node off with it (issue #2228)", () => {
    const proposed = { ...makeNode("p"), data: { ...makeNode("p").data, isProposal: true } } as Node<DeviceNodeData>;
    useTopologyStore.getState().loadCanvas({
      nodes: [makeNode("keep"), proposed],
      edges: [makeEdge("ke", "keep", "keep"), makeEdge("to", "keep", "p"), makeEdge("from", "p", "keep")],
      selectedEdgeLayer: "L2",
    });
    useTopologyStore.getState().rejectProposalNodes();
    expect(useTopologyStore.getState().edges.map((e) => e.id)).toEqual(["ke"]);
  });

  describe("network element edge normalization (ADR 0012 Attachments)", () => {
    it("addEnrichedEdge leaves a device-first, element-target connection unchanged", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("dev"));
      useTopologyStore.getState().addDeviceNode(makeElementNode("elem"));
      useTopologyStore
        .getState()
        .addEnrichedEdge(
          { source: "dev", target: "elem", sourceHandle: null, targetHandle: null },
          { layer: "L2", source_port_name: "eth0" },
        );
      const edge = useTopologyStore.getState().edges[0];
      expect(edge.source).toBe("dev");
      expect(edge.target).toBe("elem");
      expect(edge.data?.source_port_name).toBe("eth0");
    });

    it("addEnrichedEdge normalizes an element-first connection so the device becomes source", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("dev"));
      useTopologyStore.getState().addDeviceNode(makeElementNode("elem"));
      // Drawn element-first (e.g. a drag started from the element's handle).
      useTopologyStore
        .getState()
        .addEnrichedEdge(
          { source: "elem", target: "dev", sourceHandle: "a", targetHandle: "b" },
          { layer: "L2", source_port_name: "eth1" },
        );
      const edge = useTopologyStore.getState().edges[0];
      expect(edge.source).toBe("dev");
      expect(edge.target).toBe("elem");
      // Handles swap along with the endpoints.
      expect(edge.sourceHandle).toBe("b");
      expect(edge.targetHandle).toBe("a");
      // The port name (device-side data) is untouched by the swap.
      expect(edge.data?.source_port_name).toBe("eth1");
    });

    it("addEnrichedEdges normalizes every item in a batch independently", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("dev1"));
      useTopologyStore.getState().addDeviceNode(makeNode("dev2"));
      useTopologyStore.getState().addDeviceNode(makeElementNode("elem"));
      useTopologyStore.getState().addEnrichedEdges([
        {
          connection: { source: "elem", target: "dev1", sourceHandle: null, targetHandle: null },
          data: { layer: "L2", source_port_name: "p1" },
        },
        {
          connection: { source: "dev2", target: "elem", sourceHandle: null, targetHandle: null },
          data: { layer: "L2", source_port_name: "p2" },
        },
      ]);
      const edges = useTopologyStore.getState().edges;
      expect(edges).toHaveLength(2);
      // Both land device-source, element-target, regardless of drawn direction.
      expect(edges.every((e) => e.source === "dev1" || e.source === "dev2")).toBe(true);
      expect(edges.every((e) => e.target === "elem")).toBe(true);
    });

    it("does not normalize when the target does not resolve to a node on the canvas", () => {
      // Review fix: the swap used to fire whenever source was an element and
      // target was NOT resolvably an element, which incorrectly included an
      // unresolved (missing) target. Both endpoints must resolve for the
      // swap to apply; an unresolved one passes through unchanged.
      useTopologyStore.getState().addDeviceNode(makeElementNode("elem"));
      useTopologyStore
        .getState()
        .addEnrichedEdge(
          { source: "elem", target: "missing-node", sourceHandle: null, targetHandle: null },
          { layer: "L2", source_port_name: "eth0" },
        );
      const edge = useTopologyStore.getState().edges[0];
      expect(edge.source).toBe("elem");
      expect(edge.target).toBe("missing-node");
    });

    it("does not normalize when the source does not resolve to a node on the canvas", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("dev"));
      useTopologyStore
        .getState()
        .addEnrichedEdge(
          { source: "missing-node", target: "dev", sourceHandle: null, targetHandle: null },
          { layer: "L2" },
        );
      const edge = useTopologyStore.getState().edges[0];
      expect(edge.source).toBe("missing-node");
      expect(edge.target).toBe("dev");
    });

    it("does not normalize a plain device-to-device connection", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("a"));
      useTopologyStore.getState().addDeviceNode(makeNode("b"));
      useTopologyStore
        .getState()
        .addEnrichedEdge({ source: "b", target: "a", sourceHandle: null, targetHandle: null }, { layer: "L1" });
      const edge = useTopologyStore.getState().edges[0];
      expect(edge.source).toBe("b");
      expect(edge.target).toBe("a");
    });

    it("setNetworkElementLabel updates only the targeted element node's label", () => {
      useTopologyStore.getState().addDeviceNode(makeElementNode("e1", "Original"));
      useTopologyStore.getState().addDeviceNode(makeElementNode("e2", "Other"));
      useTopologyStore.getState().setNetworkElementLabel("e1", "Renamed");
      const nodes = useTopologyStore.getState().nodes;
      expect((nodes.find((n) => n.id === "e1")?.data as NetworkElementNodeData).element.label).toBe(
        "Renamed",
      );
      expect((nodes.find((n) => n.id === "e2")?.data as NetworkElementNodeData).element.label).toBe(
        "Other",
      );
    });

    it("setNetworkElementLabel keeps every other stored value of the node, its data, and its element (issue #1784)", () => {
      const stored = {
        id: "e1",
        type: "networkElementNode",
        position: { x: 3, y: 4 },
        selected: true,
        data: {
          isProposal: false,
          extra: { kept: [1, 2] },
          element: { id: "elem-e1", element_type: "subnet", label: "Original", attrs: { cidr: "10.0.0.0/24" }, note: "n" },
        },
      } as unknown as Node<NetworkElementNodeData>;
      useTopologyStore.getState().addDeviceNode(stored);
      useTopologyStore.getState().setNetworkElementLabel("e1", "Renamed");
      expect(useTopologyStore.getState().nodes[0]).toEqual({
        ...stored,
        data: { ...stored.data, element: { ...stored.data.element, label: "Renamed" } },
      });
    });

    it.each([null, "text", 7, ["x"]])(
      "setNetworkElementLabel over a stored element of %j writes an element holding the label and keeps the rest of data (issue #1784)",
      (element) => {
        const stored = {
          id: "e1",
          type: "networkElementNode",
          position: { x: 0, y: 0 },
          data: { element, extra: "kept" },
        } as unknown as Node<NetworkElementNodeData>;
        useTopologyStore.getState().addDeviceNode(stored);
        useTopologyStore.getState().setNetworkElementLabel("e1", "Renamed");
        expect(useTopologyStore.getState().nodes[0].data).toEqual({ element: { label: "Renamed" }, extra: "kept" });
      },
    );

    it("setNetworkElementLabel is a no-op for a non-element node id", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("dev"));
      const before = useTopologyStore.getState().nodes;
      useTopologyStore.getState().setNetworkElementLabel("dev", "Should not apply");
      const after = useTopologyStore.getState().nodes;
      expect((after[0].data as DeviceNodeData).label).toBe(before[0].data.label);
    });
  });

  // ADR 0014 phase 2 (issue #34), E2.
  describe("setNodeL3Routes", () => {
    const route = (overrides: Partial<L3RouteIntent> = {}): L3RouteIntent => ({
      destination: "10.0.0.0/24",
      next_hop: null,
      interface: "eth0",
      virtual_router: null,
      ...overrides,
    });

    it("writes data.l3 on the targeted device node only", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("a"));
      useTopologyStore.getState().addDeviceNode(makeNode("b"));
      useTopologyStore.getState().setNodeL3Routes("a", [route()]);
      const nodes = useTopologyStore.getState().nodes;
      expect((nodes.find((n) => n.id === "a")?.data as DeviceNodeData).l3).toEqual({
        routes: [route()],
      });
      expect((nodes.find((n) => n.id === "b")?.data as DeviceNodeData).l3).toBeUndefined();
    });

    it("removes data.l3 entirely when passed an empty list, rather than storing {routes: []} (review fix F11: the store owns this rule)", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("a"));
      useTopologyStore.getState().setNodeL3Routes("a", [route()]);
      useTopologyStore.getState().setNodeL3Routes("a", []);
      const data = useTopologyStore.getState().nodes[0].data as DeviceNodeData;
      expect(data.l3).toBeUndefined();
      expect("l3" in data).toBe(false);
    });

    it("overwrites a previous routes array rather than merging", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("a"));
      useTopologyStore.getState().setNodeL3Routes("a", [route({ interface: "eth0" })]);
      useTopologyStore.getState().setNodeL3Routes("a", [route({ interface: "eth1" })]);
      const data = useTopologyStore.getState().nodes[0].data as DeviceNodeData;
      expect(data.l3?.routes).toEqual([route({ interface: "eth1" })]);
    });

    it("is a no-op for a non-device (network element) node id", () => {
      useTopologyStore.getState().addDeviceNode(makeElementNode("e1"));
      useTopologyStore.getState().setNodeL3Routes("e1", [route()]);
      const data = useTopologyStore.getState().nodes[0].data as NetworkElementNodeData;
      expect((data as unknown as DeviceNodeData).l3).toBeUndefined();
    });

    it("is a no-op for an id not on the canvas", () => {
      useTopologyStore.getState().addDeviceNode(makeNode("a"));
      const before = useTopologyStore.getState().nodes;
      useTopologyStore.getState().setNodeL3Routes("missing", [route()]);
      expect(useTopologyStore.getState().nodes).toEqual(before);
    });
  });
});

// Issue #1315: the canvas is cleared on the authenticated-to-signed-out edge
// (authStore.clearAuth, reached by the logout button and by a failed token
// refresh), and on nothing else the auth store does.
describe("topologyStore clears on sign-out (issue #1315)", () => {
  const seeded = () => useTopologyStore.getState().loadCanvas({ nodes: [makeNode("n1")], edges: [] });
  const nodeIds = () => useTopologyStore.getState().nodes.map((n) => n.id);

  it("clearAuth after a signed-in session empties the canvas", () => {
    useAuthStore.getState().setTokens("a1", "r1");
    seeded();
    useAuthStore.getState().clearAuth();
    expect(useTopologyStore.getState().nodes).toEqual([]);
    expect(useTopologyStore.getState().edges).toEqual([]);
  });

  it("a token refresh (setTokens while signed in) keeps the canvas", () => {
    useAuthStore.getState().setTokens("a1", "r1");
    seeded();
    useAuthStore.getState().setTokens("a2", "r2");
    expect(nodeIds()).toEqual(["n1"]);
    useAuthStore.getState().clearAuth();
  });

  it("setUser changes and a clearAuth while already signed out keep the canvas", () => {
    useAuthStore.getState().clearAuth();
    seeded();
    useAuthStore.getState().setUser(null);
    useAuthStore.getState().clearAuth();
    expect(nodeIds()).toEqual(["n1"]);
    useTopologyStore.getState().clearTopology();
  });
});
