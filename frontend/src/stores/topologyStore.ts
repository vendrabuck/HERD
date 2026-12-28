import { create } from "zustand";
import {
  addEdge,
  type Connection,
  type Edge,
  type EdgeChangeset,
  type Node,
  type NodeChangeset,
} from "@xyflow/react";
import type {
  CanvasData,
  CanvasNodeData,
  DeviceNodeData,
  LayerEdgeData,
  EdgeLayerType,
  L3RouteIntent,
  NetworkElementNodeData,
} from "@/types/topology.types";
import { genId } from "@/lib/id";
import { isDeviceNode, splitProposalItems } from "@/lib/canvasNodes";
import { canvasRecord } from "@/lib/canvasValues";
import { useAuthStore } from "@/stores/authStore";

// Shared by addEnrichedEdge and addEnrichedEdges (issue #517 review round 3
// item 9): every enriched edge, whether created one at a time or in a batch,
// gets its own generated id and goes through this exact same shape. Never
// addEdge, whose connectionExists dedupe guard silently refuses a second
// edge on identical source/target/handles.
function buildEnrichedEdge(connection: Connection, data: LayerEdgeData): Edge<LayerEdgeData> {
  return {
    id: genId(),
    source: connection.source,
    target: connection.target,
    sourceHandle: connection.sourceHandle ?? null,
    targetHandle: connection.targetHandle ?? null,
    type: "layerEdge",
    data,
  };
}

// ADR 0012 "Attachments": direction is normalized so the DEVICE is always
// `source` and the ELEMENT is always `target`. React Flow will happily hand
// back a connection drawn element-first (e.g. a drag started from the
// element's handle), so this swaps the endpoints (and their handles, and the
// layer data's port-name fields, which are device-side only) before
// buildEnrichedEdge ever mints the edge. A device-to-device or
// element-to-element connection (the latter refused upstream in
// TopologyEditorPage, but not re-validated here) passes through unchanged.
//
// The swap requires BOTH endpoints to resolve (review fix): an unresolved
// target previously still counted as "not an element" (targetIsElement
// defaulted to false via optional chaining), so a source-is-element
// connection with an unresolvable target got swapped anyway, turning a
// dangling id into the CONNECTION'S source. Passing an unresolved connection
// through unchanged instead leaves the ambiguity where it was, for the
// caller to reject or ignore rather than silently reinterpreting it.
//
// `getNode` replaces a prebuilt `Map<string, Node>` (issue review: two direct
// lookups per call is cheaper than materializing the whole node list into a
// fresh Map on every addEnrichedEdge/addEnrichedEdges call).
function normalizeElementDirection(
  connection: Connection,
  data: LayerEdgeData,
  getNode: (id: string) => Node<CanvasNodeData> | undefined,
): { connection: Connection; data: LayerEdgeData } {
  const sourceNode = getNode(connection.source);
  const targetNode = getNode(connection.target);
  if (!sourceNode || !targetNode) {
    return { connection, data };
  }
  const sourceIsElement = sourceNode.type === "networkElementNode";
  const targetIsElement = targetNode.type === "networkElementNode";
  if (!sourceIsElement || targetIsElement) {
    return { connection, data };
  }
  // Source is the element, target is the device: swap so the device becomes
  // source. source_port_name/id are device-side only; there is no
  // target-side port for an element, so nothing needs to move there.
  return {
    connection: {
      source: connection.target,
      target: connection.source,
      sourceHandle: connection.targetHandle ?? null,
      targetHandle: connection.sourceHandle ?? null,
    },
    data,
  };
}

interface TopologyState {
  nodes: Node<CanvasNodeData>[];
  edges: Edge<LayerEdgeData>[];
  selectedEdgeLayer: EdgeLayerType;

  // @xyflow/react 13 hands change handlers a changeset (NodeChangeset /
  // EdgeChangeset), not an array; the store applies it with the changeset's
  // own applyTo, which replaced the removed applyNodeChanges /
  // applyEdgeChanges exports.
  onNodesChange: (changes: NodeChangeset<Node<CanvasNodeData>>) => void;
  onEdgesChange: (changes: EdgeChangeset<Edge<LayerEdgeData>>) => void;
  onConnect: (connection: Connection) => void;
  addEnrichedEdge: (connection: Connection, data: LayerEdgeData) => void;
  addEnrichedEdges: (items: Array<{ connection: Connection; data: LayerEdgeData }>) => void;
  addDeviceNode: (node: Node<CanvasNodeData>) => void;
  // ADR 0012 "Attachments": in-place rename for a network element node's
  // editable label, mirroring setDynamicPlaceholderCount's shape.
  setNetworkElementLabel: (nodeId: string, label: string) => void;
  // Explicit node-delete safety net (issue #517 review item 3): removes every
  // store edge incident to any of the given node ids, independent of
  // whatever React Flow's own incident-edge computation does against the
  // (possibly bundled) render view.
  removeEdgesIncidentToNodes: (nodeIds: string[]) => void;
  // Single-edge removal (issue #517 review item 2): the bundled-edge popover's
  // per-member delete control removes just that one connection, distinct
  // from the bundle-level Delete which removes every member.
  removeEdge: (edgeId: string) => void;
  setDynamicPlaceholderCount: (nodeId: string, count: number) => void;
  // ADR 0014 phase 2 (issue #34): writes or removes a device node's routing
  // intent immutably, the same shape as setNetworkElementLabel /
  // setDynamicPlaceholderCount above. An empty `routes` array itself removes
  // `data.l3` entirely rather than storing `{routes: []}` (review fix F11:
  // the store, not its callers, owns this rule; matches the backend's R10
  // "empty intent is no intent" rule, so a canvas that never had any routes
  // touched looks identical to one that had its last route removed). A node
  // change on either branch always produces a new `data` object, which is
  // what the fork autosave's `canvasSignature` (a JSON content signature built
  // over each node's `data`, not a reference/identity comparison) picks up,
  // so this marks the canvas dirty the same way every other node/edge edit
  // does with no separate dirty flag needed.
  setNodeL3Routes: (nodeId: string, routes: L3RouteIntent[]) => void;
  setSelectedEdgeLayer: (layer: EdgeLayerType) => void;
  // One write path (issue #517 review round 3 item 12.5): the previous
  // singular updateEdgePathStatus (one store commit per changed edge) was
  // deleted once every caller moved to the batched variant below, so there
  // is exactly one way to write path status, not two that could drift.
  updateEdgePathStatuses: (
    updates: Map<string, { pathValid: boolean | null; hopCount?: number }>,
  ) => void;
  clearTopology: () => void;
  loadCanvas: (data: CanvasData) => void;
  // Turns the proposal's ghosts into ordinary nodes and lines. The nodes named
  // in `leftOut` are removed with their lines instead (issue #2169).
  acceptProposalNodes: (leftOut?: ReadonlySet<string>) => void;
  // Removes the proposal's ghosts, and every line on one (issue #2228).
  rejectProposalNodes: () => void;
}

export const useTopologyStore = create<TopologyState>()((set) => ({
  nodes: [],
  edges: [],
  selectedEdgeLayer: "L2",

  onNodesChange: (changes) => set((state) => ({ nodes: changes.applyTo(state.nodes) })),

  onEdgesChange: (changes) => set((state) => ({ edges: changes.applyTo(state.edges) })),

  onConnect: (connection) =>
    set((state) => ({
      edges: addEdge(
        {
          ...connection,
          type: "layerEdge",
          data: { layer: state.selectedEdgeLayer },
        },
        state.edges
      ) as Edge<LayerEdgeData>[],
    })),

  // addEnrichedEdge is a one-item wrapper over the same append path as
  // addEnrichedEdges (issue #517 review round 3 item 9), not addEdge: addEdge
  // carries a connectionExists dedupe guard (same source/target/handles
  // refuses a second edge), which silently dropped a second AI-proposed edge
  // between the same role pair. Every edge creation now shares one id
  // generator (genId) and one append path, with no dedupe anywhere.
  addEnrichedEdge: (connection, data) =>
    set((state) => {
      const getNode = (id: string) => state.nodes.find((n) => n.id === id);
      const normalized = normalizeElementDirection(connection, data, getNode);
      return {
        edges: [...state.edges, buildEnrichedEdge(normalized.connection, normalized.data)],
      };
    }),

  // Bulk, single-commit add for the wiring dialog and the element attach
  // dialog: every confirmed line becomes its own edge object with its own
  // generated id (never a shared or derived id), exactly like addEnrichedEdge
  // produces for one edge today. Each item is normalized independently so a
  // mixed batch (unlikely today, since one dialog session targets one
  // counterpart) still comes out device-source/element-target throughout.
  addEnrichedEdges: (items) =>
    set((state) => {
      const getNode = (id: string) => state.nodes.find((n) => n.id === id);
      const built = items.map(({ connection, data }) => {
        const normalized = normalizeElementDirection(connection, data, getNode);
        return buildEnrichedEdge(normalized.connection, normalized.data);
      });
      return { edges: [...state.edges, ...built] };
    }),

  addDeviceNode: (node) =>
    set((state) => ({ nodes: [...state.nodes, node] })),

  setNetworkElementLabel: (nodeId, label) =>
    set((state) => ({
      nodes: state.nodes.map((n) => {
        if (n.id !== nodeId || n.type !== "networkElementNode") return n;
        // Issue #1784: a stored `data` or `element` that is not an object
        // reads as an empty one, so a rename of such an element writes an
        // element holding the new label instead of failing.
        const data = canvasRecord(n.data);
        return {
          ...n,
          data: { ...data, element: { ...canvasRecord(data.element), label } } as NetworkElementNodeData,
        };
      }),
    })),

  removeEdgesIncidentToNodes: (nodeIds) =>
    set((state) => {
      if (nodeIds.length === 0) return state;
      const idSet = new Set(nodeIds);
      return {
        edges: state.edges.filter((e) => !idSet.has(e.source) && !idSet.has(e.target)),
      };
    }),

  removeEdge: (edgeId) =>
    set((state) => ({ edges: state.edges.filter((e) => e.id !== edgeId) })),

  setDynamicPlaceholderCount: (nodeId, count) =>
    set((state) => ({
      nodes: state.nodes.map((n) =>
        n.id === nodeId && n.type === "dynamicPlaceholderNode"
          ? { ...n, data: { ...n.data, count } }
          : n
      ),
    })),

  setNodeL3Routes: (nodeId, routes) =>
    set((state) => ({
      nodes: state.nodes.map((n) => {
        if (n.id !== nodeId || !isDeviceNode(n)) return n;
        const data = n.data as DeviceNodeData;
        if (routes.length === 0) {
          const { l3: _l3, ...rest } = data;
          return { ...n, data: rest };
        }
        return { ...n, data: { ...data, l3: { routes } } };
      }),
    })),

  setSelectedEdgeLayer: (layer) => set({ selectedEdgeLayer: layer }),

  updateEdgePathStatuses: (updates) =>
    set((state) => {
      if (updates.size === 0) return state;
      return {
        edges: state.edges.map((e) => {
          const update = updates.get(e.id);
          if (!update) return e;
          return { ...e, data: { ...e.data!, pathValid: update.pathValid, pathHopCount: update.hopCount } };
        }) as Edge<LayerEdgeData>[],
      };
    }),

  clearTopology: () => set({ nodes: [], edges: [], selectedEdgeLayer: "L2" }),

  loadCanvas: (data) =>
    set({
      nodes: data.nodes ?? [],
      edges: data.edges ?? [],
      selectedEdgeLayer: data.selectedEdgeLayer ?? "L2",
    }),

  acceptProposalNodes: (leftOut = new Set()) =>
    set((state) => ({
      nodes: state.nodes
        .filter((n) => !leftOut.has(n.id))
        .map((n) =>
          n.data?.isProposal
            ? { ...n, data: { ...n.data, isProposal: false } }
            : n
        ),
      edges: state.edges
        .filter((e) => !leftOut.has(e.source) && !leftOut.has(e.target))
        .map((e) =>
          e.data?.isProposal
            ? { ...e, data: { ...e.data, isProposal: false } }
            : e
        ),
    })),

  rejectProposalNodes: () =>
    set((state) => {
      const { nodes, edges } = splitProposalItems(state);
      return { nodes, edges };
    }),
}));

// Issue #1315: a canvas never outlives the session that loaded it. Any path
// that signs the user out (the logout button, a failed token refresh) ends in
// authStore.clearAuth, which flips isAuthenticated off; the canvas is cleared
// on that edge, so the next user never starts from the previous user's
// canvas. A token refresh keeps isAuthenticated true and clears nothing.
useAuthStore.subscribe((state, prev) => {
  if (prev.isAuthenticated && !state.isAuthenticated) {
    useTopologyStore.getState().clearTopology();
  }
});
