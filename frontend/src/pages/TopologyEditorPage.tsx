import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { flushSync } from "react-dom";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";
import {
  ReactFlow,
  ReactFlowProvider,
  Background,
  Controls,
  MiniMap,
  ConnectionMode,
  EdgeChangeset,
  useReactFlow,
  type Connection,
  type Edge,
  type EdgeChange,
  type Node,
  type NodeChangeset,
  type OnConnect,
  type XYPosition,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { isAxiosError } from "axios";
import { LoadError } from "@/components/ui/LoadError";
import { NOT_STARTED_TEXT, NO_AS_BUILT_RECORD_TEXT, forkLoadFailure } from "@/lib/forkLoad";
import toast from "react-hot-toast";

import { onlineManager, useQueryClient } from "@tanstack/react-query";
import {
  fetchTopology,
  fetchVersion,
  useCloneTopology,
  useTopology,
  useUpdateTopology,
  useRestoreVersion,
  validateTopology,
} from "@/api/topologies";
import {
  readReservationAgain,
  readReservationDeviceIds,
  useReservation,
  useUpdateReservation,
  trackForkWrite,
  useReservationForkToEdit,
  useSaveReservationFork,
  forkConflictDetail,
  forkDeviceNotMemberDetail,
  forkL3ConfigUnavailableDetail,
  forkWriteMayBeStored,
  forkL3IntentInvalidDetail,
  forkL3IntentMalformedDetail,
} from "@/api/reservations";
import {
  detailText,
  errorDetail,
  responseDetail,
  responseStatus,
  listedBlockers,
  restoreBlockedDetail,
  topologyChangedDetail,
} from "@/lib/errors";
import { toastReservationSaveFailure } from "@/lib/windowConflictToast";
import {
  COMMITTED_CANVAS_UNREAD_TEXT,
  COMMIT_MAY_BE_STORED_TEXT,
  COMMIT_MAY_BE_STORED_TOAST_ID,
  COMMIT_WITHOUT_NEW_DEVICES_TEXT,
  NO_DEVICE_COMMIT_TEXT,
  OFFLINE_COMMIT_TEXT,
  OFFLINE_COMMIT_TOAST_ID,
  RESERVATION_UNREAD_COMMIT_TEXT,
  dismissDeviceSetAfterSave,
  knownUnchanged,
  toastDeviceSetAfterSave,
} from "@/lib/deviceSetAfterSave";
import { toastErrorUntilDismissed } from "@/lib/toastUntilDismissed";
import {
  RELOAD_FAILED_FALLBACK,
  restoreAnswerLostText,
  restoreNotTakenText,
  SAVE_REFUSED_AFTER_LANDING_TEXT,
  sameJson,
} from "@/lib/topologySaveConflict";
import { versionOnScreenText } from "@/lib/versionOnScreen";
import { useForkVersionPreview } from "@/hooks/useForkVersionPreview";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import { HELD_CONTROL_CLASS, holdControl } from "@/hooks/useReadAfterAction";
import { useOwnerDeviceAccess } from "@/hooks/useOwnerDeviceAccess";
import { ownerCannotSeeProposedText, ownerCannotSeeText } from "@/lib/ownerDeviceAccess";
import { usePathfindPairs, type DevicePair } from "@/api/connections";
import { useAIStatus } from "@/api/ai";
import { hydrateAndLoadCanvas } from "@/lib/canvasHydration";
import {
  isDynamicPlaceholder,
  isNetworkElement,
  isDeviceNode,
  canvasDeviceIds,
  collectCanvasDeviceIds,
  holdsProposedDevice,
  canvasHasL3Intent,
  canvasNodeLabel,
} from "@/lib/canvasNodes";
import { persistableCanvasOf, previewCanvasOf, stripTransientEdgeFields } from "@/lib/canvasPersist";
import { dismissLeftOutProposal, toastLeftOutProposal } from "@/lib/leftOutProposal";
import {
  connectionRefusal,
  connectSelectedState,
  facingHandles,
  multiSelectionKey,
  nodeAccessibleName,
  nodeDisplayName,
  nodeKeyboardHelp,
  NODE_KEYBOARD_HELP_READ_ONLY,
} from "@/lib/canvasConnect";
import { UNKNOWN_DEVICE_LABEL, UNNAMED_DEVICE_LABEL, canvasRecord, canvasText, isFiniteNumber } from "@/lib/canvasValues";
import { NOMINAL_NODE_SIZE, findFreeCanvasPosition } from "@/lib/canvasPlacement";
import { revealAfterAdd } from "@/lib/canvasReveal";
import { viewChangesOnly } from "@/lib/canvasViewChanges";
import type { CanvasAddRequest } from "@/lib/canvasAdd";
import {
  isBlockingRouteProblem,
  resolveRouteProblems,
  routeProblemLabel,
  routingSentence,
  selectRoutingPanelNode,
  type ResolvedRouteProblem,
} from "@/lib/l3";
import { bookingDiffers, isReservableAsSaved } from "@/lib/bookedCanvas";
import { canvasHasUnsavedEdits } from "@/lib/forkDiff";
import {
  SAVED_TOPOLOGY_UNREAD_TEXT,
  cloneNameOf,
  clonedToReserveText,
  clonedWithoutCanvasText,
} from "@/lib/reserveQuestion";
import { useUnsavedChangesGuard } from "@/hooks/useUnsavedChangesGuard";
import { UnsavedChangesDialog } from "@/components/ui/UnsavedChangesDialog";
import { UNSAVED_TOPOLOGY_TEXT } from "@/lib/unsavedChanges";
import {
  EMPTY_SERVER_EDGE_PROBLEMS,
  applySkippedConstrainedEdges,
  serverEdgeProblemsFrom,
  stripServerEdgeProblem,
  withServerEdgeProblems,
  type ServerEdgeProblems,
} from "@/lib/edgeProblems";
import { useTopologyStore } from "@/stores/topologyStore";
import { useAuthStore } from "@/stores/authStore";
import { NOT_OWNER_COMMIT_TEXT, reservationReadAs } from "@/lib/reservationStatus";
import { isAdminRole } from "@/lib/roles";
import { aiUnavailableReason } from "@/lib/aiUnavailable";
import { useCanvasDevicesHeld } from "@/hooks/useCanvasDevicesHeld";
import { useForkAutosave } from "@/hooks/useForkAutosave";
import { EquipmentBrowser } from "@/components/equipment-browser/EquipmentBrowser";
import { FloatingPanel } from "@/components/ui/FloatingPanel";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { CreateReservationModal } from "@/components/reservations/CreateReservationModal";
import { WiringDialog, type SessionConnection } from "@/components/topology-editor/WiringDialog";
import {
  ElementAttachDialog,
  type ElementAttachSelection,
} from "@/components/topology-editor/ElementAttachDialog";
import { QuickConnectPopover } from "@/components/topology-editor/QuickConnectPopover";
import { AIDialog } from "@/components/topology-editor/AIDialog";
import { AICommitDialog } from "@/components/topology-editor/AICommitDialog";
import { AIProposalBar } from "@/components/topology-editor/AIProposalBar";
import {
  LiveEditBar,
  type LiveEditReservationStatus,
} from "@/components/topology-editor/LiveEditBar";
import { AsBuiltBar } from "@/components/topology-editor/AsBuiltBar";
import { ForkSaveResultToast } from "@/components/topology-editor/ForkSaveResultToast";
import { forkSaveDeviceLabels } from "@/lib/forkSaveResult";
import { TemplateSavedToast } from "@/components/topology-editor/TemplateSavedToast";
import { TEMPLATE_SAVED_TOAST_MS } from "@/lib/topologyTemplateLinks";
import { ForkConflictDialog } from "@/components/topology-editor/ForkConflictDialog";
import { ForkHistoryPanel } from "@/components/topology-editor/ForkHistoryPanel";
import { ForkVersionPreviewBar } from "@/components/topology-editor/ForkVersionPreviewBar";
import { HistoryPanel } from "@/components/topology-editor/HistoryPanel";
import { VersionDiffDialog } from "@/components/topology-editor/VersionDiffDialog";
import {
  RestoreConfirmDialog,
  type BlockingReservation,
} from "@/components/topology-editor/RestoreConfirmDialog";
import { TopologyChangedDialog } from "@/components/topology-editor/TopologyChangedDialog";
import { ReserveQuestionDialog } from "@/components/topology-editor/ReserveQuestionDialog";
import { RoutingPanel } from "@/components/topology-editor/RoutingPanel";
import { Modal } from "@/components/ui/Modal";
import { useCreateTemplateFromTopology } from "@/api/topologyTemplates";
import apiClient from "@/api/client";
import {
  CANVAS_EDGE_TYPES,
  CANVAS_NODE_TYPES,
  drawableEdge,
  drawableNode,
} from "@/components/topology-editor/canvasTypes";
import {
  groupEdgesForRender,
  isAnnotationEdge,
  type RenderEdge,
} from "@/components/topology-editor/edges/groupEdgesForRender";
import { V12_FIT_VIEW_OPTIONS } from "@/lib/reactFlowDefaults";
import { LAYER_OPTIONS } from "@/components/topology-editor/edges/layerStyles";
import { resolveEdgeStroke } from "@/components/topology-editor/edges/edgeStatus";
import { genId } from "@/lib/id";
import { forTheAccountSignedIn } from "@/lib/signedInAccount";
import { ownValue } from "@/lib/ownValue";
import { BREAK_ANYWHERE_CLASS, containedText, isolated } from "@/lib/operatorText";
import { toastSuccessWithAction } from "@/lib/toastUntilDismissed";
import {
  OPEN_RESERVATION_LABEL,
  RESERVATION_CREATED_TEXT,
  RESERVATION_CREATED_TOAST_ID,
  RESERVATIONS_PATH,
  openReservationState,
} from "@/lib/openReservation";
import type { Device, TopologyType } from "@/types/device.types";
import type { AIGenerateResponse } from "@/types/ai.types";
import type {
  ForkCanvasDraftResult,
  ForkConflictDetail,
  ForkSaveResult,
} from "@/types/reservation.types";
import type {
  CanvasData,
  CanvasNodeData,
  DeviceNodeData,
  DynamicPlaceholderNodeData,
  EdgeLayerType,
  LayerEdgeData,
  NetworkElementNodeData,
  NetworkElementType,
  TopologyDetail,
  TopologyVersion,
  TopologyVersionDetail,
} from "@/types/topology.types";

interface PendingConnection {
  connection: Connection;
  sourceDeviceId: string;
  sourceDeviceName: string;
  sourceTopologyType: TopologyType;
  targetDeviceId: string;
  targetDeviceName: string;
  targetTopologyType: TopologyType;
  // Which surface is currently showing for this pending connection (issue
  // #517 review round 3 item 12.4). Replaces a separate popoverEscalated
  // boolean plus its own four reset call sites: since this lives ON the
  // pending connection itself, clearing pendingConnection to null (every
  // confirm/cancel path already does that) resets it for free, with nothing
  // extra to remember to reset.
  surface: "quick" | "dialog";
}

// ADR 0012 "Editing surface": a device-to-element line opens ElementAttachDialog
// instead of either wiring surface above. Kept as its own state (not folded
// into PendingConnection) since the shapes genuinely differ: one element id/
// label/type on one side instead of a second device.
interface PendingElementAttach {
  connection: Connection;
  deviceId: string;
  deviceName: string;
  deviceTopologyType: TopologyType;
  elementNodeId: string;
  elementId: string;
  elementLabel: string;
  // The stored element_type, any value (issue #1784); the dialog draws it
  // through ElementTypeIcon.
  elementType: unknown;
}

// Issue #1323: React Flow's multi-selection key, passed explicitly so the key
// the node help text names (nodeKeyboardHelp) is the key React Flow listens
// for. The help replaces React Flow's own node description, which says
// nothing about selecting a second node. React Flow 13 shows its
// `keyboardDisabled` string while keyboard support is ON (its two strings are
// swapped), so both keys carry the same text.
// A read-only canvas selects, moves, and deletes nothing, so its nodes carry
// a help text that promises none of those keys.
const MULTI_SELECTION_KEY = multiSelectionKey();
const NODE_ARIA_LABEL_CONFIG = {
  "node.a11yDescription.default": nodeKeyboardHelp(MULTI_SELECTION_KEY),
  "node.a11yDescription.keyboardDisabled": nodeKeyboardHelp(MULTI_SELECTION_KEY),
};
const NODE_ARIA_LABEL_CONFIG_READ_ONLY = {
  "node.a11yDescription.default": NODE_KEYBOARD_HELP_READ_ONLY,
  "node.a11yDescription.keyboardDisabled": NODE_KEYBOARD_HELP_READ_ONLY,
};

// Issue #1323: an "Add to canvas" request for a dynamic template that already
// has a placeholder. A drop of one stays silent, as it always was.
const DUPLICATE_PLACEHOLDER_MESSAGE =
  "This template already has a placeholder: change its instance count instead";

// What holds the live canvas read-only for as long as it lasts: a fork restore
// (TOPO-UIFORK-6, TOPO-UIFORK-15) or a Commit (TOPO-UIFORK-18). An AI proposal could
// then be neither placed on it nor decided on, and no control may change it.
type CanvasHold = "restore" | "Commit";
const heldControlText = (hold: CanvasHold) =>
  `Not available while the canvas is read-only for a ${hold}.`;
const proposalWhileHeldText = (hold: CanvasHold) =>
  `The AI proposal was not added, because the canvas is read-only for a ${hold}. Generate it again once the canvas is editable.`;
const HELD_REASON_ID = "canvas-held-reason";

const LAYER_DESCRIPTIONS: Record<EdgeLayerType, string> = {
  L1: "Physical / fiber",
  L2: "Ethernet / VLAN",
  L3: "IP routing",
};

// What a Restore put on screen (TOPO-UI-11): its canvas, nothing because a
// View or Exit preview came first, or nothing because it stored no canvas.
type RestoreLanding = "landed" | "superseded" | "no-canvas";

// Issue #1659: the toast says what is on screen.
function toastRestoreLanding(landing: RestoreLanding, versionNumber: number): void {
  if (landing === "landed") {
    toast.success(`Restored v${versionNumber}`);
  } else if (landing === "superseded") {
    // Names the click, not a canvas: a View whose version fetch then failed
    // drops the landing too, and opens nothing.
    toast(
      `Restored v${versionNumber}, but View or Exit preview was clicked before its canvas loaded; the canvas on screen is not the restored one`,
    );
  } else {
    toast(`Restored v${versionNumber}, which has no canvas; the canvas on screen was not changed`);
  }
}

/**
 * The reservation's purpose after a header chip's words, as " (<purpose>)",
 * the purpose operator text in its own <bdi> (issue #1854). A reservation
 * with no purpose (null or empty) adds nothing, not an empty "()".
 */
function ChipPurpose({ purpose }: { purpose: string | null | undefined }) {
  if (typeof purpose !== "string" || purpose === "") return null;
  return (
    <>
      {" "}(<bdi className={BREAK_ANYWHERE_CLASS}>{containedText(purpose)}</bdi>)
    </>
  );
}

// A line drawn red, which disables Reserve and Commit.
function isInvalidLine(edge: Edge<LayerEdgeData>): boolean {
  return !isAnnotationEdge(edge.data) && resolveEdgeStroke(edge.data).isInvalid;
}

function TopologyEditorInner() {
  const { id } = useParams<{ id: string }>();
  const navigate = useNavigate();
  const [searchParams] = useSearchParams();
  const { screenToFlowPosition, fitView, setCenter, getViewport } = useReactFlow();
  // Whether the user has zoomed or panned the canvas on purpose since the
  // editor opened (lib/canvasReveal.ts): a wheel, pinch, drag, or double click
  // on the pane, or the Controls' zoom buttons. A fit, the editor's or the
  // Fit View button's, is not one: a move React Flow makes itself reaches
  // onMoveEnd with no event.
  const viewChosenRef = useRef(false);
  const { data: topology, isLoading, isError, error: topologyError } = useTopology(id);
  const updateTopology = useUpdateTopology();
  const cloneTopology = useCloneTopology();
  const queryClient = useQueryClient();

  // Reservation-bound ("live edit") mode: entered via
  // /topology/:id?reservationId=... from a reservation's detail modal. In this
  // mode the canvas is the reservation's editable fork (ADR 0006 Decision 6), NOT
  // the parent topology: edits autosave as loose fork drafts, committing saves a
  // fork version (never touching the parent's TopologyVersion history), and the
  // device-set PATCH still drives incremental provisioning.
  const reservationId = searchParams.get("reservationId");
  // Read by id (issue #1319), never found by scanning a page of the owner's
  // list: a reservation past that page left this null, and Commit then
  // computed the device-set union from an empty set. Null while the read is
  // in flight or after it failed with nothing cached; Commit refuses in both
  // cases (handleCommitToReservation, LiveEditBar). A cached copy counts as
  // loaded even when a later background refetch failed: Commit unions with
  // that set, and the server still refuses a reservation that left ACTIVE.
  // An admin or superadmin reads it through the admin lookup, which answers them
  // whoever owns the reservation, so they commit and restore from this editor as
  // the owner does (issue #2164, `reservationReadAs`); anyone else reads it by id,
  // which answers only the owner.
  const editorUser = useAuthStore((s) => s.user);
  const { data: reservationData, error: reservationError } = useReservation(reservationId, {
    readMode: reservationReadAs(editorUser) ?? undefined,
  });
  const liveReservation = reservationData ?? null;
  const reservationStatus: LiveEditReservationStatus = liveReservation
    ? "loaded"
    : !reservationError
      ? "loading"
      : isAxiosError(reservationError) && reservationError.response?.status === 404
        ? "not-owner"
        : "failed";
  const isLiveEdit = !!reservationId;
  // Issue #2169: the devices an admin's draft and Commit would be refused for,
  // because this reservation's owner cannot see them (RES-FORK-4, RES-PATCH-7).
  // Nothing is asked outside live edit, where there is no reservation.
  const ownerAccess = useOwnerDeviceAccess(liveReservation);
  // The devices this reservation holds, read before one of its stored canvases goes on
  // screen for editing (issue #2228): a device the canvas marks as proposed opens as an
  // ordinary one when it is booked, and is left out when it is not, so a guess here would
  // be saved. A canvas with no such device opens the same either way and asks nothing.
  const readHeldDeviceIds = useCallback(
    async (canvas: CanvasData | null | undefined): Promise<readonly string[]> =>
      reservationId && holdsProposedDevice(canvas)
        ? readReservationDeviceIds(queryClient, reservationId, reservationReadAs(editorUser) ?? undefined)
        : [],
    [reservationId, queryClient, editorUser],
  );
  // That read failed for the fork's canvas, which is then not opened at all.
  const [heldReadFailure, setHeldReadFailure] = useState<{ error: unknown } | null>(null);
  const updateReservation = useUpdateReservation();
  // Read by this mount: `fork` is undefined until that read has answered, and stays so
  // when it fails, whatever an earlier visit read (TOPO-UIFORK-16).
  const {
    data: fork,
    error: forkError,
    refetch: refetchFork,
    isFetching: forkFetching,
  } = useReservationForkToEdit(isLiveEdit ? reservationId : null);
  const saveFork = useSaveReservationFork();
  const [isCommitting, setIsCommitting] = useState(false);
  const [forkLoaded, setForkLoaded] = useState(false);
  const [saveConflict, setSaveConflict] = useState<ForkConflictDetail | null>(null);

  // ADR 0014 phase 2 (issue #34), E5: the last L3 routing-intent validation
  // result, from whichever of three sources ran most recently: a plain
  // topology save's proactive `validateTopology` call, a fork save's 409
  // `l3_intent_invalid` refusal, or a reservation create's 422
  // `topology_routing_intent_invalid` refusal. Review fix F4: each raw
  // `InvalidRoute` is RESOLVED (route id to route VALUE) against the exact
  // canvas that produced it at the moment it arrives, via
  // `resolveRouteProblems`, rather than kept as a bare index that a later
  // Remove could silently misattribute. One flat list feeds both the
  // per-node red badge (E4, blocking entries only, review fix F1) and the
  // Routing panel's per-row reason lines (all entries, including the
  // informational l3_duplicate_route ones). Cleared on every wholesale
  // canvas swap (initial load, topology/reservation id change, parent-
  // topology preview/exit/restore, fork-history preview/diff/restore) and on
  // commit success (round-2 review G2, issue #34: this state used to survive
  // a canvas swap, so a stale red badge from one canvas could paint onto an
  // unrelated one, e.g. a fork-history preview of an older version reusing
  // the same node id), never left stale for an unrelated canvas.
  const [routeProblems, setRouteProblems] = useState<ResolvedRouteProblem[]>([]);

  // Issue #1066: the fork's last draft check, canvas edge id to cabling's
  // InvalidEdge reason, from the newest loose canvas PUT's `invalid_edges`
  // (the autosave's onDraftValidated) and refreshed for `no_port_path` by a
  // fork save's `constrained_edges_skipped`. It catches what the client
  // checks cannot: a line on two cabled ports no cable joins to each other.
  // Overlaid onto the render-only edge view (renderEdges), so such a line
  // paints red with the reason until a later PUT says otherwise. Cleared at
  // every wholesale canvas swap alongside routeProblems, for the same reason:
  // an edge id from one canvas must never paint red on another. Not part of
  // the commit gate (invalidEdges reads the store): the save itself still
  // answers 200 for such a line and wires the rest (issue #1007). Known
  // limit: opening the editor sends no PUT (the loaded canvas is the
  // autosave baseline), so a line the draft already held is marked only
  // after the first edit's PUT.
  const [serverEdgeProblems, setServerEdgeProblems] = useState<ServerEdgeProblems>(
    EMPTY_SERVER_EDGE_PROBLEMS,
  );

  // An ARCHIVED fork is the frozen as-built record of an ended reservation: the
  // canvas renders read-only. This is the authoritative signal (the fork is
  // archived by the teardown paths), so mutations key off it directly. Kept
  // separate from the broader isReadOnly below (which ALSO locks during a
  // fork-history preview/diff) since the "As-built (read-only)" banner must
  // stay specific to an actually-archived fork, not a temporary history view
  // of an otherwise-editable one.
  const isArchivedFork = isLiveEdit && fork?.status === "ARCHIVED";

  const {
    nodes,
    edges,
    onNodesChange,
    onEdgesChange,
    addEnrichedEdge,
    addEnrichedEdges,
    addDeviceNode,
    removeEdgesIncidentToNodes,
    selectedEdgeLayer,
    setSelectedEdgeLayer,
    updateEdgePathStatuses,
    clearTopology,
    loadCanvas,
    acceptProposalNodes,
    rejectProposalNodes,
  } = useTopologyStore();

  // Round-2 review G2 (issue #34): every wholesale canvas swap that is NOT
  // an ordinary edit must also clear the stale L3 validation result above,
  // or a red badge/reason line from one canvas can paint onto a completely
  // different one it was never computed against (a fork-history preview of
  // an older version reusing the same node id is the concrete failure
  // case). Wrapping the store's `loadCanvas` here, rather than clearing
  // inside the store (routeProblems is page-local UI state, not canvas
  // data) or inside useForkVersionPreview (a generic history-view hook with
  // no reason to know about L3 validation), gives every canvas-replacing
  // call site (the initial load effect below, parent-topology preview/exit/
  // restore, and fork-history preview/diff/restore via the hook's own
  // `loadCanvas` param) the clear for free just by using this instead of
  // the raw setter.
  //
  // Issue #1315: the canvas store is global and outlives this editor (the
  // wrapper below remounts it per topology and reservation). The request
  // token is bumped when the initial load starts and when this editor
  // unmounts; ownedTokenRef is the token the initial load landed with. While
  // the two match, this editor owns the store, and every later wholesale write
  // (parent preview, exit, restore, fork-history preview, diff, exit, restore)
  // goes through the check below, so a write that resolves after the editor
  // unmounted never reaches the next one.
  const canvasLoadRequestRef = useRef(0);
  const ownedTokenRef = useRef<number | null>(null);
  const ownsCanvas = useCallback(
    () => ownedTokenRef.current !== null && ownedTokenRef.current === canvasLoadRequestRef.current,
    [],
  );
  const loadCanvasAndClearRouteProblems = useCallback(
    (canvas: CanvasData) => {
      if (!ownsCanvas()) return;
      setRouteProblems([]);
      // Issue #1066: the server's edge verdicts belong to the replaced canvas.
      setServerEdgeProblems(EMPTY_SERVER_EDGE_PROBLEMS);
      loadCanvas(canvas);
    },
    [loadCanvas, ownsCanvas],
  );

  // Placeholders are excluded from every persistence path (parent topology
  // save, fork save, fork autosave): they are not devices or wiring, only a
  // reserve-time planning aid. Edges touching one are refused at draw time;
  // the edge filter here is belt and braces.
  // Stripping is memoized separately, keyed on [edges] alone (issue #517
  // review round 3 item 12.6): it does not depend on nodes or
  // selectedEdgeLayer at all, so recomputing it whenever THOSE change (as a
  // single combined memo below would) is wasted work.
  const strippedEdges = useMemo(() => edges.map(stripTransientEdgeFields), [edges]);

  // The canvas on screen as a save would send it. It is the person's own only while no
  // version or diff is on screen: `persistableCanvas` below is the one to send. Computed
  // early (ahead of the read-only/render wiring below) because useForkVersionPreview
  // needs it as the "current draft" side of a diff.
  const screenCanvas = useMemo<CanvasData>(
    () => persistableCanvasOf(nodes, strippedEdges, selectedEdgeLayer),
    [nodes, strippedEdges, selectedEdgeLayer],
  );

  // A plain topology's version preview: the version on screen, and the canvas Exit
  // puts back. Set and cleared together, in one render with the canvas itself.
  const [previewVersion, setPreviewVersion] = useState<TopologyVersion | null>(null);
  const [preservedBeforePreview, setPreservedBeforePreview] = useState<CanvasData | null>(null);
  const keptCanvas = previewVersion !== null ? preservedBeforePreview : null;
  const keptPersistableCanvas = useMemo<CanvasData | null>(
    () =>
      keptCanvas &&
      persistableCanvasOf(
        keptCanvas.nodes,
        keptCanvas.edges.map(stripTransientEdgeFields),
        keptCanvas.selectedEdgeLayer,
      ),
    [keptCanvas],
  );

  // The canvas on screen, a proposal's ghosts included: what a fork history view
  // puts back on exit.
  const liveCanvas = useMemo<CanvasData>(
    () => ({ nodes, edges, selectedEdgeLayer }),
    [nodes, edges, selectedEdgeLayer],
  );

  // Indirection for autosave.flush (issue #622 review): useForkVersionPreview
  // needs a flush callback to call before it hijacks the canvas store, but
  // useForkAutosave's own `enabled` depends on forkPreview's restore state
  // (`isHeldByRestore` below): autosave can only be constructed AFTER
  // forkPreview. A ref breaks the cycle: forkPreview gets a stable wrapper
  // now, autosave is constructed later, and an effect keeps the ref pointed
  // at the current flush.
  const flushAutosaveRef = useRef<() => Promise<void>>(() => Promise.resolve());
  const flushAutosave = useCallback(() => flushAutosaveRef.current(), []);
  const forgetDraftBaselineRef = useRef<() => void>(() => {});
  // Which booked devices a Commit takes off the reservation (TOPO-UIFORK-17).
  const canvasDevicesHeld = useCanvasDevicesHeld(reservationId);
  // The saved version the canvas on screen was edited from, which each draft names
  // (TOPO-UIFORK-17); 0 for none, and until it is known.
  const [draftOfVersion, setDraftOfVersion] = useState(0);
  const handleDraftReplaced = useCallback(
    (restored: Node<CanvasNodeData>[]) => {
      canvasDevicesHeld.restored(restored);
      forgetDraftBaselineRef.current();
    },
    [canvasDevicesHeld],
  );

  // Fork version preview/diff/restore state (issue #622, ADR 0006 addendum).
  // Inert outside live-edit mode (reservationId null keeps every query
  // disabled). Owns the temporary canvas-store swap for Preview/Diff so this
  // page only wires its result to the ReactFlow props and ForkHistoryPanel.
  const forkPreview = useForkVersionPreview({
    reservationId: isLiveEdit ? reservationId : null,
    currentCanvas: screenCanvas,
    liveCanvas,
    loadCanvas: loadCanvasAndClearRouteProblems,
    heldDeviceIds: liveReservation?.device_ids,
    readHeldDeviceIds,
    isCommitting,
    flushAutosave,
    onDraftReplaced: handleDraftReplaced,
  });
  const isHistoryViewActive = forkPreview.isActive;
  // A restore is replacing the stored draft, or may have replaced it and no answer said
  // so: nothing of the canvas held here may be sent over it. The server would take it as
  // the newer one (TOPO-UIFORK-6, TOPO-UIFORK-15).
  const isHeldByRestore = forkPreview.isRestoring || forkPreview.unsettledRestore !== null;
  // A Commit sends the canvas it was pressed with, some of it only after its device change
  // has answered. An edit made meanwhile could be stored as a draft first, and the Commit
  // then refused as the older canvas, so none can be made until its last answer
  // (TOPO-UIFORK-18, issues #2288 and #2308). The autosave goes on, since an edit made
  // just before the click is still owed if the Commit fails or the page is left: any draft
  // it sends holds the canvas the Commit sends.
  const canvasHold: CanvasHold | null = isHeldByRestore ? "restore" : isCommitting ? "Commit" : null;

  // The person's own canvas as a save would send it, whatever is on screen: while a
  // version or a diff stands in for it, the one Exit brings back (TOPO-UI-41,
  // TOPO-UIFORK-14, issues #2241 and #2242). Every canvas this page sends is this one,
  // and every device list, count, and blocking line it derives below is read from it, so
  // none can hold a previewed version, nor an item of an AI proposal under review that
  // the canvas leaves out (issue #2228).
  const persistableCanvas = keptPersistableCanvas ?? forkPreview.keptDraft ?? screenCanvas;
  const historyViewBannerMode: "preview" | "diff" | null =
    forkPreview.mode === "preview" || forkPreview.mode === "diff" ? forkPreview.mode : null;

  // The union that actually locks the canvas: an archived fork's as-built
  // record, OR a history-view (preview/diff) currently painted over the live
  // draft. A history view must lock editing too, not just hide Save: it has
  // hijacked the store's nodes/edges (see useForkVersionPreview), so an edit
  // made while it is up would corrupt the overlay and, if it ever reached
  // autosave, the draft itself. So does a restore, from its confirm until the
  // restored canvas is on screen: it replaces whatever is there (issue #2241). And
  // so does a restore no answer settled: an edit made then could never be stored. And
  // so does a Commit, from its click until its last answer.
  const isReadOnly = isArchivedFork || isHistoryViewActive || canvasHold !== null;
  // A stored version (or a fork diff) stands in for the live canvas. The proposal
  // bar is hidden meanwhile, since the items it decides on are not on screen; they
  // and it come back on exit (issue #2228).
  const isVersionOnScreen = isHistoryViewActive || previewVersion !== null;

  const { data: aiStatus } = useAIStatus();
  const viewerRole = useAuthStore((s) => s.user?.role);

  // Resolve a stable map: React Flow node id to inventory device id. Edges store
  // node ids; pathfind needs device ids.
  const nodeIdToDeviceId = useMemo(() => {
    const map = new Map<string, string>();
    for (const node of nodes) {
      const deviceId = (node.data as DeviceNodeData)?.device?.id;
      if (deviceId) map.set(node.id, deviceId);
    }
    return map;
  }, [nodes]);

  // Build the unique list of (source_device, target_device) pairs to validate.
  // Skips proposal edges; the user accepts them before they need a real check.
  const pathfindPairs = useMemo<DevicePair[]>(() => {
    const seen = new Set<string>();
    const pairs: DevicePair[] = [];
    for (const edge of edges) {
      if (isAnnotationEdge(edge.data)) continue;
      const src = nodeIdToDeviceId.get(edge.source);
      const tgt = nodeIdToDeviceId.get(edge.target);
      if (!src || !tgt) continue;
      const key = `${src}::${tgt}`;
      if (seen.has(key)) continue;
      seen.add(key);
      pairs.push({ sourceDeviceId: src, targetDeviceId: tgt });
    }
    return pairs;
  }, [edges, nodeIdToDeviceId]);

  const { data: pathfindResults } = usePathfindPairs(pathfindPairs);

  // Render-only view of the canvas edges (issue #517): two or more edges
  // sharing a device pair collapse into one bundledEdge with a count badge.
  // The underlying store (edges above) is untouched, still one object per
  // connection with its own id; only what React Flow paints changes.
  // bundleMembers maps a synthetic bundle id back to its real member edge
  // ids, so selection/Delete on a bundle can be expanded before it reaches
  // the store (review item 3: an unexpanded change against a bundle id is a
  // no-op on the store, an undeletable, unselectable bundle).
  // Issue #1066: the fork's server-reported invalid lines are overlaid first,
  // on copies, so a bundle containing one goes red through BundledEdge's
  // any-member rule and the store's edges never carry the reason.
  // Issue #1784: each line is handed over in a shape React Flow can draw
  // (drawableEdge); the store keeps it as stored.
  const { renderEdges, bundleMembers } = useMemo(() => {
    // The verdicts are the person's draft's: a PUT or a Commit answered while a
    // version is on screen paints none of its lines.
    const problems = isVersionOnScreen ? EMPTY_SERVER_EDGE_PROBLEMS : serverEdgeProblems;
    const grouped = groupEdgesForRender(withServerEdgeProblems(edges, problems), isReadOnly);
    return { ...grouped, renderEdges: grouped.renderEdges.map(drawableEdge) };
  }, [edges, serverEdgeProblems, isVersionOnScreen, isReadOnly]);

  // A select or remove EdgeChange targeting a bundle id is expanded into the
  // same change against every one of its member ids before forwarding to
  // the store; changes targeting a real edge id (the common case, a single
  // unbundled connection) pass through unchanged.
  //
  // A 'replace' change is deliberately NOT expanded (issue #517 review round
  // 3 item 11): its `item` field is the edge React Flow wants written into
  // that slot, and for a bundle change that item IS THE SYNTHETIC BUNDLE
  // OBJECT (the `{ members: [...] }` shape from groupEdgesForRender), never
  // a real per-member edge. Expanding it would write that synthetic shape
  // into a real store edge's slot, corrupting it. Passed through untouched
  // instead: applying the changeset looks the change up by id, finds no
  // matching store edge (bundle ids are synthetic and never appear in the
  // store), and no-ops harmlessly.
  //
  // @xyflow/react 13 hands this handler an EdgeChangeset, not an array. A
  // changeset groups its changes by element id (insertion order kept within
  // each id), and applying one walks the ELEMENTS, reading each element's own
  // change list, so only the per-id order can affect the result. Iterating
  // the incoming changeset and adding each change, expanded or not, to a new
  // one keeps that per-id order, so the store gets what the v12 array gave it.
  const handleEdgesChange = useCallback(
    (changes: EdgeChangeset<RenderEdge>) => {
      const expanded: EdgeChange<Edge<LayerEdgeData>>[] = [];
      for (const change of changes) {
        if (isReadOnly && change.type !== "select") continue;
        if (bundleMembers.has(change.id)) {
          if (change.type === "select" || change.type === "remove") {
            for (const id of bundleMembers.get(change.id)!) expanded.push({ ...change, id });
          } else {
            expanded.push(change as EdgeChange<Edge<LayerEdgeData>>);
          }
          continue;
        }
        // Issue #1066: a replace carries a render copy, which may hold the
        // render-only server reason; it must not reach the store.
        if (change.type === "replace") {
          expanded.push({ ...change, item: stripServerEdgeProblem(change.item as Edge<LayerEdgeData>) });
          continue;
        }
        expanded.push(change as EdgeChange<Edge<LayerEdgeData>>);
      }
      onEdgesChange(new EdgeChangeset(expanded));
    },
    [onEdgesChange, bundleMembers, isReadOnly],
  );

  // A drag under way when the canvas becomes read-only goes on in React Flow, which only
  // refuses to start one, so what it reports then is kept out of the store.
  const handleNodesChange = useCallback(
    (changes: NodeChangeset<Node<CanvasNodeData>>) =>
      onNodesChange(isReadOnly ? viewChangesOnly(changes) : changes),
    [onNodesChange, isReadOnly],
  );

  // Belt-and-suspenders for node deletion (review item 3, re-examined in the
  // item-1 follow-up review once bundle.selected became state-faithful):
  // React Flow's own incident-edge computation for a deleted node runs
  // against the CURRENT `edges` prop, which is the bundled render view
  // here, so relying solely on it (even via handleEdgesChange above) to
  // reach every real member edge is not something to trust blindly. Kept
  // deliberately rather than removed: every vitest test in this codebase
  // (including this file's own) mocks React Flow itself out entirely, so
  // there is no test-level way to prove real React Flow's internal
  // deleteElements/incident-edge logic would still reach bundle members
  // correctly now that selection is faithful; that can only be live-gated
  // against a real browser. Empirically removing this handler and rerunning
  // the node-delete test does fail it (confirmed before restoring), which
  // at minimum proves the mocked harness itself has no other path to the
  // same guarantee. This explicit handler removes every store edge touching
  // a deleted node directly, independent of whatever React Flow itself
  // decided to emit, so the guarantee holds regardless of the answer to
  // that untestable question.
  const handleNodesDelete = useCallback(
    (deleted: Node[]) => {
      if (isReadOnly) return;
      removeEdgesIncidentToNodes(deleted.map((n) => n.id));
    },
    [removeEdgesIncidentToNodes, isReadOnly],
  );

  // Reconcile pathfind results back onto each edge so LayerEdge renders the
  // right color and label. Treats persisted pathValid as a stale cache: every
  // canvas load triggers a fresh resolution. Batched into one store commit
  // (issue #517 review item 10a): the previous per-edge updateEdgePathStatus
  // call was one set() (and one re-render) per changed edge on every
  // pathfind response, which scales badly with edge count.
  useEffect(() => {
    if (!pathfindResults) return;
    const updates = new Map<string, { pathValid: boolean | null; hopCount?: number }>();
    for (const edge of edges) {
      if (isAnnotationEdge(edge.data)) continue;
      const src = nodeIdToDeviceId.get(edge.source);
      const tgt = nodeIdToDeviceId.get(edge.target);
      if (!src || !tgt) continue;
      const result = pathfindResults.get(`${src}::${tgt}`);
      if (!result) continue;
      const reachable = result.reachable;
      const hops = result.hop_count;
      if (edge.data?.pathValid !== reachable || edge.data?.pathHopCount !== hops) {
        updates.set(edge.id, { pathValid: reachable, hopCount: hops });
      }
    }
    if (updates.size > 0) updateEdgePathStatuses(updates);
  }, [pathfindResults, edges, nodeIdToDeviceId, updateEdgePathStatuses]);

  // Disable the Reserve button when any committed edge is invalid. The
  // reservations service enforces the same rule server-side; this is UX
  // only. Uses resolveEdgeStroke's own isInvalid (issue #517 review round 3
  // item 12.7) instead of re-deriving the same pathValid/portsCabled
  // precedence inline, so this can never drift from what LayerEdge/
  // BundledEdge actually render as red. Read from the canvas a save sends: a
  // line drawn to a proposed device blocks nothing until Modify (issue #2228).
  const invalidEdges = useMemo(
    () => persistableCanvas.edges.filter(isInvalidLine),
    [persistableCanvas.edges],
  );
  const hasInvalidEdges = invalidEdges.length > 0;
  // Issue #1066: lines only the server's draft check flags (a line the client
  // already paints red is counted above). Shown in the live-edit bar; not a
  // commit block.
  const serverOnlyInvalidEdgeCount = useMemo(
    () =>
      serverEdgeProblems.size === 0
        ? 0
        : persistableCanvas.edges.filter(
            (e) =>
              serverEdgeProblems.has(e.id) &&
              !isAnnotationEdge(e.data) &&
              !resolveEdgeStroke(e.data).isInvalid,
          ).length,
    [persistableCanvas.edges, serverEdgeProblems],
  );

  // ADR 0014 phase 2 (issue #34), E3: the Routing panel's gating rule (see
  // selectRoutingPanelNode's own doc comment). isReadOnly already covers both
  // an archived fork's as-built record and a fork-history preview/diff
  // overlay (the same flag every other edit affordance gates on, e.g.
  // nodesDraggable), so the panel disappears there for free. During a Commit it stays,
  // held, so a route typed and not added yet is still there afterwards.
  const isHeldByCommitOnly = canvasHold === "Commit" && !isHistoryViewActive;
  const selectedL3Node = useMemo(
    () => selectRoutingPanelNode(nodes, isReadOnly && !isHeldByCommitOnly),
    [nodes, isReadOnly, isHeldByCommitOnly],
  );

  // This node's slice of the last validation result (E5), by node_id (the
  // same identity cabling's InvalidRoute rows use). Includes BOTH blocking
  // and informational (l3_duplicate_route) entries; RoutingPanel renders
  // each differently (review fix F1).
  const routeProblemsForSelectedNode = useMemo(
    () => (selectedL3Node ? routeProblems.filter((p) => p.node_id === selectedL3Node.id) : []),
    [routeProblems, selectedL3Node],
  );

  // Render-only overlay (E4): marks each device node the last validation
  // reported a BLOCKING problem for (review fix F1: a node whose only
  // problem is an informational l3_duplicate_route never turns red), so
  // DeviceNode can paint its badge red. Built the same way renderEdges is (a
  // derived view over the store's own `nodes`, never a store mutation), so
  // this can never leak into persistableCanvas the way a store-held field
  // would.
  const blockingRouteProblemNodeIds = useMemo(
    () => new Set(routeProblems.filter(isBlockingRouteProblem).map((p) => p.node_id)),
    [routeProblems],
  );
  // Issue #1323: every rendered node also carries an `ariaLabel`, the
  // accessible name of React Flow's focusable node wrapper (nodeAccessibleName),
  // so a keyboard user hears which node has focus. Render-only like the badge
  // overlay. Each unchanged store node keeps one cached copy (a WeakMap keyed
  // on the store's object, which the store replaces whenever that node
  // changes), so a drag that moves one node does not hand React Flow a new
  // object for every other node on every frame.
  const [labelledNodeCache] = useState(() => new WeakMap<Node<CanvasNodeData>, Node<CanvasNodeData>>());
  // Issue #1784: each node is handed over in a shape React Flow can draw
  // (drawableNode); the store keeps it as stored.
  const renderNodes = useMemo(
    () =>
      nodes.map((n) => {
        if (isDeviceNode(n) && blockingRouteProblemNodeIds.has(n.id)) {
          return drawableNode({ ...n, ariaLabel: nodeAccessibleName(n), data: { ...n.data, l3ValidationInvalid: true } });
        }
        let labelled = labelledNodeCache.get(n);
        if (!labelled) {
          labelled = { ...drawableNode(n), ariaLabel: nodeAccessibleName(n) };
          labelledNodeCache.set(n, labelled);
        }
        return labelled;
      }),
    [nodes, blockingRouteProblemNodeIds, labelledNodeCache],
  );

  const [showClearConfirm, setShowClearConfirm] = useState(false);
  // Reserve Topology: the question first when the canvas on screen is not the one a
  // booking would take, then the reservation form (TOPO-UI-9, issue #2343).
  const [reserveStep, setReserveStep] = useState<"closed" | "question" | "form">("closed");
  const [showAIDialog, setShowAIDialog] = useState(false);
  const [showAICommit, setShowAICommit] = useState(false);
  const [pendingConnection, setPendingConnection] = useState<PendingConnection | null>(null);
  const [pendingElementAttach, setPendingElementAttach] = useState<PendingElementAttach | null>(
    null,
  );
  // Entry-point resolution (issue #517 addendum decision 1 left the concrete
  // trigger open): the full wiring dialog is the primary post-draw surface.
  // "Quick connect" is a toolbar toggle that, while on, opens the compact
  // popover instead for the next drawn line; the popover's own "Open wiring
  // dialog" link escalates a single in-flight connection back to the full
  // dialog without losing the device pair.
  const [quickConnectMode, setQuickConnectMode] = useState(false);

  // Cross-session duplicate prevention (issue #517 review item 8, scope
  // corrected in review round 3 item 5): a port already used by ANY
  // non-proposal canvas edge incident to a pending device is unavailable in
  // a fresh dialog session, regardless of who the OTHER end of that edge
  // is. A port used to wire the pending device to some THIRD device is just
  // as physically spoken-for as one already wired to the current
  // counterpart; scoping this to only edges between the exact pending pair
  // (the original implementation) missed that case entirely.
  const existingWiredPortIds = useMemo(() => {
    const sourcePortIds = new Set<string>();
    const targetPortIds = new Set<string>();
    if (!pendingConnection) return { sourcePortIds, targetPortIds };
    const { source: pendingSourceNode, target: pendingTargetNode } = pendingConnection.connection;
    for (const e of edges) {
      if (isAnnotationEdge(e.data)) continue;
      const srcPortId = e.data?.source_port_id;
      const tgtPortId = e.data?.target_port_id;
      if (e.source === pendingSourceNode && srcPortId) sourcePortIds.add(srcPortId);
      if (e.target === pendingSourceNode && tgtPortId) sourcePortIds.add(tgtPortId);
      if (e.source === pendingTargetNode && srcPortId) targetPortIds.add(srcPortId);
      if (e.target === pendingTargetNode && tgtPortId) targetPortIds.add(tgtPortId);
    }
    return { sourcePortIds, targetPortIds };
  }, [edges, pendingConnection]);

  // Same cross-session duplicate-prevention rule for ElementAttachDialog (ADR
  // 0012 "Editing surface", "identical to WiringDialog's rule"): a port
  // already wired on the canvas to ANY node, device or element, is
  // unavailable. Only the pending device's own node id is relevant here;
  // there is no counterpart-device side to also track.
  const existingWiredElementDevicePortIds = useMemo(() => {
    const portIds = new Set<string>();
    if (!pendingElementAttach) return portIds;
    const pendingDeviceNode = pendingElementAttach.connection.source === pendingElementAttach.elementNodeId
      ? pendingElementAttach.connection.target
      : pendingElementAttach.connection.source;
    for (const e of edges) {
      if (isAnnotationEdge(e.data)) continue;
      const srcPortId = e.data?.source_port_id;
      const tgtPortId = e.data?.target_port_id;
      if (e.source === pendingDeviceNode && srcPortId) portIds.add(srcPortId);
      if (e.target === pendingDeviceNode && tgtPortId) portIds.add(tgtPortId);
    }
    return portIds;
  }, [edges, pendingElementAttach]);

  const [pendingProposal, setPendingProposal] = useState<AIGenerateResponse | null>(null);
  const [showHistory, setShowHistory] = useState(false);
  const [showSaveAsTemplate, setShowSaveAsTemplate] = useState(false);
  const [templateName, setTemplateName] = useState("");
  const [templateError, setTemplateError] = useState<string | null>(null);
  const [description, setDescription] = useState("");
  const [diffPair, setDiffPair] = useState<{ a: TopologyVersion; b: TopologyVersion } | null>(null);
  const [restoreTarget, setRestoreTarget] = useState<TopologyVersion | null>(null);
  const [blockingReservations, setBlockingReservations] = useState<
    BlockingReservation[] | undefined
  >(undefined);
  const initializedRef = useRef(false);
  // Bumped on every preview request and on exit/restore, so a slow hydration
  // from a superseded or exited preview can never clobber the store after the
  // fact (issue #627).
  const previewRequestRef = useRef(0);
  // The token of the version still loading, if any: a refused Save drops that one and
  // no other landing (`endViewForRefusedSave`).
  const loadingPreviewRef = useRef<number | null>(null);
  // Issue #1315: this editor's canvas is ready only once the load effect below
  // has loaded it (the wrapper remounts the editor per topology and
  // reservation, so this starts false for each). Editing and the write
  // actions are gated on it.
  const [canvasReady, setCanvasReady] = useState(false);
  // Issue #1323 review: a plain-topology version preview disables Save, and
  // Exit restores the canvas preserved before it, so a node added or dropped
  // during one would be silently discarded. The palette paths (a drop, "Add
  // to canvas", and "Connect selected") therefore treat that preview as
  // read-only, as they treat a fork history view. isReadOnly itself is left
  // as it is: its other consumers (dragging, selecting, drawing lines, the
  // routing panel, the edge grouping) keep their plain-preview behavior.
  const isPaletteLocked = isReadOnly || previewVersion !== null;
  // For what answers later than the render that asked: a route import still loading.
  const isPaletteLockedRef = useRef(false);
  useEffect(() => {
    isPaletteLockedRef.current = isPaletteLocked;
  }, [isPaletteLocked]);
  const takesEdits = useCallback(() => !isPaletteLockedRef.current, []);
  const restoreVersion = useRestoreVersion(id);
  // Issue #1653 review: a Restore is in flight from its click until the
  // restored canvas is on screen or the restore has failed. The mutation's own
  // pending flag turns false as soon as the restore answers, while the canvas
  // still waits on the inventory batch, so the dialog reads this as well. The
  // ref refuses a second confirm before React has re-rendered the dialog.
  const [restoreLoading, setRestoreLoading] = useState(false);
  const restoreLoadingRef = useRef(false);
  // Issue #1659: which Restore dialog is open. Bumped each time one opens and
  // each time one closes, so a restore that settles after the dialog it was
  // confirmed in has closed (Cancel or Escape) touches no dialog opened since,
  // for this version or another: its refusal becomes a toast, and its success
  // closes nothing.
  const restoreDialogRef = useRef(0);
  // Unmounting closes whatever dialog was open, so a restore that settles
  // after the editor unmounted toasts its refusal instead of listing it in a
  // dialog that is gone. A bump with no restore in flight changes nothing:
  // the counter is only compared with the value a confirm captured.
  useEffect(
    () => () => {
      restoreDialogRef.current += 1;
    },
    [],
  );
  const openRestoreDialog = useCallback((version: TopologyVersion) => {
    restoreDialogRef.current += 1;
    setRestoreTarget(version);
    setBlockingReservations(undefined);
  }, []);
  const closeRestoreDialog = useCallback(() => {
    restoreDialogRef.current += 1;
    setRestoreTarget(null);
    setBlockingReservations(undefined);
  }, []);
  // The stored canvas from before a Restore, kept from its confirm until its
  // canvas lands, and dropped when the restore ends any other way (it fails,
  // or its landing is dropped as superseded) (issues #1342 and #1653). The
  // restore's answer replaces the topology in the query cache at once, while
  // its canvas waits on the inventory batch, so for that time the canvas on
  // screen still belongs to the stored canvas it replaces; hasUnsavedChanges
  // compares it with this one instead. A Save that succeeds in that time
  // replaces it with the canvas the Save stored (handleSave). Wrapped, so a
  // topology stored with no canvas is kept as null.
  const [storedBeforeRestore, setStoredBeforeRestore] = useState<{
    canvas: CanvasData | null;
  } | null>(null);
  // Issue #1813 (TOPO-UI-37): the stored revision the canvas on screen was read
  // at, which every plain Save names as its precondition (TOPO-EDIT-7). Set by
  // each landing that puts a stored canvas on screen (the load, a Restore, a
  // Reload) and by each Save cabling took; never by a read that leaves the
  // screen as it was (a refetch on window focus), so a Save built from an older
  // canvas than the stored one is refused instead of replacing it.
  const baseRevisionRef = useRef<number | null>(null);
  // Counts the landings that set baseRevisionRef (the load, a Restore, a
  // Reload). A Save's answer sets it only when no landing happened while the
  // Save was out: a Save cabling handled before a Restore whose canvas then
  // landed answers an older revision than the canvas on screen (TOPO-UI-37).
  const canvasLandingRef = useRef(0);
  // The newest check of the saved routes (`checkSavedRoutes`).
  const routeCheckRef = useRef(0);
  // The refused Save's dialog: open while set, holding the revision cabling
  // answered as stored, which Overwrite names.
  const [topologyChanged, setTopologyChanged] = useState<{ currentRevision: number } | null>(null);
  const [conflictBusy, setConflictBusy] = useState(false);
  const createTemplate = useCreateTemplateFromTopology();

  // Issue #1342: the plain editor asks before unsaved edits are thrown away.
  // Unsaved means Save would store something the user changed: the canvas
  // differs from the topology's stored one by canvasHasUnsavedEdits (a node or
  // line added or removed, a node moved, an element renamed, a line's layer
  // changed, a route changed; not the selected layer or React Flow's view
  // fields). An AI proposal under review is not an edit: Save does not store it
  // (issue #2228). During a version preview the canvas on screen is the version's;
  // the edits at stake are the canvas preserved for Exit, so that one is
  // compared (`persistableCanvas`). While a Restore is in flight, the stored canvas from before it
  // is the one compared (storedBeforeRestore). A swap of the canvas on screen
  // (a preview landing, Exit, a Restore landing) commits in one render with
  // the state that says what to compare it with, so no render reads a swap
  // alone as an edit. Never before this editor's own load lands (the store is
  // empty then), and never in live edit: the fork's draft autosaves and is flushed
  // when the editor unmounts (useForkAutosave), so leaving loses nothing a
  // reload would not show; an archived fork is read-only. Never while signed
  // out either: signing out empties the canvas store (TOPO-UI-13), so no edit
  // is left to keep, and the redirect to /login must not wait on a question.
  const isAuthenticated = useAuthStore((s) => s.isAuthenticated);
  // The stored canvas the edits are compared with; the AI commit's own check
  // below reads the same one (issue #1659).
  const unsavedBaseline = storedBeforeRestore
    ? storedBeforeRestore.canvas
    : (topology?.canvas_data ?? null);
  const hasUnsavedChanges =
    isAuthenticated &&
    !isLiveEdit &&
    canvasReady &&
    canvasHasUnsavedEdits(unsavedBaseline, persistableCanvas);
  const unsavedGuard = useUnsavedChangesGuard(hasUnsavedChanges);

  // Load canvas data from backend when the source loads. Hydrate each node's
  // device from a fresh inventory fetch first, so the editor is resilient to
  // thin or stale persisted nodes (a deleted/missing device degrades to its
  // persisted data and is flagged by validation, never throwing). Loading the
  // persisted canvas first would flash blank/white nodes, so we await hydration
  // before the single loadCanvas call.
  //
  // In live-edit mode the source is the reservation's fork, not the parent
  // topology: the fork carries its own canvas (deep-copied from the parent at
  // creation, then diverging per save). forkLoaded gates the autosave so loading
  // the fork never counts as an edit.
  //
  // Issue #1315: the global store may still hold the canvas of the editor
  // that was mounted before this one, so it is cleared when this editor
  // mounts and again when it unmounts. A layout effect, so the previous
  // canvas is never painted. Every deferred store write below checks its
  // request token.
  useLayoutEffect(() => {
    clearTopology();
    return () => {
      clearTopology();
      dismissLeftOutProposal();
    };
  }, [clearTopology]);
  useEffect(() => {
    if (isLiveEdit) {
      if (fork && !heldReadFailure && !initializedRef.current) {
        initializedRef.current = true;
        const token = ++canvasLoadRequestRef.current;
        const isCurrent = () => canvasLoadRequestRef.current === token;
        // Round-2 review G2 (issue #34): clear any stale L3 validation
        // result from whatever source this component was previously
        // rendering, BEFORE loading (or clearing to empty) the new source's
        // canvas, on both branches below alike.
        setRouteProblems([]);
        setServerEdgeProblems(EMPTY_SERVER_EDGE_PROBLEMS);
        const persisted = fork.canvas_data;
        const applyLoad = (held: readonly string[]) =>
          persisted && persisted.nodes
            ? hydrateAndLoadCanvas(
                persisted,
                (canvas) => {
                  if (!isCurrent()) return;
                  canvasDevicesHeld.opened(canvas.nodes, fork);
                  // Not over the version a Commit saved while this was read.
                  void canvasDevicesHeld.versionToName(fork).then((version) => {
                    if (isCurrent()) setDraftOfVersion((now) => now || version);
                  });
                  loadCanvas(canvas);
                  toastLeftOutProposal(
                    persisted,
                    fork.status === "ARCHIVED" ? "as-built" : "reservation",
                    held,
                  );
                },
                held,
              )
            : Promise.resolve().then(() => {
                if (!isCurrent()) return;
                canvasDevicesHeld.opened(null, fork);
                clearTopology();
              });
        void readHeldDeviceIds(persisted).then(
          (held) =>
            // Flip forkLoaded off the sync effect body (in a promise callback) so the
            // autosave baseline is seeded only once the loaded canvas is in the store.
            applyLoad(held).finally(() => {
              if (!isCurrent()) return;
              ownedTokenRef.current = token;
              setForkLoaded(true);
              setCanvasReady(true);
            }),
          (error: unknown) => {
            if (isCurrent()) setHeldReadFailure({ error });
          },
        );
      }
      return;
    }
    if (topology && !initializedRef.current) {
      initializedRef.current = true;
      setRouteProblems([]);
      setServerEdgeProblems(EMPTY_SERVER_EDGE_PROBLEMS);
      const token = ++canvasLoadRequestRef.current;
      // The revision this canvas was read at: what a Save names (TOPO-UI-37).
      const loadedRevision = topology.revision;
      if (topology.canvas_data) {
        const stored = topology.canvas_data;
        void hydrateAndLoadCanvas(stored, (canvas) => {
          if (canvasLoadRequestRef.current !== token) return;
          loadCanvas(canvas);
          toastLeftOutProposal(stored, "topology");
          ownedTokenRef.current = token;
          baseRevisionRef.current = loadedRevision;
          canvasLandingRef.current += 1;
          setCanvasReady(true);
        });
      } else {
        clearTopology();
        // Off the sync effect body, as the live-edit branch does.
        void Promise.resolve().then(() => {
          if (canvasLoadRequestRef.current !== token) return;
          ownedTokenRef.current = token;
          baseRevisionRef.current = loadedRevision;
          canvasLandingRef.current += 1;
          setCanvasReady(true);
        });
      }
    }
  }, [isLiveEdit, fork, topology, loadCanvas, clearTopology, readHeldDeviceIds, heldReadFailure, canvasDevicesHeld]);

  // Debounced fork-draft autosave: PUTs the loose canvas a couple of seconds
  // after edits pause and flushes on unmount. Enabled only for an editable
  // (non-archived) fork that has finished loading, and not while a restore is
  // replacing the draft or may have replaced it. It goes on during a preview or a diff, on the draft kept for
  // Exit: `persistableCanvas` is never the version (TOPO-UIFORK-14).
  const handleDraftValidated = useCallback((result: ForkCanvasDraftResult) => {
    setServerEdgeProblems(serverEdgeProblemsFrom(result.invalid_edges));
  }, []);
  const draftCanvas = useMemo<CanvasData>(
    () => ({ ...persistableCanvas, draftOfVersion }),
    [persistableCanvas, draftOfVersion],
  );
  const autosave = useForkAutosave({
    reservationId: isLiveEdit ? reservationId : null,
    canvas: draftCanvas,
    enabled: isLiveEdit && !isArchivedFork && !isHeldByRestore && forkLoaded,
    onDraftValidated: handleDraftValidated,
  });
  useEffect(() => {
    flushAutosaveRef.current = autosave.flush;
    forgetDraftBaselineRef.current = autosave.forgetBaseline;
  }, [autosave.flush, autosave.forgetBaseline]);

  // Reset initialized ref when navigating to a different topology or reservation
  useEffect(() => {
    return () => {
      initializedRef.current = false;
      // Issue #1315: a write still in flight belongs to an unmounted editor.
      canvasLoadRequestRef.current += 1;
      setForkLoaded(false);
    };
  }, [id, reservationId]);

  // The devices the page books, commits, and counts: those of the canvas a save
  // sends, so never one of a proposal under review (issue #2228). Placeholders and
  // network elements hold no device id (isDeviceNode).
  const allDeviceIds = useMemo(
    () => canvasDeviceIds(persistableCanvas.nodes),
    [persistableCanvas.nodes],
  );
  // The devices the reservation holds and the canvas no longer draws, and their names,
  // for the messages of a Commit (issue #2240): from the fork as it was read, and one
  // batch read for any it does not name, as after a first refused Commit. A stored node
  // with no name of its own is asked for too, not called unnamed.
  const forkDeviceNames = useMemo(() => {
    const labels = Object.entries(forkSaveDeviceLabels({}, fork?.canvas_data?.nodes));
    return new Map(labels.filter(([, name]) => name !== UNNAMED_DEVICE_LABEL));
  }, [fork?.canvas_data?.nodes]);
  const takenOffIds = useMemo(
    () => (forkLoaded ? (liveReservation?.device_ids ?? []) : []).filter((d) => !allDeviceIds.includes(d)),
    [forkLoaded, liveReservation, allDeviceIds],
  );
  const takenOffNames = useDeviceNames(takenOffIds, { names: forkDeviceNames });
  // Every device drawn, a proposal's included, for the palette and the check that
  // no device is placed twice. Never sent.
  const drawnDeviceIds = useMemo(() => canvasDeviceIds(nodes), [nodes]);

  // One entry per placeholder node: the reserve modal prefills its dynamic
  // requests from these (count expands into repeated {template_id} items).
  // Issue #1784: a stored canvas can carry a node of this type with `data`
  // null or absent and any JSON value as its template id and count, which
  // cabling does not judge; one whose template id is not text or whose count
  // is not a finite number holds nothing to reserve and is left out (the node
  // draws its count empty).
  // Read from the person's own canvas: a stored version never holds a placeholder, so
  // during a preview the ones they planned are on the canvas kept for Exit (issue #2242).
  const ownNodes = keptCanvas?.nodes ?? nodes;
  const dynamicPrefill = useMemo(
    () =>
      ownNodes.filter(isDynamicPlaceholder).flatMap((n) => {
        const data = canvasRecord(n.data);
        const { templateId, count } = data;
        if (typeof templateId !== "string" || !isFiniteNumber(count)) return [];
        return [{ templateId, count }];
      }),
    [ownNodes]
  );

  // A true result no longer implies both endpoints are device nodes (ADR
  // 0012 "Attachments"): device-to-element is a valid connection too, and
  // skips the topology-type check below since it only makes sense between
  // two devices. Callers branching on the result (handleConnect) must still
  // check isNetworkElement themselves before reading either side's `.device`.
  const isValidConnection = useCallback(
    (connection: Connection | { source: string; target: string }): boolean => {
      const sourceNode = nodes.find((n) => n.id === connection.source);
      const targetNode = nodes.find((n) => n.id === connection.target);

      if (!sourceNode || !targetNode) return false;

      // The refusal rules (a placeholder on either end; element-to-element,
      // ADR 0012 "Attachments"; a node with no device, issue #989; a topology
      // type mismatch) live in connectionRefusal, shared with the toolbar's
      // "Connect selected" (issue #1323). Device-to-element is allowed and
      // branches in handleConnect to ElementAttachDialog.
      const refusal = connectionRefusal(sourceNode, targetNode);
      if (refusal) {
        toast.error(refusal.message, { id: refusal.toastId });
        return false;
      }
      return true;
    },
    [nodes]
  );

  // Issue #1323: ONE placement path for a palette item, whether it arrived by
  // a drop (at the pointer) or by a row's "Add to canvas" button (at the
  // viewport centre). Returns whether a node was added. `notifyDuplicate`
  // toasts when a dynamic template already has its placeholder; the button
  // passes it so a keyboard press never fails silently, the drop does not.
  const placeCanvasItem = useCallback(
    (request: CanvasAddRequest, position: XYPosition, notifyDuplicate: boolean): boolean => {
      if (isPaletteLocked || !canvasReady) return false;

      if (request.kind === "dynamicTemplate") {
        // Dynamic requests are fixed at reservation create time; a live
        // reservation's fork cannot grow new instances.
        if (isLiveEdit) {
          toast.error("Dynamic instances are set when the reservation is created", {
            id: "dynamic-live-edit",
          });
          return false;
        }
        const template = request.template;

        // One placeholder per template; edit its count instead of stacking copies.
        if (dynamicPrefill.some((entry) => entry.templateId === template.id)) {
          if (notifyDuplicate) toast.error(DUPLICATE_PLACEHOLDER_MESSAGE, { id: "dynamic-duplicate" });
          return false;
        }

        const placeholder: Node<DynamicPlaceholderNodeData> = {
          id: genId(),
          type: "dynamicPlaceholderNode",
          position,
          data: {
            templateId: template.id,
            templateName: template.name,
            templateIcon: template.icon ?? null,
            count: 1,
          },
        };
        addDeviceNode(placeholder);
        return true;
      }

      if (request.kind === "networkElement") {
        // Unlike the placeholder branch, multiple elements of the same type
        // are allowed (ADR 0012 "Editing surface"): a topology can carry two
        // distinct VLAN segments, so there is no "already on canvas" guard
        // here.
        const node: Node<NetworkElementNodeData> = {
          id: genId(),
          type: "networkElementNode",
          position,
          data: {
            element: {
              id: genId(),
              element_type: request.element_type,
              label: request.label,
              attrs: {},
            },
          },
        };
        addDeviceNode(node);
        return true;
      }

      const device = request.device;

      // Prevent adding the same device twice
      if (drawnDeviceIds.includes(device.id)) return false;

      // Issue #2169: the palette marks this device and starts no drag of it, but
      // a drag begun before the answer came, or from another window, ends here.
      if (ownerAccess.refuses(device.id)) {
        toast.error(ownerCannotSeeText(ownerAccess.ownerName), {
          id: "owner-cannot-see",
          className: BREAK_ANYWHERE_CLASS,
        });
        return false;
      }

      const newNode: Node<DeviceNodeData> = {
        id: genId(),
        type: "deviceNode",
        position,
        data: {
          device,
          label: device.name,
          topologyType: device.topology_type,
        },
      };

      addDeviceNode(newNode);
      return true;
    },
    [
      isPaletteLocked,
      canvasReady,
      isLiveEdit,
      addDeviceNode,
      drawnDeviceIds,
      dynamicPrefill,
      ownerAccess,
    ]
  );

  const onDrop = useCallback(
    (event: React.DragEvent) => {
      event.preventDefault();
      if (isPaletteLocked || !canvasReady) return;

      // The MIME types are checked in this order, as they always were.
      const dynamicJson = event.dataTransfer.getData("application/herd-dynamic-template");
      const elementJson = event.dataTransfer.getData("application/herd-network-element");
      const deviceJson = event.dataTransfer.getData("application/herd-device");
      let request: CanvasAddRequest;
      if (dynamicJson) {
        request = { kind: "dynamicTemplate", template: JSON.parse(dynamicJson) };
      } else if (elementJson) {
        const dragged: { element_type: NetworkElementType; label: string } = JSON.parse(elementJson);
        request = { kind: "networkElement", element_type: dragged.element_type, label: dragged.label };
      } else if (deviceJson) {
        const device: Device = JSON.parse(deviceJson);
        request = { kind: "device", device };
      } else {
        return;
      }

      const position = screenToFlowPosition({ x: event.clientX, y: event.clientY });
      placeCanvasItem(request, position, false);
    },
    [isPaletteLocked, canvasReady, placeCanvasItem, screenToFlowPosition]
  );

  // Issue #1323: the equipment browser's "Add to canvas" button. With no
  // pointer to drop at, the node is centred on the middle of the visible
  // canvas, or on the nearest free grid slot around it when that spot is
  // taken (findFreeCanvasPosition), so repeated adds never stack on one spot.
  const canvasAreaRef = useRef<HTMLDivElement>(null);
  const handleAddToCanvas = useCallback(
    (request: CanvasAddRequest): boolean => {
      const rect = canvasAreaRef.current?.getBoundingClientRect();
      if (!rect) return false;
      const centre = screenToFlowPosition({
        x: rect.left + rect.width / 2,
        y: rect.top + rect.height / 2,
      });
      const position = findFreeCanvasPosition(centre, nodes);
      const placed = placeCanvasItem(request, position, true);
      if (placed) {
        // The newcomer walk (2026-12-17): show the node just added. A fit is
        // queued by React Flow until the new node is measured.
        const viewport = getViewport();
        const reveal = revealAfterAdd(
          position,
          NOMINAL_NODE_SIZE,
          viewport,
          { width: rect.width, height: rect.height },
          viewChosenRef.current,
        );
        if (reveal.kind === "fit") void fitView(V12_FIT_VIEW_OPTIONS);
        else if (reveal.kind === "centre") void setCenter(reveal.at.x, reveal.at.y, { zoom: viewport.zoom });
      }
      return placed;
    },
    [nodes, placeCanvasItem, screenToFlowPosition, getViewport, fitView, setCenter]
  );

  const onDragOver = useCallback((event: React.DragEvent) => {
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  }, []);

  const handleConnect: OnConnect = useCallback(
    (connection) => {
      if (isReadOnly || !canvasReady) return;
      const sourceNode = nodes.find((n) => n.id === connection.source);
      const targetNode = nodes.find((n) => n.id === connection.target);
      if (!sourceNode || !targetNode) return;
      // isValidConnection already refuses these with a toast; guard again so a
      // placeholder can never reach the port-selection modal.
      if (isDynamicPlaceholder(sourceNode) || isDynamicPlaceholder(targetNode)) return;
      // Issue #989: isValidConnection refuses a device-less node with a toast;
      // guard again so neither dialog ever reads `.device` off one.
      if ([sourceNode, targetNode].some((n) => !isNetworkElement(n) && !isDeviceNode(n))) return;

      // ADR 0012 "Editing surface": device-to-element opens ElementAttachDialog.
      // isValidConnection already refuses element-to-element with a toast;
      // guard again here so it can never reach either modal.
      if (isNetworkElement(sourceNode) || isNetworkElement(targetNode)) {
        if (isNetworkElement(sourceNode) && isNetworkElement(targetNode)) return;
        const elementNode = isNetworkElement(sourceNode) ? sourceNode : targetNode;
        const deviceNode = isNetworkElement(sourceNode) ? targetNode : sourceNode;
        // Issue #1784: the stored element and its fields can be null or absent,
        // and the device keeps its stored fields when inventory did not answer
        // for it; the dialog names each node as the canvas draws it
        // (nodeDisplayName).
        const element = canvasRecord(canvasRecord(elementNode.data).element);
        const device = (deviceNode.data as DeviceNodeData).device;
        setPendingElementAttach({
          connection,
          deviceId: device.id,
          deviceName: nodeDisplayName(deviceNode),
          deviceTopologyType: canvasText(device.topology_type, "") as TopologyType,
          elementNodeId: elementNode.id,
          elementId: canvasText(element.id, ""),
          elementLabel: nodeDisplayName(elementNode),
          elementType: element.element_type,
        });
        return;
      }

      const sourceDevice = (sourceNode.data as DeviceNodeData).device;
      const targetDevice = (targetNode.data as DeviceNodeData).device;

      setPendingConnection({
        connection,
        sourceDeviceId: sourceDevice.id,
        sourceDeviceName: nodeDisplayName(sourceNode),
        sourceTopologyType: canvasText(sourceDevice.topology_type, "") as TopologyType,
        targetDeviceId: targetDevice.id,
        targetDeviceName: nodeDisplayName(targetNode),
        targetTopologyType: canvasText(targetDevice.topology_type, "") as TopologyType,
        surface: quickConnectMode ? "quick" : "dialog",
      });
    },
    [isReadOnly, canvasReady, nodes, quickConnectMode]
  );

  // Issue #1323: the keyboard way to start a line. With exactly two nodes
  // selected (Enter on one, the multi-selection key plus Enter on the other),
  // the toolbar's "Connect selected" opens the same surface a handle drag
  // between them would (the wiring dialog, the quick-connect popover, or the
  // attach dialog), through handleConnect itself. The first selected node in
  // canvas order is the source. The line uses the two nodes' facing handles
  // (facingHandles), as a drag between facing sides would.
  const connectSelected = useMemo(() => connectSelectedState(nodes), [nodes]);
  const canConnectSelected = canvasReady && !isPaletteLocked && connectSelected.pair !== null;
  // The wiring dialog, the quick-connect popover, and the attach dialog are
  // unmounted (not closed) when their pending state goes null, and a removed
  // <dialog> hands focus to nothing, so it would fall to <body> (WCAG 2.4.3).
  // A surface opened by "Connect selected" therefore hands focus back to the
  // button when it goes away, by confirm, Cancel, or Escape. One opened by a
  // handle drag leaves focus alone: only handleConnectSelected sets the flag,
  // and every surface it opens clears it on the way out.
  const connectSelectedButtonRef = useRef<HTMLButtonElement>(null);
  const returnFocusToConnectRef = useRef(false);
  const handleConnectSelected = useCallback(() => {
    if (!canConnectSelected || !connectSelected.pair) return;
    const [source, target] = connectSelected.pair;
    returnFocusToConnectRef.current = true;
    handleConnect({ source: source.id, target: target.id, ...facingHandles(source, target) });
  }, [canConnectSelected, connectSelected, handleConnect]);
  useEffect(() => {
    if (pendingConnection || pendingElementAttach || !returnFocusToConnectRef.current) return;
    returnFocusToConnectRef.current = false;
    connectSelectedButtonRef.current?.focus();
  }, [pendingConnection, pendingElementAttach]);

  // Quick-connect popover confirm: one line, same shape as the AI proposal
  // path and the wiring dialog's per-line data. Routed through
  // addEnrichedEdges (the same bulk, always-appends path the wiring dialog
  // uses) rather than addEnrichedEdge/addEdge, whose connectionExists guard
  // silently refuses a second edge on identical source/target handles
  // (review item 5): re-wiring an already-connected device pair from the
  // popover would otherwise drop the second line with no error at all.
  const handleConnectionConfirm = useCallback(
    (data: LayerEdgeData) => {
      if (!pendingConnection) return;
      const conn = pendingConnection.connection;
      // pathValid starts unresolved on every layer; the pathfind-pairs effect
      // populates it once the query returns.
      const edgeData: LayerEdgeData = {
        ...data,
        pathValid: null,
      };
      addEnrichedEdges([{ connection: conn, data: edgeData }]);
      setPendingConnection(null);
    },
    [pendingConnection, addEnrichedEdges]
  );

  // Full wiring dialog confirm: every session line becomes its own enriched
  // edge, added to the canvas store in a single commit (never collapsed into
  // one stored object; see topologyStore.addEnrichedEdges).
  const handleWiringConfirm = useCallback(
    (connections: SessionConnection[]) => {
      if (!pendingConnection) return;
      const conn = pendingConnection.connection;
      addEnrichedEdges(
        connections.map((line) => ({
          connection: conn,
          data: {
            layer: line.layer,
            source_port_id: line.sourcePortId,
            source_port_name: line.sourcePortName,
            target_port_id: line.targetPortId,
            target_port_name: line.targetPortName,
            portsCabled: line.portsCabled,
            pathValid: null,
          } satisfies LayerEdgeData,
        })),
      );
      setPendingConnection(null);
    },
    [pendingConnection, addEnrichedEdges]
  );

  const handleConnectionCancel = useCallback(() => {
    setPendingConnection(null);
  }, []);

  const handleEscalateToWiringDialog = useCallback(() => {
    setPendingConnection((pc) => (pc ? { ...pc, surface: "dialog" } : pc));
  }, []);

  // ElementAttachDialog confirm: every selected port becomes its own
  // attachment edge, added in ONE addEnrichedEdges call (ADR 0012 "Editing
  // surface"). source_port_name is set, no target port (the element side has
  // no ports). The store's addEnrichedEdges normalizes direction so the
  // device always lands as source regardless of which side the drawn
  // connection started from.
  const handleElementAttachConfirm = useCallback(
    (selections: ElementAttachSelection[]) => {
      if (!pendingElementAttach) return;
      const conn = pendingElementAttach.connection;
      addEnrichedEdges(
        selections.map((sel) => ({
          connection: conn,
          data: {
            layer: selectedEdgeLayer,
            source_port_id: sel.portId,
            source_port_name: sel.portName,
            pathValid: null,
          } satisfies LayerEdgeData,
        })),
      );
      setPendingElementAttach(null);
    },
    [pendingElementAttach, addEnrichedEdges, selectedEdgeLayer],
  );

  const handleElementAttachCancel = useCallback(() => {
    setPendingElementAttach(null);
  }, []);

  // Ends the version preview or fork history view on screen, if any. A ref, since a
  // proposal arrives through the callback the dialog held when Generate was pressed,
  // which knows nothing of a view opened since.
  const endVersionViewRef = useRef<() => void>(() => {});
  // The same for a Save refused because the topology changed: its dialog offers to
  // overwrite the stored canvas with, or drop, the one on screen, so that must be the
  // person's own, not a version's that landed since or is still loading (issue #2241).
  const endViewForRefusedSaveRef = useRef<() => void>(() => {});
  // A ref for the same reason: a restore or a Commit may hold the canvas since Generate
  // was pressed.
  const canvasHoldRef = useRef<CanvasHold | null>(null);
  useEffect(() => {
    canvasHoldRef.current = canvasHold;
  }, [canvasHold]);

  const handleAIProposal = useCallback(
    (response: AIGenerateResponse) => {
      if (!canvasReady) return;
      // Nothing is placed on a held canvas, and nobody could decide on it there.
      if (canvasHoldRef.current) {
        toast.error(proposalWhileHeldText(canvasHoldRef.current));
        return;
      }
      // A proposal is reviewed on the live canvas, so a version on screen goes first:
      // placed over it, the ghosts would be lost at its Exit with the bar left
      // standing (issue #2228). In one commit of its own, so the live canvas is back
      // before anything is added to it.
      flushSync(() => endVersionViewRef.current());
      // Reject any stale proposal before rendering the new one. Its ghost nodes go,
      // so the pending proposal goes with them (issue #1948): a new proposal that is
      // then discarded below must not leave the old one's bar and commit dialog
      // standing over a canvas that no longer shows it.
      rejectProposalNodes();
      setPendingProposal(null);

      const missing = response.devices.filter((d) => !d.device);
      if (missing.length > 0) {
        toast.error(
          `AI proposal is missing resolved devices for ${missing.length} role(s); discarding`
        );
        return;
      }

      // Skip any resolved device that is already on the canvas; the resolver
      // cannot see the canvas and could pick a device the user just dropped.
      const canvasDeviceIdSet = collectCanvasDeviceIds(useTopologyStore.getState().nodes);
      const duplicates = response.devices.filter(
        (d) => d.device && canvasDeviceIdSet.has(d.device.id)
      );
      if (duplicates.length > 0) {
        toast.error(
          `AI picked ${duplicates.length} device(s) already on the canvas; proposal discarded`
        );
        return;
      }

      const roleToNodeId = new Map<string, string>();
      const baseX = 200;
      const baseY = 200;
      const stepX = 220;

      response.devices.forEach((proposed, idx) => {
        const resolved = proposed.device as Device;
        const nodeId = genId();
        const node: Node<DeviceNodeData> = {
          id: nodeId,
          type: "deviceNode",
          position: { x: baseX + idx * stepX, y: baseY },
          data: {
            device: resolved,
            label: resolved.name,
            topologyType: resolved.topology_type,
            isProposal: true,
          },
        };
        addDeviceNode(node);
        roleToNodeId.set(proposed.role, nodeId);
      });

      // Network elements (issue #632): one ghost networkElementNode per
      // proposed element, placed in a row below the devices. Role goes into
      // the SAME roleToNodeId map as devices (D1: roles are unique across
      // both), so the edge loop below needs no element-specific branch; a
      // dangling role (e.g. a rejected element_to_element pair that somehow
      // slipped through) is simply skipped like any other unresolved role.
      const elementRowY = baseY + stepX;
      (response.elements ?? []).forEach((proposed, idx) => {
        const nodeId = genId();
        const node: Node<NetworkElementNodeData> = {
          id: nodeId,
          type: "networkElementNode",
          position: { x: baseX + idx * stepX, y: elementRowY },
          data: {
            element: {
              id: genId(),
              element_type: proposed.element_type as NetworkElementType,
              label: proposed.label,
              attrs: proposed.attrs ?? {},
            },
            isProposal: true,
          },
        };
        addDeviceNode(node);
        roleToNodeId.set(proposed.role, nodeId);
      });

      response.edges.forEach((edge) => {
        const sourceId = roleToNodeId.get(edge.source_role);
        const targetId = roleToNodeId.get(edge.target_role);
        if (!sourceId || !targetId) return;
        // No port fields here even for a device-to-element edge: the
        // committer picks the device-side port on accept (D2), and the
        // store's addEnrichedEdge normalizes direction so the device lands
        // as source regardless of which role came first in the response.
        addEnrichedEdge(
          { source: sourceId, target: targetId, sourceHandle: null, targetHandle: null },
          { layer: edge.layer as EdgeLayerType, isProposal: true }
        );
      });

      setPendingProposal(response);
    },
    [canvasReady, addDeviceNode, addEnrichedEdge, rejectProposalNodes]
  );

  const handleProposalAccept = useCallback(() => {
    setShowAICommit(true);
  }, []);

  const handleProposalModify = useCallback(() => {
    // Keep the ghost nodes/edges visible so the user can edit them manually.
    // Accepting them becomes an implicit part of saving the topology.
    // Issue #2169: the planner picks from every device this admin can see, so a
    // device the palette marks is left out here, as a drop of it is refused.
    // Accept is not judged: it books the admin's own reservation.
    const proposed = nodes.filter((n) => n.data?.isProposal);
    const refused = proposed.flatMap((n) => {
      if (!isDeviceNode(n)) return [];
      const { device } = n.data as DeviceNodeData;
      return ownerAccess.refuses(device.id) ? [{ nodeId: n.id, name: device.name }] : [];
    });
    acceptProposalNodes(new Set(refused.map((r) => r.nodeId)));
    setPendingProposal(null);
    if (refused.length > 0) {
      toastErrorUntilDismissed(
        ownerCannotSeeProposedText(ownerAccess.ownerName, refused.map((r) => r.name)),
        { className: BREAK_ANYWHERE_CLASS },
      );
    }
    if (refused.length === 0 || refused.length < proposed.length) {
      toast("Proposal accepted for editing");
    }
  }, [acceptProposalNodes, nodes, ownerAccess]);

  const handleProposalReject = useCallback(() => {
    rejectProposalNodes();
    setPendingProposal(null);
  }, [rejectProposalNodes]);

  const handleSave = async () => {
    // Issue #1315: the disabled button is not the only guard; never PUT a
    // canvas that was not loaded for this id, nor start a Save from a version's view.
    if (!id || !canvasReady || previewVersion !== null) return;
    await saveNaming(baseRevisionRef.current);
  };

  // A plain Save naming `expectedRevision` as its precondition (TOPO-UI-37): the
  // revision the canvas on screen was read at, or, from the refused Save's
  // Overwrite, the revision cabling answered as stored. Every landing that sets
  // canvasReady sets baseRevisionRef first, so a ready canvas always has one.
  // Answers whether the canvas this Save sent is the stored one and still the one on
  // screen; a failure has been said by then.
  const saveNaming = async (expectedRevision: number | null): Promise<boolean> => {
    if (!id || !canvasReady || expectedRevision === null) return false;
    const trimmed = description.trim();
    // Issue #1887 (TOPO-UI-37): the answer to this Save, taken or refused,
    // changes the editor and the cached topology only when no landing (a
    // Restore, a Reload) replaced the canvas on screen while the Save was out.
    // canvasLandingRef is the one record of landings. The guard is asked fresh
    // each time: useUpdateTopology asks it before its cache write and this page
    // asks it again once mutateAsync resolves. A landing between the two makes
    // the page leave the answer alone; the cache entry the hook wrote is then
    // repaired by the topologies the Save reads again.
    const landingAtSend = canvasLandingRef.current;
    const adoptsAnswer = () => canvasLandingRef.current === landingAtSend;
    let adopted: boolean;
    try {
      const saved = await updateTopology.mutateAsync({
        id,
        // Dynamic placeholders never persist into the parent topology.
        canvas_data: persistableCanvas,
        expected_revision: expectedRevision,
        ...(trimmed ? { description: trimmed } : {}),
        adoptsAnswer,
      });
      adopted = adoptsAnswer();
      if (adopted) {
        // The canvas on screen is the one this Save stored. After a landing,
        // the landing's revision stays what the next Save names.
        baseRevisionRef.current = saved.revision;
        setTopologyChanged(null);
        // Issue #1653 review: while a Restore is in flight the page compares
        // the canvas on screen with storedBeforeRestore, not with the query
        // cache, so the canvas this Save stored becomes that baseline. Outside
        // a Restore this changes nothing: the mutation's own cache update is
        // what reads clean.
        setStoredBeforeRestore((s) => (s ? { canvas: saved.canvas_data ?? null } : s));
      }
    } catch (err) {
      // Issue #1813: the topology was written after this canvas was read. The
      // dialog offers Reload or Overwrite; nothing was stored, so the canvas
      // and what it is compared with stay as they are (TOPO-UI-24). Issue
      // #1887: once a landing replaced the canvas this Save sent, the dialog
      // would offer Overwrite with a canvas the Save never sent, so a toast
      // says the Save stored nothing instead.
      const changed = topologyChangedDetail(err);
      if (changed) {
        if (adoptsAnswer()) {
          flushSync(() => {
            endViewForRefusedSaveRef.current();
            setTopologyChanged({ currentRevision: changed.current_revision });
          });
        } else toast.error(SAVE_REFUSED_AFTER_LANDING_TEXT);
        return false;
      }
      // Any other failure: the mutation's onError already surfaced it as a
      // toast. Swallow here so the success path below does not run and the
      // rejection does not dangle as an unhandled promise. A refused Save's
      // dialog stays open after a failed Overwrite, offering it again.
      return false;
    }
    // The Save was stored with this description either way, so it is reported,
    // and the field is cleared only while it still holds the text this Save
    // sent: it stays editable while the Save is out, and text typed since then
    // was not stored.
    setDescription((d) => (d.trim() === trimmed ? "" : d));
    if (dynamicPrefill.length > 0) {
      // Owner's call on #472: placeholders are ephemeral, but a save must not
      // silently drop planning work on the next reload.
      toast.success("Topology saved. Dynamic placeholders are not saved; reserve to keep them");
    } else {
      toast.success("Topology saved");
    }
    // Issue #1887: the routing check below reads the stored topology and names
    // the nodes of the canvas this Save sent; after a landing neither is the
    // canvas on screen, so the route problems are left as the landing set them.
    if (!adopted) return false;
    // Not awaited: it can take as long as inventory takes, and Save and reserve opens
    // the form on this answer (issue #2343).
    void checkSavedRoutes(id);
    return true;
  };

  const checkSavedRoutes = async (topologyId: string) => {
    // The answer is about the canvas this Save stored, so it says and marks nothing once
    // a newer Save was stored or a landing (a Restore, a Reload) replaced that canvas.
    const check = ++routeCheckRef.current;
    const landing = canvasLandingRef.current;
    const isCurrent = () => routeCheckRef.current === check && canvasLandingRef.current === landing;
    // ADR 0014 phase 2 (issue #34), E5: a plain topology save never gates on
    // routing intent (only a fork save/create does), so this is the only
    // place a standalone topology's `data.l3` problems ever surface. Fires
    // only when the canvas actually carries intent (canvas_has_l3 on the
    // backend, mirrored client-side here) so a topology with none never pays
    // for the extra request or the inventory round trips it makes server-side.
    // Never awaited into the save's own try/catch above: a validate failure
    // must not make the save itself look like it failed.
    if (canvasHasL3Intent(persistableCanvas.nodes)) {
      try {
        const result = await validateTopology(topologyId);
        if (!isCurrent()) return;
        // Review fix F4: resolve against persistableCanvas.nodes, the exact
        // canvas this validate call sent, not whatever `nodes` holds by the
        // time this promise settles.
        setRouteProblems(resolveRouteProblems(result.invalid_routes, persistableCanvas.nodes));
        // Review fix F1: the toast's count and named entries are BLOCKING
        // problems only; an l3_duplicate_route-only result produces no toast
        // (it never made `valid` false server-side either).
        const blocking = result.invalid_routes.filter(isBlockingRouteProblem);
        if (blocking.length > 0) {
          const names = blocking.slice(0, 3).map((r) => routeProblemLabel(r, persistableCanvas.nodes));
          // Each label holds its device name isolated (routeProblemLabel, issue #1854).
          toast.error(
            `Routing intent has ${blocking.length} problem${blocking.length === 1 ? "" : "s"}: ${names.join(", ")}`,
            { className: BREAK_ANYWHERE_CLASS },
          );
        }
      } catch (err) {
        // Best-effort: a failed validate call must not make a successful
        // save look like it failed. The stale routeProblems (if any) is
        // left as-is rather than cleared, since we do not know whether the
        // problems it named still apply. The one case worth naming (ADR
        // 0014 Decision 5): the inventory-outage 503 the L3 pass fails
        // closed with.
        if (isCurrent() && forkL3ConfigUnavailableDetail(err)) {
          toast.error("Could not verify routing intent: inventory unavailable");
        }
      }
    } else {
      setRouteProblems([]);
    }
  };

  // Issue #2343 (TOPO-UI-9): a booking takes its devices from the form and its lines and
  // routes from the topology as stored, so the form opens only while the person's canvas
  // and the stored one agree on all of them (`bookingDiffers`). Compared with the stored
  // canvas itself, not `unsavedBaseline`: while a Restore is in flight a booking already
  // gets the restored one.
  const canvasIsBookable = () => !bookingDiffers(topology?.canvas_data, persistableCanvas);

  // TOPO-EDIT-1, so no save is offered that cabling would refuse. While the account is
  // not read yet the save is offered, and cabling judges it.
  const maySaveTopology =
    !editorUser || editorUser.id === topology?.created_by || isAdminRole(editorUser.role);

  const handleSaveAndReserve = async () => {
    // A Save that was out when the question opened may have settled it.
    const stored = canvasIsBookable() || (await saveNaming(baseRevisionRef.current));
    setReserveStep(stored ? "form" : "closed");
  };

  // Whether the clone question also says to reload: not when the Reserve button's own test
  // of a line (`isInvalidLine`) finds one in the stored canvas.
  const reloadHelps = () =>
    isReservableAsSaved(topology?.canvas_data) &&
    !(topology?.canvas_data?.edges ?? []).some(isInvalidLine);

  // The way on for a person who may not save: a topology of their own holding this
  // canvas. Cabling's clone copies the stored canvas, so this one is saved over it.
  const handleCloneToReserve = async () => {
    if (!id || !topology) return;
    const name = cloneNameOf(topology.name);
    let clone: TopologyDetail;
    try {
      clone = await cloneTopology.mutateAsync({ id, name });
    } catch {
      // The mutation's onError said why.
      setReserveStep("closed");
      return;
    }
    try {
      await updateTopology.mutateAsync({
        id: clone.id,
        canvas_data: persistableCanvas,
        expected_revision: clone.revision,
        ...(description.trim() ? { description: description.trim() } : {}),
      });
    } catch {
      setReserveStep("closed");
      toastErrorUntilDismissed(clonedWithoutCanvasText(name, ownsCanvas()), { className: BREAK_ANYWHERE_CLASS });
      return;
    }
    if (!ownsCanvas()) return;
    toast.success(clonedToReserveText(name, dynamicPrefill.length > 0), {
      className: BREAK_ANYWHERE_CLASS,
    });
    // Nothing is at stake: the clone holds this canvas.
    unsavedGuard.allowNextNavigation();
    navigate(`/topology/${clone.id}`);
  };

  // Asked by the form right before it books: the topology may have been saved elsewhere
  // since this page read it, so it is read again, past the cache and any read already
  // out. A canvas that differs goes back to the question, and an unread one books
  // nothing. A save that lands between this read and the booking is not seen. The answer
  // for a form closed meanwhile says and changes nothing: the topology may have been saved
  // from here since, and an older read must not replace that one in the cache.
  const savedTopologyIsBookable = async (isAwaited: () => boolean): Promise<boolean> => {
    if (!id) return true;
    let saved: TopologyDetail;
    try {
      saved = await forTheAccountSignedIn(() => fetchTopology(id));
    } catch {
      if (isAwaited()) toast.error(SAVED_TOPOLOGY_UNREAD_TEXT);
      return false;
    }
    if (!isAwaited()) return false;
    if (!bookingDiffers(saved.canvas_data, persistableCanvas)) return true;
    queryClient.setQueryData(["topologies", id], saved);
    setReserveStep("question");
    return false;
  };

  // Live-edit commit (ADR 0006 Decision 6): re-point the reservation's device
  // set for any device newly drawn onto the canvas, THEN reconcile the
  // reservation's FORK against the canvas. Ordering is load-bearing (issue
  // #701): cabling's fork endpoint-membership check 409s a save whose canvas
  // names a device outside the reservation's device set, and reservations
  // computes that set from the reservation row at call time, so a device
  // drawn onto the canvas must join the reservation BEFORE the save runs, or
  // the very first commit that adds it would be refused. A removed device is
  // the opposite ordering and stays there: the device-set PATCH for a
  // removal runs AFTER a successful save, because PATCH-remove prunes wiring
  // off the SAVED intended set (docs/design/0006-fork-reconcile-and-as-built.md),
  // never the draft canvas, so pruning before the save would prune against a
  // set that has not yet caught up with this canvas. The fork save replaces
  // the old parent-topology PUT: it appends a fork version and leaves the
  // parent's TopologyVersion history byte-for-byte unchanged.
  // Blocked when the validator reports any invalid edge, including chosen
  // ports with no cable between them (issue #1007). The fork save itself does
  // not refuse such an edge: it builds nothing for it and still answers 200,
  // naming it in `constrained_edges_skipped`, which the save toast lists (a
  // cable removed between the validation and the save lands there).
  const handleCommitToReservation = useCallback(async () => {
    if (!reservationId) return;
    // LiveEditBar disables the Commit button until forkLoaded, but a
    // keyboard activation or a programmatic trigger could still reach this
    // handler in the hydration window (fork fetched, hydrateAndLoadCanvas
    // not yet finished). The store holds no nodes until forkLoaded flips, so
    // committing now would save an empty canvas as a new fork version
    // (releasing any wiring the fork already holds) and then PATCH an empty
    // device_ids, which the reservations schema 422s. Guard here too, before
    // computing device sets, so the disabled button is defense in depth
    // rather than the only guard.
    if (!forkLoaded) {
      toast.error("The reservation fork is still loading; try again in a moment");
      return;
    }
    // The bar offers no Commit then (issue #2241): the canvas is a version's, or is
    // about to be replaced by the restored one, or may be older than the stored draft.
    if (isHistoryViewActive || isHeldByRestore) return;
    if (hasInvalidEdges) {
      toast.error("Fix unreachable edges before committing");
      return;
    }
    // Issue #1319: the device-set union below needs the reservation's own
    // current set. Without it (still loading, or the read failed) the union
    // would start from nothing, every canvas device would count as added, and
    // the pre-save PATCH would drop the devices not yet removed from the
    // canvas. Fail closed: no PATCH, no fork save.
    if (!liveReservation) {
      toast.error(
        reservationStatus === "not-owner"
          ? NOT_OWNER_COMMIT_TEXT
          : reservationStatus === "failed"
            ? RESERVATION_UNREAD_COMMIT_TEXT
            : "The reservation is still loading; try again in a moment",
      );
      return;
    }
    // TanStack Query would keep its requests back until the network returns, with no
    // word, and the canvas would be held until then. This is the state it goes by, so
    // nothing it would have sent is refused.
    if (!onlineManager.isOnline()) {
      toastErrorUntilDismissed(OFFLINE_COMMIT_TEXT, { id: OFFLINE_COMMIT_TOAST_ID });
      return;
    }
    const currentDeviceIds = liveReservation.device_ids;
    const addedDeviceIds = allDeviceIds.filter((deviceId) => !currentDeviceIds.includes(deviceId));
    // Each device of this canvas as the canvas draws it: a refusal that names
    // devices by id is written with these (issues #1939, #2152).
    const canvasLabels = new Map(
      persistableCanvas.nodes
        .filter(isDeviceNode)
        .map((node) => [(node.data as DeviceNodeData).device.id, nodeDisplayName(node)]),
    );
    // A device the canvas no longer draws is named by what the page read of it.
    const nameOf = (deviceId: string) =>
      canvasLabels.get(deviceId) ?? takenOffNames.nameOf(deviceId);
    dismissDeviceSetAfterSave();
    toast.dismiss(OFFLINE_COMMIT_TOAST_ID);
    toast.dismiss(COMMIT_MAY_BE_STORED_TOAST_ID);
    setIsCommitting(true);
    // The PATCH names the whole set, so each one starts from the set as it is booked
    // now: a device added elsewhere since the page read the reservation stays (#2320).
    const readBooked = () =>
      readReservationDeviceIds(queryClient, reservationId, reservationReadAs(editorUser) ?? undefined);
    try {
      // Only what the person took off the canvas leaves the reservation, never a booked
      // device the canvas did not hold (TOPO-UIFORK-17, issue #2320).
      let removedDeviceIds: string[];
      let unread = COMMITTED_CANVAS_UNREAD_TEXT;
      try {
        removedDeviceIds = await canvasDevicesHeld.takenOff(liveReservation, allDeviceIds, () => {
          unread = RESERVATION_UNREAD_COMMIT_TEXT;
          return readReservationAgain(
            queryClient,
            reservationId,
            reservationReadAs(editorUser) ?? undefined,
          );
        });
      } catch {
        toast.error(unread);
        return;
      }
      // An empty device set is refused (RES-PATCH-6): said before the save, so the
      // canvas is not stored without it.
      if (allDeviceIds.length === 0 && removedDeviceIds.length === currentDeviceIds.length) {
        toast.error(NO_DEVICE_COMMIT_TEXT);
        return;
      }
      if (addedDeviceIds.length > 0) {
        // A pure add: union with the current set so a device the user has not
        // yet removed from the canvas is never dropped early. A PATCH failure
        // here must block the save outright, since saving now would still 409.
        let booked: string[];
        try {
          booked = await readBooked();
        } catch {
          toast.error(RESERVATION_UNREAD_COMMIT_TEXT);
          return;
        }
        try {
          await updateReservation.mutateAsync({
            id: reservationId,
            data: { device_ids: [...new Set([...booked, ...allDeviceIds])] },
          });
          canvasDevicesHeld.added(addedDeviceIds);
        } catch (err) {
          // They may be booked all the same: taking one off the canvas again takes it off
          // the reservation, whose set is read again for that.
          if (!knownUnchanged(responseStatus(err))) {
            canvasDevicesHeld.added(addedDeviceIds);
            void readBooked().catch(() => undefined);
          }
          // A window conflict names each refused device, as the canvas draws
          // it, and when it is free again (issue #1939); for one the canvas does
          // not hold the lookup answers nothing and the toast says so in words,
          // never with its id (issue #2140, `windowConflictLines`).
          toastReservationSaveFailure(
            err,
            "Failed to update the reservation's device set",
            nameOf,
            COMMIT_WITHOUT_NEW_DEVICES_TEXT,
          );
          return;
        }
      }

      let result: ForkSaveResult;
      try {
        result = await saveFork.mutateAsync({
          reservationId,
          canvasData: persistableCanvas,
        });
      } catch (err) {
        // A structured 409 (cross-reservation port claim) opens the conflict
        // dialog and keeps the drawing so the user can rework it. A
        // fork_device_not_member 409 (a device the PATCH above could not add,
        // or a race with a concurrent removal) names the offending devices.
        // ADR 0014 (issue #34): an l3_intent_invalid 409 renders the same
        // per-row reasons the Routing panel already knows how to show (E4/E5
        // page state); an l3_intent_malformed 422 means the canvas carried a
        // shape the server refused outright (the panel should make this
        // impossible to produce, so it is surfaced rather than swallowed); an
        // l3_config_unavailable 503 means the gate itself could not run.
        // With no answer, or one that does not say what became of the save, the
        // server may still store it (TOPO-UIFORK-19).
        // Any other error (a plain 409 for a non-ACTIVE or ARCHIVED fork, a
        // save the server gave up as too late) toasts generically.
        const conflict = forkConflictDetail(err);
        const notMember = forkDeviceNotMemberDetail(err);
        const l3Invalid = forkL3IntentInvalidDetail(err);
        const l3Malformed = forkL3IntentMalformedDetail(err);
        const l3Unavailable = forkL3ConfigUnavailableDetail(err);
        if (conflict) {
          setSaveConflict(conflict);
        } else if (notMember) {
          toast.error(
            `These devices are not part of the reservation: ${notMember.device_ids
              .map((deviceId) => {
                const name = canvasLabels.get(deviceId);
                return name === undefined ? UNKNOWN_DEVICE_LABEL : isolated(name);
              })
              .join(", ")}`,
            { className: BREAK_ANYWHERE_CLASS },
          );
        } else if (l3Invalid) {
          // Review fix F4: resolve against persistableCanvas.nodes, the
          // exact canvas that was just sent to the fork save. Review fix
          // F1: the toast count is blocking entries only.
          setRouteProblems(resolveRouteProblems(l3Invalid.invalid_routes, persistableCanvas.nodes));
          const count = l3Invalid.invalid_routes.filter(isBlockingRouteProblem).length;
          toast.error(`Routing intent refused: ${count} problem${count === 1 ? "" : "s"}`);
        } else if (l3Malformed) {
          toast.error(
            `Routing intent malformed: ${routingSentence(
              detailText(l3Malformed.message, "no reason given"),
              canvasNodeLabel(persistableCanvas.nodes.find((n) => n.id === l3Malformed.node_id)),
            )}`,
            { className: BREAK_ANYWHERE_CLASS },
          );
        } else if (l3Unavailable) {
          toast.error("Could not verify routing intent: inventory unavailable");
        } else if (forkWriteMayBeStored(err)) {
          autosave.storedIsUnknown();
          toastErrorUntilDismissed(COMMIT_MAY_BE_STORED_TEXT, {
            id: COMMIT_MAY_BE_STORED_TOAST_ID,
          });
        } else {
          // Issue #1406: a structured body none of the narrowers above
          // accepted (a port-claim 409 whose fields are not in shape among
          // them) lands here. Its `message` is shown only when it is a
          // non-blank string, bounded like any other detail; everything else
          // is the plain detail or the fixed fallback. The drawing is never
          // touched on this path.
          const fallback = errorDetail(err, "Failed to save the reservation fork");
          const detail = responseDetail(err);
          const objectMessage =
            detail && typeof detail === "object" && !Array.isArray(detail)
              ? (detail as { message?: unknown }).message
              : undefined;
          toast.error(
            typeof objectMessage === "string" ? detailText(objectMessage, fallback) : fallback,
          );
        }
        return;
      }

      // The reconcile captured this canvas, the one it was sent: no draft of it is owed.
      autosave.markClean(persistableCanvas);
      canvasDevicesHeld.committed(allDeviceIds, removedDeviceIds);
      setDraftOfVersion(result.version_number);
      // A successful save means any prior routing-intent refusal no longer
      // applies to what is now on the fork (issue #34): clear rather than
      // leave a stale red badge/reason line from before this commit.
      setRouteProblems([]);
      // Issue #1066: the save re-judged every port-constrained line on the
      // canvas it just stored; its skipped list replaces the no_port_path
      // verdicts (an edit since the last PUT may have fixed or broken one).
      setServerEdgeProblems((current) =>
        applySkippedConstrainedEdges(current, result.constrained_edges_skipped),
      );
      // Issue #1007: a line the save could not wire on its chosen ports is
      // named in the toast by device name, and such a toast stays until
      // dismissed so the warning is not lost to the auto-hide timer.
      // Issue #1784: each device is named as the canvas draws it
      // (nodeDisplayName), so one stored with no name reads "Unnamed device".
      // Built with Object.fromEntries, which defines each entry, so a device
      // id named like an inherited member is an own key (issue #1772).
      // Issue #2140: the released and built lists name devices from the same
      // map, which also holds the fork's devices as stored before this save,
      // so a line released with a device the save took off still has a name.
      const deviceLabels = forkSaveDeviceLabels(
        Object.fromEntries([
          ...removedDeviceIds.flatMap((deviceId) => {
            const name = takenOffNames.nameOf(deviceId);
            return name === undefined ? [] : [[deviceId, name]];
          }),
          ...canvasLabels,
        ]),
        fork?.canvas_data?.nodes,
      );
      const hasSkippedLines = (result.constrained_edges_skipped?.length ?? 0) > 0;
      toast.custom(
        (t) => (
          <ForkSaveResultToast
            result={result}
            deviceLabels={deviceLabels}
            onDismiss={() => toast.dismiss(t.id)}
          />
        ),
        hasSkippedLines ? { duration: Infinity } : undefined,
      );
      // Take the removed devices off now that the save is durable. A failure here
      // must not be reported as a failed save, it gets its own message: the
      // devices still on the reservation, why, and what to do (issue #2240).
      if (removedDeviceIds.length > 0) {
        try {
          const booked = await readBooked();
          const kept = booked.filter((deviceId) => !removedDeviceIds.includes(deviceId));
          if (kept.length < booked.length) {
            await updateReservation.mutateAsync({ id: reservationId, data: { device_ids: kept } });
          }
          canvasDevicesHeld.committed(allDeviceIds, []);
        } catch (err) {
          toastDeviceSetAfterSave(err, removedDeviceIds, nameOf);
        }
      }
    } finally {
      setIsCommitting(false);
    }
  }, [
    reservationId,
    forkLoaded,
    isHistoryViewActive,
    isHeldByRestore,
    hasInvalidEdges,
    liveReservation,
    reservationStatus,
    saveFork,
    autosave,
    persistableCanvas,
    updateReservation,
    allDeviceIds,
    fork,
    takenOffNames,
    canvasDevicesHeld,
    queryClient,
    editorUser,
  ]);

  // A rename and a route's row write to the canvas when their field loses the focus. A
  // click that moves none (`element.click()`) leaves the field open, so a Commit, a fork
  // version's preview, and a diff leave it first, and then act in the render that follows,
  // whose canvas has the text (TOPO-UIFORK-18): the refs below hold that render's handlers.
  // A Restore needs no such call: its confirm dialog takes the focus.
  const leaveOpenField = useCallback(() => {
    const field = document.activeElement;
    if (field instanceof HTMLInputElement && canvasAreaRef.current?.contains(field)) {
      flushSync(() => field.blur());
    }
  }, []);
  const commitRef = useRef(handleCommitToReservation);
  const forkPreviewRef = useRef(forkPreview);
  useLayoutEffect(() => {
    commitRef.current = handleCommitToReservation;
    forkPreviewRef.current = forkPreview;
  });
  const handleCommitPressed = useCallback(() => {
    leaveOpenField();
    // Counted until its last request is answered, leaving the page included, so
    // the editor opened again reads the fork as the Commit left it.
    void trackForkWrite(reservationId!, commitRef.current());
  }, [leaveOpenField, reservationId]);
  const startForkPreview = useCallback<typeof forkPreview.startPreview>(
    (version) => {
      leaveOpenField();
      forkPreviewRef.current.startPreview(version);
    },
    [leaveOpenField],
  );
  const startForkDiff = useCallback<typeof forkPreview.startDiff>(
    (base, compare) => {
      leaveOpenField();
      forkPreviewRef.current.startDiff(base, compare);
    },
    [leaveOpenField],
  );

  const handleCancelLiveEdit = useCallback(() => {
    navigate("/reservations");
  }, [navigate]);

  const handlePreviewVersion = useCallback(
    async (version: TopologyVersion) => {
      if (!id || !ownsCanvas()) return;
      // Invalidate any hydration still in flight for a prior preview request,
      // so an earlier version's slow fetch can never win a race against this
      // one and clobber the canvas it just finished loading.
      const token = ++previewRequestRef.current;
      loadingPreviewRef.current = token;
      try {
        const resp = await apiClient.get<TopologyVersionDetail>(
          `/cabling/topologies/${id}/versions/${version.id}`,
        );
        const canvas = resp.data.canvas_data;
        if (!canvas) {
          toast.error("Version has no canvas data");
          return;
        }
        // Route through hydrateAndLoadCanvas (issue #627), not a raw
        // loadCanvas: a version's canvas_data comes straight off the server
        // and can carry thin nodes (`{ device: { id } }` with no name or
        // topology_type), exactly like the fork-history preview this
        // mirrors. Hydration is async, so guard the eventual loadCanvas (and
        // the previewVersion flip below) with the token: if this request has
        // since been superseded or exited, its result must be dropped.
        await hydrateAndLoadCanvas(canvas, (hydrated) => {
          if (previewRequestRef.current !== token) return;
          // The canvas Exit puts back: the one preserved by a preview already
          // on screen, else the live canvas as it is now, read from the store
          // as this preview lands. Kept only here: set before the fetch, a
          // failed fetch left it behind with no preview on screen, and the
          // next preview then reused it, so Exit dropped every edit made in
          // between. Read here, not at the click: the live canvas stays
          // editable while the version loads, and an edit made then was lost
          // on Exit. No other canvas can land between the click and here, as
          // every other write bumps the token.
          const live = useTopologyStore.getState();
          // Issue #1342: the version's canvas, the canvas kept for Exit, and
          // the preview itself commit in one render. The canvas store
          // re-renders the page on its own, so a preview set apart from the
          // load left a render with the version on screen and no preview,
          // which read the version as an unsaved edit: a navigation in that
          // render was held (released with no navigation before #1660; it now
          // goes once the page reads clean), and the guard armed for nothing.
          flushSync(() => {
            setPreservedBeforePreview(
              preservedBeforePreview ?? {
                nodes: live.nodes,
                edges: live.edges,
                selectedEdgeLayer: live.selectedEdgeLayer,
              },
            );
            setPreviewVersion(version);
            // Round-2 review G2 (issue #34): a Preview swaps in a DIFFERENT
            // canvas than whatever the last L3 validation result was computed
            // against; that result must not survive onto this one.
            loadCanvasAndClearRouteProblems(previewCanvasOf(hydrated));
          });
        });
      } catch {
        toast.error("Failed to load version");
      } finally {
        if (loadingPreviewRef.current === token) loadingPreviewRef.current = null;
      }
    },
    [id, ownsCanvas, preservedBeforePreview, loadCanvasAndClearRouteProblems],
  );

  const endPreview = useCallback(() => {
    if (preservedBeforePreview) {
      // Round-2 review G2 (issue #34): the preview's own (possibly stale,
      // possibly never-computed) routing state must not survive back onto
      // the restored live canvas either.
      loadCanvasAndClearRouteProblems(preservedBeforePreview);
    }
    setPreservedBeforePreview(null);
    setPreviewVersion(null);
  }, [preservedBeforePreview, loadCanvasAndClearRouteProblems]);

  const handleExitPreview = useCallback(() => {
    // Invalidate any preview hydration still in flight before restoring the
    // preserved canvas, so a late result cannot land after exit (issue #627).
    previewRequestRef.current += 1;
    endPreview();
  }, [endPreview]);

  const exitForkHistoryView = forkPreview.exit;
  useEffect(() => {
    endVersionViewRef.current = () => {
      if (previewVersion !== null) handleExitPreview();
      if (isHistoryViewActive) exitForkHistoryView();
    };
    endViewForRefusedSaveRef.current = () => {
      // Only a version still loading is dropped: a Restore holding the token was asked
      // for, and its canvas still lands.
      if (loadingPreviewRef.current === previewRequestRef.current) previewRequestRef.current += 1;
      if (previewVersion !== null) endPreview();
    };
  }, [previewVersion, handleExitPreview, endPreview, isHistoryViewActive, exitForkHistoryView]);

  // THE way a stored topology replaces the canvas on screen after the load (a Restore,
  // the refused Save's Reload). The canvas and the revision it was read at are one unit:
  // both are set here, and nothing kept from before outlives them, so no canvas from an
  // older revision can come back (Exit) or be sent (Overwrite) under the new one, which
  // would replace another person's change with no refusal (TOPO-UI-37, issue #2241). In
  // one render (issue #1342), so none compares the stored canvas with the canvas it
  // replaces, or the preview's kept canvas with the stored one.
  const landStoredCanvas = useCallback(
    (canvas: CanvasData, revision: number) => {
      baseRevisionRef.current = revision;
      canvasLandingRef.current += 1;
      flushSync(() => {
        setPreservedBeforePreview(null);
        setPreviewVersion(null);
        setStoredBeforeRestore(null);
        setTopologyChanged(null);
        // Round-2 review G2 (issue #34): the same clear as Preview/Exit applies.
        loadCanvasAndClearRouteProblems(canvas);
      });
    },
    [loadCanvasAndClearRouteProblems],
  );

  // A stored topology a Restore put in place goes on screen (issue #1653): through
  // the same hydration as the initial load, so the restored canvas is the canvas a
  // reload would show. Used for a Restore's answer and, after a lost answer, for
  // the topology read again when it holds the restored version's canvas (issue
  // #1813). Answers what is on screen; `restoreLandingText` says it.
  const landRestoredTopology = useCallback(
    async (updated: TopologyDetail): Promise<RestoreLanding> => {
      // Invalidate any preview hydration still in flight before loading the
      // restored canvas, so a late preview result cannot land after it
      // (issue #627). The restore takes its own token: its hydration is
      // async too, and one that resolves after a later preview or exit is
      // dropped the same way (issue #1653).
      const token = ++previewRequestRef.current;
      let landed = false;
      if (updated.canvas_data) {
        await hydrateAndLoadCanvas(updated.canvas_data, (hydrated) => {
          if (previewRequestRef.current !== token) return;
          landed = true;
          landStoredCanvas(hydrated, updated.revision);
          toastLeftOutProposal(updated.canvas_data, "topology");
        });
      }
      // A restore whose landing was dropped (a preview or Exit came first) or
      // whose answer carried no canvas loaded nothing: any preview and the
      // canvas kept for its Exit stay as they are, and the next Save names the
      // revision the screen was read at, which cabling then refuses
      // (TOPO-UI-37).
      if (landed) return "landed";
      return updated.canvas_data ? "superseded" : "no-canvas";
    },
    [landStoredCanvas],
  );

  // A Restore that got no usable answer (no answer, an unreadable one, a 5xx,
  // a gateway 502 or 504) may have been stored (issue #1813, TOPO-UI-11): read
  // the topology and the version again. When the stored canvas is the
  // version's (a null canvas included), it goes on screen as a Restore's
  // answer would; when it is not, the restore was not stored when read, but
  // may still be (cabling may commit it after this read), so the screen is
  // kept; when either read fails, the restore may have happened. Either way
  // the next Save, naming the revision the screen was read at, is refused if
  // the restore was stored (TOPO-UI-37).
  const recheckLostRestore = useCallback(
    async (versionId: string): Promise<RestoreLanding | "not-taken" | "unknown"> => {
      if (!id) return "unknown";
      let stored: TopologyDetail;
      let versionCanvas: unknown;
      try {
        [stored, versionCanvas] = await forTheAccountSignedIn(() =>
          Promise.all([
            queryClient.fetchQuery({
              queryKey: ["topologies", id],
              queryFn: () => fetchTopology(id),
              staleTime: 0,
            }),
            fetchVersion(id, versionId).then((v) => v.canvas_data),
          ]),
        );
      } catch {
        return "unknown";
      }
      if (sameJson(stored.canvas_data, versionCanvas)) {
        return landRestoredTopology(stored);
      }
      return "not-taken";
    },
    [id, queryClient, landRestoredTopology],
  );

  const handleRestoreConfirm = useCallback(
    async ({ description: desc, restoreName }: { description: string; restoreName: boolean }) => {
      if (!restoreTarget || !id || restoreLoadingRef.current) return;
      restoreLoadingRef.current = true;
      setRestoreLoading(true);
      setStoredBeforeRestore({ canvas: topology?.canvas_data ?? null });
      // Issue #1659: the dialog this restore was confirmed in. Its outcome
      // changes dialog state only while that dialog is still the open one.
      const target = restoreTarget;
      const dialog = restoreDialogRef.current;
      const ownDialogOpen = () => restoreDialogRef.current === dialog;
      try {
        const updated = await restoreVersion.mutateAsync({
          versionId: target.id,
          body: {
            ...(desc.trim() ? { description: desc.trim() } : {}),
            restore_name: restoreName,
          },
        });
        const landing = await landRestoredTopology(updated);
        if (ownDialogOpen()) closeRestoreDialog();
        toastRestoreLanding(landing, target.version_number);
      } catch (err) {
        const status = responseStatus(err);
        if (status === null || status >= 500) {
          // No usable answer: the route refuses only with a 4xx before it
          // writes, so this one may follow a stored restore (issue #1813).
          // The dialog reads Restoring... until the reads below are done.
          const outcome = await recheckLostRestore(target.id);
          if (outcome === "unknown") {
            toastErrorUntilDismissed(restoreAnswerLostText(target.version_number));
          } else if (outcome === "not-taken") {
            // Issue #1887: a long message asking for a check before the
            // next restore, so it stays until dismissed (CONVENTIONS, Toasts).
            toastErrorUntilDismissed(restoreNotTakenText(target.version_number));
          } else {
            if (ownDialogOpen()) closeRestoreDialog();
            toastRestoreLanding(outcome, target.version_number);
          }
          return;
        }
        const blocked = restoreBlockedDetail(err);
        const rows = (blocked ? listedBlockers(blocked) : []).map((r) => ({
          status: typeof r.status === "string" ? r.status : "",
          ...(typeof r.id === "string" ? { id: r.id } : {}),
          ...(typeof r.end_time === "string" ? { end_time: r.end_time } : {}),
          ...(typeof r.purpose === "string" ? { purpose: r.purpose } : {}),
          ...(typeof r.owner_name === "string" ? { owner_name: r.owner_name } : {}),
        }));
        if (rows.length > 0 && ownDialogOpen()) {
          setBlockingReservations(rows);
        } else if (rows.length > 0) {
          // Issue #1659: the dialog that would list the reservations is gone.
          toast.error(
            `Restore of v${target.version_number} refused: the topology is in use by ${rows.length} active reservation${rows.length === 1 ? "" : "s"}`,
          );
        } else {
          toast.error(errorDetail(err, "Restore failed"));
        }
      } finally {
        restoreLoadingRef.current = false;
        setRestoreLoading(false);
        setStoredBeforeRestore(null);
      }
    },
    [
      restoreTarget,
      id,
      topology,
      restoreVersion,
      closeRestoreDialog,
      landRestoredTopology,
      recheckLostRestore,
    ],
  );

  // The refused Save's Reload (TOPO-UI-37): read the topology and put its stored
  // canvas on screen, dropping the screen's changes. The read replaces the cached
  // topology, so what the guard compares and the canvas on screen are the same
  // stored canvas once it lands (TOPO-UI-24). A failed read keeps the dialog.
  const handleConflictReload = useCallback(async () => {
    if (!id || conflictBusy) return;
    setConflictBusy(true);
    try {
      const stored = await forTheAccountSignedIn(() =>
        queryClient.fetchQuery({
          queryKey: ["topologies", id],
          queryFn: () => fetchTopology(id),
          staleTime: 0,
        }),
      );
      const token = ++previewRequestRef.current;
      const land = (canvas: CanvasData) => {
        if (previewRequestRef.current !== token || !ownsCanvas()) return;
        landStoredCanvas(canvas, stored.revision);
        toastLeftOutProposal(stored.canvas_data, "topology");
      };
      if (stored.canvas_data) {
        await hydrateAndLoadCanvas(stored.canvas_data, land);
      } else {
        land({ nodes: [], edges: [] });
      }
    } catch (err) {
      toast.error(errorDetail(err, RELOAD_FAILED_FALLBACK));
    } finally {
      setConflictBusy(false);
    }
  }, [id, conflictBusy, queryClient, ownsCanvas, landStoredCanvas]);

  // The refused Save's Overwrite (TOPO-UI-37): the same Save, naming the
  // revision cabling answered as stored. A topology written again meanwhile is
  // refused again, and the dialog then holds the newer revision; any other
  // failure is the mutation's toast, and the dialog stays open.
  const handleConflictOverwrite = async () => {
    if (!topologyChanged || conflictBusy) return;
    setConflictBusy(true);
    try {
      await saveNaming(topologyChanged.currentRevision);
    } finally {
      setConflictBusy(false);
    }
  };

  if (isLoading) {
    return (
      <div className="flex items-center justify-center h-full">
        <p className="text-sm text-gray-400">Loading topology...</p>
      </div>
    );
  }

  // Issue #1315: a failed topology fetch in plain mode renders no canvas and
  // no write action, only the reason and the way back. Live edit is driven
  // by the fork, so it keeps its own loading path.
  if (!isLiveEdit && !topology && isError) {
    const notFound = isAxiosError(topologyError) && topologyError.response?.status === 404;
    return (
      <div className="flex flex-col items-center justify-center gap-3 h-full">
        <p role="alert" className="text-sm text-red-600">
          {notFound ? "Topology not found" : "Could not load this topology"}
        </p>
        <button
          onClick={() => navigate("/topology")}
          className="text-sm text-blue-600 hover:text-blue-800 px-2 py-1 rounded hover:bg-blue-50"
        >
          Back to topologies
        </button>
      </div>
    );
  }

  // Issue #2067: a failed fork read in live edit renders no canvas, no live
  // edit bar, and no editing chip, only the reason and the way back. A
  // reservation that ended without a fork (cancelled before it started, say)
  // has no as-built record; one that has not started yet, and any other
  // failure, is a load error with Retry.
  if (isLiveEdit && !fork && forkError) {
    const failure = forkLoadFailure(forkError, liveReservation, reservationStatus === "loading");
    if (failure !== "waiting") {
      return (
        <div className="flex flex-col items-center justify-center gap-3 h-full p-4">
          {failure === "no-as-built" ? (
            <p role="alert" className="text-sm text-gray-700">
              {NO_AS_BUILT_RECORD_TEXT}
            </p>
          ) : (
            <>
              {failure === "not-started" && (
                <p className="text-sm text-gray-700">{NOT_STARTED_TEXT}</p>
              )}
              <LoadError
                what="this reservation's topology"
                error={forkError}
                onRetry={() => void refetchFork()}
                retrying={forkFetching}
              />
            </>
          )}
          <button
            onClick={() => navigate("/reservations")}
            className="text-sm text-blue-600 hover:text-blue-800 px-2 py-1 rounded hover:bg-blue-50"
          >
            Back to reservations
          </button>
        </div>
      );
    }
  }

  // The fork is read, but which of its devices are booked is not (readHeldDeviceIds), so
  // its canvas is not shown: opened on a guess, it could be saved without one of them.
  if (heldReadFailure) {
    return (
      <div className="flex flex-col items-center justify-center gap-3 h-full p-4">
        <LoadError
          what="this reservation's devices"
          error={heldReadFailure.error}
          onRetry={() => {
            initializedRef.current = false;
            setHeldReadFailure(null);
          }}
        />
        <button
          onClick={() => navigate("/reservations")}
          className="text-sm text-blue-600 hover:text-blue-800 px-2 py-1 rounded hover:bg-blue-50"
        >
          Back to reservations
        </button>
      </div>
    );
  }

  // Closes the live edit's fork History panel, from its own close button or
  // the toolbar's History button alike (TOPO-UIFORK-7, issue #1908). Without
  // also exiting here, a preview or diff left active keeps the canvas locked
  // with the panel gone.
  const closeForkHistory = () => {
    forkPreview.exit();
    setShowHistory(false);
  };

  // Save, Save as Template, and Reserve Topology act on the person's canvas, which is
  // not the one on screen during a version preview, so they do nothing then and say why
  // (TOPO-UI-41): each handler returns, and these props are the held look and the reason.
  // `aria-disabled`, never `disabled`: a control that holds focus keeps it, and the reason
  // stays reachable by keyboard.
  const versionReason = previewVersion ? versionOnScreenText(previewVersion.version_number) : undefined;
  const heldByVersion = versionReason !== undefined && {
    "aria-disabled": true,
    "aria-describedby": "version-on-screen-reason",
    title: versionReason,
  };

  return (
    <div className="flex h-full overflow-hidden">
      {/* Main canvas area (full width) */}
      <div className="flex-1 flex flex-col overflow-hidden">
        {/* Toolbar */}
        <div className="flex items-center gap-3 px-4 py-2 bg-white border-b border-gray-200">
          <button
            onClick={() => navigate("/topology")}
            className="text-sm text-gray-500 hover:text-gray-700 px-2 py-1 rounded hover:bg-gray-100"
          >
            Back
          </button>
          <span className="text-sm font-medium text-gray-900 truncate">
            {topology?.name ?? "Topology"}
          </span>
          {isLiveEdit && !isArchivedFork && (
            <span className="text-xs font-medium px-2 py-0.5 rounded bg-blue-100 text-blue-700">
              Editing reservation
              <ChipPurpose purpose={liveReservation?.purpose} />
            </span>
          )}
          {isArchivedFork && (
            <span className="text-xs font-medium px-2 py-0.5 rounded bg-gray-200 text-gray-700">
              As-built (read-only)
              <ChipPurpose purpose={liveReservation?.purpose} />
            </span>
          )}
          <div className="w-px h-5 bg-gray-300" />
          <span className="text-sm font-medium text-gray-600">Edge layer:</span>
          <div className="flex gap-1">
            {LAYER_OPTIONS.map((layer) => (
              <button
                key={layer}
                {...holdControl(canvasHold !== null, () => setSelectedEdgeLayer(layer))}
                aria-describedby={canvasHold ? HELD_REASON_ID : undefined}
                title={canvasHold ? heldControlText(canvasHold) : LAYER_DESCRIPTIONS[layer]}
                aria-label={`${layer}: ${LAYER_DESCRIPTIONS[layer]}`}
                aria-pressed={selectedEdgeLayer === layer}
                className={`px-3 py-1 rounded text-sm font-medium transition-colors ${HELD_CONTROL_CLASS} ${
                  selectedEdgeLayer === layer
                    ? "bg-blue-600 text-white"
                    : "bg-gray-100 text-gray-700 hover:bg-gray-200"
                }`}
              >
                {layer}
              </button>
            ))}
          </div>
          <div className="w-px h-5 bg-gray-300" />
          <button
            onClick={() => setQuickConnectMode((v) => !v)}
            aria-pressed={quickConnectMode}
            title="When on, drawing a line opens the compact quick-connect popover instead of the full wiring dialog"
            className={`text-sm px-3 py-1 rounded font-medium transition-colors ${
              quickConnectMode
                ? "bg-blue-600 text-white"
                : "bg-gray-100 text-gray-700 hover:bg-gray-200"
            }`}
          >
            Quick connect
          </button>
          {/* Issue #1323: hidden on a read-only canvas (nothing there can be
              selected or wired) and during a version preview (a line made
              there is discarded on exit). aria-disabled rather than disabled keeps it
              in the tab order, so the note it is described by stays
              reachable; the note is a polite live region (no status role,
              which the canvas loading cover already holds), so selecting
              nodes on the canvas announces the new state. During a Commit it stays,
              held: without it every control beside it would move, and move back when
              the Commit ends. */}
          {(!isPaletteLocked || isHeldByCommitOnly) && (
            <>
              <button
                ref={connectSelectedButtonRef}
                type="button"
                onClick={handleConnectSelected}
                aria-disabled={!canConnectSelected || undefined}
                aria-describedby={canvasHold ? HELD_REASON_ID : "connect-selected-note"}
                title={canvasHold ? heldControlText(canvasHold) : undefined}
                className="text-sm px-3 py-1 rounded font-medium bg-gray-100 text-gray-700 hover:bg-gray-200 transition-colors aria-disabled:opacity-50 aria-disabled:cursor-not-allowed aria-disabled:hover:bg-gray-100"
              >
                Connect selected
              </button>
              <span
                id="connect-selected-note"
                aria-live="polite"
                className="text-xs text-gray-500 max-w-[16rem] leading-tight"
              >
                {connectSelected.note}
              </span>
            </>
          )}
          <div className="ml-auto flex items-center gap-2">
            {canvasHold && (
              <span id={HELD_REASON_ID} className="sr-only">
                {heldControlText(canvasHold)}
              </span>
            )}
            {aiStatus?.enabled ? (
              <button
                {...holdControl(canvasHold !== null, () => setShowAIDialog(true))}
                aria-describedby={canvasHold ? HELD_REASON_ID : undefined}
                title={canvasHold ? heldControlText(canvasHold) : undefined}
                disabled={!canvasReady}
                className={`text-sm text-purple-600 hover:text-purple-800 px-2 py-1 rounded hover:bg-purple-50 ${HELD_CONTROL_CLASS}`}
              >
                Use AI
              </button>
            ) : (
              aiStatus && (
                /* AI-UI-1: the status answered and AI is off, so the button
                   shows disabled with the reason (lib/aiUnavailable.ts) on hover
                   and as its description. aria-disabled, not disabled, keeps it
                   in the tab order, so the reason stays reachable by keyboard;
                   it has no click handler. */
                <>
                  <button
                    type="button"
                    aria-disabled="true"
                    aria-describedby="use-ai-off-reason"
                    title={aiUnavailableReason(aiStatus, isAdminRole(viewerRole))}
                    className="text-sm text-purple-600 px-2 py-1 rounded opacity-50 cursor-not-allowed"
                  >
                    Use AI
                  </button>
                  <span id="use-ai-off-reason" className="sr-only">
                    {aiUnavailableReason(aiStatus, isAdminRole(viewerRole))}
                  </span>
                </>
              )
            )}
            {versionReason !== undefined && (
              <span id="version-on-screen-reason" className="sr-only">
                {versionReason}
              </span>
            )}
            {!isLiveEdit && (
              <button
                title={
                  hasInvalidEdges
                    ? `Cannot reserve: ${invalidEdges.length} edge${invalidEdges.length !== 1 ? "s" : ""} have no physical path or use uncabled ports`
                    : undefined
                }
                {...heldByVersion}
                onClick={() => {
                  if (!canvasReady || previewVersion !== null) return;
                  setReserveStep(canvasIsBookable() ? "form" : "question");
                }}
                disabled={
                  !canvasReady ||
                  (versionReason === undefined &&
                    ((allDeviceIds.length === 0 && dynamicPrefill.length === 0) || hasInvalidEdges))
                }
                className={`text-sm text-blue-600 hover:text-blue-800 px-2 py-1 rounded hover:bg-blue-50 disabled:opacity-40 disabled:cursor-not-allowed ${HELD_CONTROL_CLASS}`}
              >
                Reserve Topology ({allDeviceIds.length} device{allDeviceIds.length !== 1 ? "s" : ""})
              </button>
            )}
            {!isLiveEdit && (
              <input
                type="text"
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Describe this change (optional)"
                aria-label="Version description"
                disabled={!!previewVersion}
                className="text-sm border border-gray-300 rounded px-2 py-1 w-56 focus:outline-none focus:border-blue-500 disabled:bg-gray-100"
              />
            )}
            {!isLiveEdit && (
              <button
                {...heldByVersion}
                onClick={handleSave}
                disabled={!canvasReady || updateTopology.isPending}
                className={`text-sm text-green-600 hover:text-green-800 px-2 py-1 rounded hover:bg-green-50 disabled:opacity-50 disabled:cursor-not-allowed ${HELD_CONTROL_CLASS}`}
              >
                {updateTopology.isPending ? "Saving..." : "Save"}
              </button>
            )}
            <button
              onClick={() => {
                if (showHistory && isLiveEdit) closeForkHistory();
                else setShowHistory((v) => !v);
              }}
              disabled={!canvasReady}
              className="text-sm text-gray-700 hover:text-gray-900 px-2 py-1 rounded hover:bg-gray-100"
            >
              History
            </button>
            {!isLiveEdit && (
              <button
                {...heldByVersion}
                onClick={() => {
                  if (previewVersion === null) setShowSaveAsTemplate(true);
                }}
                disabled={!canvasReady}
                className={`text-sm text-gray-700 hover:text-gray-900 px-2 py-1 rounded hover:bg-gray-100 disabled:opacity-50 ${HELD_CONTROL_CLASS}`}
              >
                Save as Template
              </button>
            )}
            {previewVersion && (
              <button
                onClick={handleExitPreview}
                className="text-sm text-purple-700 bg-purple-100 hover:bg-purple-200 px-2 py-1 rounded"
              >
                Exit preview (v{previewVersion.version_number})
              </button>
            )}
            <button
              onClick={() => setShowClearConfirm(true)}
              disabled={!canvasReady || !!previewVersion || isReadOnly}
              className="text-sm text-red-600 hover:text-red-800 px-2 py-1 rounded hover:bg-red-50 disabled:opacity-40 disabled:cursor-not-allowed"
            >
              Clear canvas
            </button>
          </div>
        </div>

        {/* React Flow canvas */}
        <div ref={canvasAreaRef} className="flex-1 relative">
          {/* Issue #1315: covers the canvas until this editor's load lands. */}
          {!canvasReady && (
            <div
              role="status"
              className="absolute inset-0 z-20 flex items-center justify-center bg-white/70"
            >
              <p className="text-sm text-gray-500">Loading canvas...</p>
            </div>
          )}
          {/* Floating Equipment Browser */}
          <FloatingPanel title="Equipment" defaultPosition={{ x: 16, y: 16 }}>
            {/* Issue #1323: a read-only canvas (an archived fork, a fork
                history view) and a version preview offer no add buttons,
                as they take no drop. */}
            <EquipmentBrowser
              canvasDeviceIds={drawnDeviceIds}
              onAddToCanvas={isPaletteLocked ? undefined : handleAddToCanvas}
              addDisabled={!canvasReady}
              ownerAccess={ownerAccess}
            />
          </FloatingPanel>

          {selectedL3Node && (
            <FloatingPanel title="Routing" defaultPosition={{ x: 16, y: 320 }}>
              <fieldset
                disabled={canvasHold !== null}
                aria-describedby={canvasHold ? HELD_REASON_ID : undefined}
                className="min-w-0"
              >
                <RoutingPanel
                  node={selectedL3Node}
                  problems={routeProblemsForSelectedNode}
                  takesEdits={takesEdits}
                />
              </fieldset>
            </FloatingPanel>
          )}

          {pendingProposal && !isVersionOnScreen && !isHeldByRestore && (
            <AIProposalBar
              purpose={pendingProposal.purpose}
              deviceCount={pendingProposal.devices.length}
              edgeCount={pendingProposal.edges.length}
              notes={pendingProposal.notes}
              onAccept={handleProposalAccept}
              onModify={handleProposalModify}
              onReject={handleProposalReject}
            />
          )}

          {isLiveEdit &&
            !isArchivedFork &&
            !isHistoryViewActive &&
            (!pendingProposal || forkPreview.unsettledRestore !== null) && (
            <LiveEditBar
              deviceCount={allDeviceIds.length}
              invalidEdgeCount={invalidEdges.length}
              serverInvalidEdgeCount={serverOnlyInvalidEdgeCount}
              isCommitting={isCommitting}
              isRestoring={forkPreview.isRestoring}
              unsettledRestore={forkPreview.unsettledRestore}
              forkLoaded={forkLoaded}
              reservationStatus={reservationStatus}
              autosaveStatus={autosave.status}
              autosaveRefusal={autosave.refusal}
              onCommit={handleCommitPressed}
              onCancel={handleCancelLiveEdit}
            />
          )}

          {isArchivedFork && !pendingProposal && (
            <AsBuiltBar deviceCount={allDeviceIds.length} onClose={handleCancelLiveEdit} />
          )}

          {historyViewBannerMode && (
            <ForkVersionPreviewBar
              mode={historyViewBannerMode}
              previewVersion={forkPreview.previewVersion}
              diffBase={forkPreview.diffBase}
              diffCompareLabel={forkPreview.diffCompareLabel}
              onExit={forkPreview.exit}
            />
          )}

          <ReactFlow
            onDrop={onDrop}
            onDragOver={onDragOver}
            nodes={renderNodes}
            edges={renderEdges}
            onNodesChange={handleNodesChange}
            onEdgesChange={handleEdgesChange}
            onNodesDelete={handleNodesDelete}
            onConnect={handleConnect}
            isValidConnection={isValidConnection}
            nodeTypes={CANVAS_NODE_TYPES}
            edgeTypes={CANVAS_EDGE_TYPES}
            connectionMode={ConnectionMode.Loose}
            nodesDraggable={!isReadOnly && canvasReady}
            nodesConnectable={!isReadOnly && canvasReady}
            elementsSelectable={!isReadOnly && canvasReady}
            // @xyflow/react 13 changed these defaults; each is pinned to its
            // v12 value (lib/reactFlowDefaults.ts): the light theme instead
            // of the system color scheme, selected edges not raised above the
            // others, and the v12 fit-view padding (on Controls' button too).
            forceColorMode="light"
            elevateEdgesOnSelect={false}
            fitView
            fitViewOptions={V12_FIT_VIEW_OPTIONS}
            deleteKeyCode={isReadOnly || !canvasReady ? null : "Delete"}
            multiSelectionKeyCode={MULTI_SELECTION_KEY}
            onMoveEnd={(event) => {
              if (event) viewChosenRef.current = true;
            }}
            ariaLabelConfig={isReadOnly ? NODE_ARIA_LABEL_CONFIG_READ_ONLY : NODE_ARIA_LABEL_CONFIG}
          >
            <Background gap={16} size={1} color="#e5e7eb" />
            <Controls
              fitViewOptions={V12_FIT_VIEW_OPTIONS}
              // Its lock button would make a read-only canvas interactive again.
              showInteractive={!isReadOnly}
              onZoomIn={() => {
                viewChosenRef.current = true;
              }}
              onZoomOut={() => {
                viewChosenRef.current = true;
              }}
              onFitView={() => {
                viewChosenRef.current = false;
              }}
            />
            <MiniMap
              nodeColor={(node) => {
                if (node.type === "dynamicPlaceholderNode") return "#a855f7";
                if (node.type === "networkElementNode") return "#9ca3af";
                const data = node.data as DeviceNodeData;
                return data?.device?.topology_type === "CLOUD" ? "#a855f7" : "#3b82f6";
              }}
            />
          </ReactFlow>

          {/* Both History panels sit inside the canvas area, the positioned box
              below the toolbar, so their `absolute right-0 top-0 h-full` takes
              the canvas area's box and covers no toolbar control and none of
              the app header (TOPO-UI-38). In live-edit mode History lists the
              FORK's versions (ADR 0006), not the parent topology's, so an
              owner's edits never appear in the master's history.
              Preview/diff/restore (issue #622, ADR 0006 addendum): Restore
              renders ACTIVE-only, mirroring the Retry button's rule. */}
          {showHistory && isLiveEdit && (
            <ForkHistoryPanel
              versions={fork?.versions ?? []}
              isActiveReservation={liveReservation?.status === "ACTIVE"}
              draftRestoredFromId={fork?.draft_restored_from_id ?? null}
              preview={{ ...forkPreview, startPreview: startForkPreview, startDiff: startForkDiff }}
              isCommitting={isCommitting}
              onClose={closeForkHistory}
            />
          )}

          {showHistory && !isLiveEdit && id && (
            <HistoryPanel
              topologyId={id}
              onClose={() => setShowHistory(false)}
              onPreview={handlePreviewVersion}
              onRestore={openRestoreDialog}
              onCompare={(a, b) => setDiffPair({ a, b })}
              previewVersionId={previewVersion?.id ?? null}
            />
          )}
        </div>

        <UnsavedChangesDialog blocker={unsavedGuard.blocker} description={UNSAVED_TOPOLOGY_TEXT} />

        <ConfirmDialog
          open={showClearConfirm}
          title="Clear canvas?"
          description="This will remove all devices and connections from the canvas."
          confirmLabel="Clear"
          destructive
          onConfirm={() => {
            clearTopology();
            setShowClearConfirm(false);
          }}
          onCancel={() => setShowClearConfirm(false)}
        />

        <ReserveQuestionDialog
          open={reserveStep === "question"}
          maySave={maySaveTopology}
          reloadHelps={reserveStep === "question" && reloadHelps()}
          saving={updateTopology.isPending}
          onSave={handleSaveAndReserve}
          onClone={handleCloneToReserve}
          onKeepEditing={() => setReserveStep("closed")}
        />

        {reserveStep === "form" && (
          <CreateReservationModal
            open
            deviceIds={allDeviceIds}
            topologyId={id}
            initialDynamicEntries={dynamicPrefill}
            onRoutingIntentInvalid={(invalidRoutes) =>
              // Review fix F4: the reservations gate validates the
              // PERSISTED topology, not whatever the store currently holds,
              // so this resolves against `topology.canvas_data`, not `nodes`.
              setRouteProblems(resolveRouteProblems(invalidRoutes, topology?.canvas_data?.nodes ?? []))
            }
            topologyDeviceName={(deviceId) =>
              ownValue(forkSaveDeviceLabels({}, topology?.canvas_data?.nodes), deviceId)
            }
            prefillWindow
            onCreated={(reservation) =>
              toastSuccessWithAction(
                RESERVATION_CREATED_TEXT,
                {
                  label: OPEN_RESERVATION_LABEL,
                  onAction: () =>
                    navigate(RESERVATIONS_PATH, { state: openReservationState(reservation) }),
                },
                { id: RESERVATION_CREATED_TOAST_ID },
              )
            }
            beforeCreate={savedTopologyIsBookable}
            onClose={() => setReserveStep("closed")}
          />
        )}

        <AIDialog
          open={showAIDialog}
          onClose={() => setShowAIDialog(false)}
          onProposal={handleAIProposal}
        />

        <AICommitDialog
          open={showAICommit}
          proposal={pendingProposal}
          onClose={() => setShowAICommit(false)}
          onCommitted={(result) => {
            // A version may have landed since the dialog opened: the proposal's items are
            // on the canvas kept for Exit, so that one comes back before they go.
            flushSync(() => endVersionViewRef.current());
            setPendingProposal(null);
            rejectProposalNodes();
            // Issue #1342: go there without asking unless edits are unsaved on this
            // topology. The proposal is none of them, on the canvas or off it, so
            // the guard's last render already knows (issue #2228).
            navigate(`/topology/${result.topology_id}`);
          }}
        />

        {pendingConnection && pendingConnection.surface === "quick" && (
          <QuickConnectPopover
            open={!!pendingConnection}
            sourceDeviceId={pendingConnection.sourceDeviceId}
            sourceDeviceName={pendingConnection.sourceDeviceName}
            targetDeviceId={pendingConnection.targetDeviceId}
            targetDeviceName={pendingConnection.targetDeviceName}
            defaultLayer={selectedEdgeLayer}
            existingWiredSourcePortIds={existingWiredPortIds.sourcePortIds}
            existingWiredTargetPortIds={existingWiredPortIds.targetPortIds}
            onConfirm={handleConnectionConfirm}
            onCancel={handleConnectionCancel}
            onEscalate={handleEscalateToWiringDialog}
          />
        )}

        {pendingConnection && pendingConnection.surface === "dialog" && (
          <WiringDialog
            open={!!pendingConnection}
            sourceDeviceId={pendingConnection.sourceDeviceId}
            sourceDeviceName={pendingConnection.sourceDeviceName}
            sourceTopologyType={pendingConnection.sourceTopologyType}
            targetDeviceId={pendingConnection.targetDeviceId}
            targetDeviceName={pendingConnection.targetDeviceName}
            targetTopologyType={pendingConnection.targetTopologyType}
            defaultLayer={selectedEdgeLayer}
            existingWiredSourcePortIds={existingWiredPortIds.sourcePortIds}
            existingWiredTargetPortIds={existingWiredPortIds.targetPortIds}
            onConfirm={handleWiringConfirm}
            onCancel={handleConnectionCancel}
          />
        )}

        {pendingElementAttach && (
          <ElementAttachDialog
            open={!!pendingElementAttach}
            deviceId={pendingElementAttach.deviceId}
            deviceName={pendingElementAttach.deviceName}
            deviceTopologyType={pendingElementAttach.deviceTopologyType}
            elementLabel={pendingElementAttach.elementLabel}
            elementType={pendingElementAttach.elementType}
            existingWiredPortIds={existingWiredElementDevicePortIds}
            onConfirm={handleElementAttachConfirm}
            onCancel={handleElementAttachCancel}
          />
        )}

        <ForkConflictDialog
          open={!!saveConflict}
          detail={saveConflict}
          onClose={() => setSaveConflict(null)}
        />

        {diffPair && id && (
          <VersionDiffDialog
            open={!!diffPair}
            topologyId={id}
            versionA={diffPair.a}
            versionB={diffPair.b}
            onClose={() => setDiffPair(null)}
          />
        )}

        <TopologyChangedDialog
          open={topologyChanged !== null}
          busy={conflictBusy}
          onReload={() => void handleConflictReload()}
          onOverwrite={() => void handleConflictOverwrite()}
          onKeepEditing={() => setTopologyChanged(null)}
        />

        <RestoreConfirmDialog
          open={!!restoreTarget}
          version={restoreTarget}
          onClose={closeRestoreDialog}
          onConfirm={handleRestoreConfirm}
          isPending={restoreVersion.isPending || restoreLoading}
          blockingReservations={blockingReservations}
        />

        <Modal
          open={showSaveAsTemplate}
          onClose={() => {
            setShowSaveAsTemplate(false);
            setTemplateName("");
            setTemplateError(null);
          }}
          title="Save topology as template"
        >
          <form
            onSubmit={async (e) => {
              e.preventDefault();
              if (!id || !templateName.trim()) return;
              setTemplateError(null);
              try {
                const savedName = templateName.trim();
                await createTemplate.mutateAsync({
                  topologyId: id,
                  name: savedName,
                });
                setShowSaveAsTemplate(false);
                setTemplateName("");
                // Issue #1328: say it was saved and where templates live. It
                // carries a link, so it stays longer than a plain success toast.
                toast.success(<TemplateSavedToast name={savedName} />, {
                  duration: TEMPLATE_SAVED_TOAST_MS,
                  className: BREAK_ANYWHERE_CLASS,
                });
              } catch (err: unknown) {
                setTemplateError(errorDetail(err, "Failed to save template"));
              }
            }}
          >
            <label
              htmlFor="template-name"
              className="block text-sm font-medium text-gray-700 mb-1"
            >
              Template name
            </label>
            <input
              id="template-name"
              type="text"
              value={templateName}
              onChange={(e) => setTemplateName(e.target.value)}
              maxLength={100}
              autoFocus
              className="w-full px-3 py-2 border border-gray-300 rounded text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
              placeholder="Standard 2-spine 4-leaf"
            />
            <p className="text-xs text-gray-500 mt-2">
              Devices in the canvas will be replaced with role placeholders. Roles are auto-named
              from each device's template.
            </p>
            {templateError && (
              <p className="text-xs text-red-600 mt-2">{templateError}</p>
            )}
            <div className="flex justify-end gap-2 mt-4">
              <button
                type="button"
                onClick={() => {
                  setShowSaveAsTemplate(false);
                  setTemplateName("");
                  setTemplateError(null);
                }}
                className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={!templateName.trim() || createTemplate.isPending}
                className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50"
              >
                {createTemplate.isPending ? "Saving..." : "Save"}
              </button>
            </div>
          </form>
        </Modal>
      </div>
    </div>
  );
}

// Issue #1315: one editor instance per topology and reservation. The route
// element has no key, so without this an in-place id change (or entering or
// leaving live edit, a query parameter) would keep every piece of editor state
// (version preview, restore target, AI proposal, dialogs, readiness) from the
// previous canvas.
export function TopologyEditorPage() {
  const { id } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const reservationId = searchParams.get("reservationId");
  return (
    <ReactFlowProvider>
      <TopologyEditorInner key={`${id ?? ""}|${reservationId ?? ""}`} />
    </ReactFlowProvider>
  );
}
