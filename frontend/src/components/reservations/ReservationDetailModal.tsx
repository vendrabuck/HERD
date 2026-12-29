import { useId, useState } from "react";
import { useNavigate } from "react-router-dom";
import toast from "react-hot-toast";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import {
  useCancelReservation,
  useClassifyPurpose,
  usePurposeCategories,
  useReleaseReservation,
  useReservation,
  useSetPurposeCategory,
} from "@/api/reservations";
import { useTemplates } from "@/api/templates";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import { useAIStatus } from "@/api/ai";
import { useAuthStore } from "@/stores/authStore";
import { errorDetail, purposeClassifyRefusal } from "@/lib/errors";
import { isAdminRole } from "@/lib/roles";
import {
  actsOnReservationAs,
  canCancelAs,
  canClassifyPurpose,
  canDeclareLongRunningAs,
  canEditAs,
  canEditForkAs,
  canReleaseAs,
  canViewAsBuiltAs,
  reservationReadAs,
} from "@/lib/reservationStatus";
import {
  PURPOSE_CLASSIFY_ALREADY_SUGGESTED_MESSAGE,
  PURPOSE_CLASSIFY_DISABLED_MESSAGE,
  PURPOSE_CLASSIFY_NOT_ELIGIBLE_MESSAGE,
  PURPOSE_CLASSIFY_OUTCOME_MESSAGES,
  purposeClassifySuccessMessage,
  suggestionTopCategory,
  suggestionTopShare,
} from "@/lib/purposeClassify";
import {
  isCategoryAnswer,
  purposeCategoryChoices,
  purposeCategoryLabel,
} from "@/lib/purposeCategories";
import { loadState } from "@/lib/loadState";
import { useHeldFailure } from "@/hooks/useHeldFailure";
import { AIStatusFailure } from "@/components/ui/AIStatusFailure";
import { LoadErrorNotice } from "@/components/ui/LoadError";
import { ReadFailure, UnreadChoicesOption } from "@/components/ui/ReadFailure";
import { EDIT_TOPOLOGY_REFUSED_TEXT, shownWiringRefusal } from "@/lib/wiringRefusal";
import { NameOrWords } from "@/components/ui/NameOrWords";
import { templateLabel } from "@/lib/nameLabels";
import { ValuesWithheldBadge } from "@/components/devices/ValuesWithheldBadge";
import { HELD_CONTROL_CLASS, holdControl } from "@/hooks/useReadAfterAction";
import { useReservationLocks } from "@/hooks/useReservationLocks";
import { ReservationInventoryTab } from "./ReservationInventoryTab";
import { ReservationRoutesTab } from "./ReservationRoutesTab";
import { ReservationStatusTab } from "./ReservationStatusTab";
import { ReservationWiringTab } from "./ReservationWiringTab";
import { WiringRefusalNotice } from "./WiringRefusalNotice";
import { AIApplyConfirmModal } from "./AIApplyConfirmModal";
import { AIAssistantTab } from "./AIAssistantTab";
import { EditDevicesModal } from "./EditDevicesModal";
import { ActivitySection } from "./ActivitySection";
import { LongRunningSection } from "./LongRunningSection";
import { PurposeCategoryTag } from "./PurposeCategoryTag";
import type { PendingApply } from "@/types/ai.types";
import type { DynamicRequestResponse, Reservation } from "@/types/reservation.types";

const STATUS_COLORS: Record<string, string> = {
  ACTIVE: "bg-green-100 text-green-800",
  PENDING: "bg-yellow-100 text-yellow-800",
  PENDING_PROVISION: "bg-amber-100 text-amber-800",
  COMPLETED: "bg-gray-100 text-gray-600",
  CANCELLED: "bg-red-100 text-red-700",
  FAILED: "bg-red-200 text-red-900",
};

type Tab = "details" | "inventory" | "routes" | "wiring" | "status" | "assistant";

// The backend books one row per requested instance (same template_id N times
// means N instances); collapse them to template + count for display.
function groupDynamicRequests(
  requests: DynamicRequestResponse[],
): { templateId: string; count: number }[] {
  const counts = new Map<string, number>();
  for (const r of requests) {
    counts.set(r.template_id, (counts.get(r.template_id) ?? 0) + 1);
  }
  return Array.from(counts.entries()).map(([templateId, count]) => ({ templateId, count }));
}

interface AssistantOwned<T> {
  reservationId: string;
  value: T;
}

interface Props {
  reservation: Reservation | null;
  deviceNames: ReadonlyMap<string, string>;
  onClose: () => void;
}

export function ReservationDetailModal({ reservation: snapshot, deviceNames, onClose }: Props) {
  // Issue #1331: the `reservation` prop is the list row the user clicked, a
  // snapshot. The modal reads the reservation by id and shows that answer once
  // it arrives, refreshed every few seconds while a transition is in flight
  // (PENDING_PROVISION, or a window boundary the expiration sweep has yet to
  // act on), so the status badge and the actions it gates follow provisioning.
  // Until the read answers, or when it fails, the snapshot shows. The owner,
  // an admin or superadmin included, reads it by id; an admin or superadmin
  // reads another user's reservation through the admin lookup, since the by-id
  // read answers only the owner (RES-VIEW-1, RES-VIEW-2), so an admin's edit
  // starts from the stored row too (issue #2164). A regular user
  // who does not own the clicked row (a calendar block) sends no read and sees
  // the snapshot, which does not refresh (`reservationReadAs`).
  const user = useAuthStore((s) => s.user);
  const readMode = snapshot ? reservationReadAs(user, snapshot) : null;
  const liveQuery = useReservation(readMode ? snapshot?.id : null, {
    pollWhileInFlight: true,
    readMode: readMode ?? undefined,
  });
  const live = liveQuery.data;
  const isThisReservation = (answer: Reservation) => answer?.id === snapshot?.id;
  const liveRead = useHeldFailure(liveQuery, isThisReservation, snapshot?.id);
  const statusLive = !!snapshot && live?.id === snapshot.id;
  const reservation = snapshot && statusLive ? live : snapshot;
  const [activeTab, setActiveTab] = useState<Tab>("details");
  const [editDevicesOpen, setEditDevicesOpen] = useState(false);
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
  // The assistant's latest answer and pending apply, each with the reservation
  // it belongs to. The modal stays mounted while closed, and a turn can end
  // after its dialog closed: both are dropped when the open reservation changes
  // or the dialog closes, and are shown only while their own reservation is open.
  const [assistantAnswer, setAssistantAnswer] = useState<AssistantOwned<string> | null>(null);
  const [pendingApply, setPendingApply] = useState<AssistantOwned<PendingApply> | null>(null);
  const [assistantOwnerId, setAssistantOwnerId] = useState<string | null>(
    snapshot?.id ?? null,
  );
  if (assistantOwnerId !== (snapshot?.id ?? null)) {
    setAssistantOwnerId(snapshot?.id ?? null);
    setAssistantAnswer(null);
    setPendingApply(null);
  }
  const cancel = useCancelReservation();
  const release = useReleaseReservation();
  // The reservation's lock (issue #1799), shared with the Reservations page's
  // row buttons and bulk actions: a Cancel or Release sent here locks it, and
  // while it is locked (from here or from the list) the modal's Cancel and
  // Release are held.
  const locks = useReservationLocks();
  const aiStatusQuery = useAIStatus();
  const aiStatus = aiStatusQuery.data;
  const navigate = useNavigate();
  // Resolve dynamic-request template ids to names; fetch only when the
  // reservation actually carries dynamic requests (issue #473).
  const dynamicRequests = reservation?.dynamic_requests ?? [];
  const dynamicTemplatesQuery = useTemplates("dynamic", {
    enabled: dynamicRequests.length > 0,
  });
  // Lab purpose classification (issue #646 phase 1). `value` is the optimistic
  // display value; it reverts on a failed PATCH. Keyed on reservation id
  // (adjusting state during render, not an effect) so switching to a
  // different reservation resets it to that reservation's server value,
  // while staying on the same one preserves an in-flight local edit across
  // unrelated prop refetches (e.g. another reservation's list invalidation).
  const [purposeCategoryState, setPurposeCategoryState] = useState(() => ({
    id: reservation?.id,
    value: reservation?.purpose_category ?? null,
  }));
  if (reservation && purposeCategoryState.id !== reservation.id) {
    setPurposeCategoryState({ id: reservation.id, value: reservation.purpose_category ?? null });
  }
  const localPurposeCategory = purposeCategoryState.value;
  const setLocalPurposeCategory = (value: string | null) =>
    setPurposeCategoryState((s) => ({ ...s, value }));
  const categoriesQuery = usePurposeCategories();
  const setPurposeCategory = useSetPurposeCategory();
  // On-demand purpose classification (issue #822). A reservation that was just
  // classified (or refused as already suggested or not eligible) is remembered
  // here to hide the button at once: a refusal changes nothing the reservation
  // read returns, and until that read answers (for a caller who does not own
  // the reservation, always) the modal shows the list row's snapshot.
  const classify = useClassifyPurpose();
  const [classifyDoneIds, setClassifyDoneIds] = useState<ReadonlySet<string>>(() => new Set());
  const editTopologyReasonId = useId();
  // Issue #2075: the names map comes from the page's device listing, which
  // for a non-admin holds only DUTs, so it leaves out the instance devices a
  // dynamic request booked although their owner may read them. The shared
  // name source (`useDeviceNames`, issue #2141) asks the ids it lacks in one
  // batch read, which applies the caller's visibility with no DUT filter;
  // nothing is asked when the map names every device.
  // Once the reservation has ended a device of it may be gone from inventory;
  // it then reads by the name the reservation kept (issue #2150).
  const names = useDeviceNames(reservation?.device_ids ?? [], {
    names: deviceNames,
    kept: reservation?.device_names,
  });

  if (!reservation) return null;

  const deviceLabel = names.text;

  const isOwner = user?.id === reservation.user_id;
  // The owner or an admin (`actsOnReservationAs`, issue #2164): the category
  // PATCH (RES-PURPOSE-2) and GET /{id}/activity (RES-ACTIVITY-8) both answer
  // exactly these callers.
  const canEditPurposeCategory = actsOnReservationAs(reservation, user);
  const canViewActivity = actsOnReservationAs(reservation, user);
  const handlePurposeCategoryChange = async (value: string) => {
    const next = value === "" ? null : value;
    const previous = localPurposeCategory;
    setLocalPurposeCategory(next);
    try {
      await setPurposeCategory.mutateAsync({ id: reservation.id, purposeCategory: next });
    } catch (err) {
      setLocalPurposeCategory(previous);
      toast.error(errorDetail(err, "Failed to update purpose category"));
    }
  };
  // A suggestion answered with keys withheld (RES-PURPOSE-17) can miss its top
  // category or its distribution; each is shown only when the answer holds it,
  // and the share shown is the top category's own entry, never another one's.
  const suggestedTop = suggestionTopCategory(reservation.purpose_suggestion);
  const suggestedTopShare = suggestionTopShare(reservation.purpose_suggestion);
  const suggestedShare = suggestedTopShare !== null ? Math.round(suggestedTopShare * 100) : null;
  const canClassifyAct =
    isAdminRole(user?.role) &&
    canClassifyPurpose(reservation) &&
    !classifyDoneIds.has(reservation.id);
  const markClassifyDone = (id: string) => setClassifyDoneIds((prev) => new Set(prev).add(id));
  const handleClassify = async () => {
    const id = reservation.id;
    try {
      const result = await classify.mutateAsync(id);
      if (result.outcome === "ok") {
        markClassifyDone(id);
        toast.success(purposeClassifySuccessMessage(result.purpose_suggestion));
      } else {
        toast(PURPOSE_CLASSIFY_OUTCOME_MESSAGES[result.outcome]);
      }
    } catch (err) {
      const refusal = purposeClassifyRefusal(err);
      if (refusal === "purpose_classification_disabled") {
        toast.error(PURPOSE_CLASSIFY_DISABLED_MESSAGE);
      } else if (refusal === "already_suggested") {
        markClassifyDone(id);
        toast.error(PURPOSE_CLASSIFY_ALREADY_SUGGESTED_MESSAGE);
      } else if (refusal === "not_eligible") {
        markClassifyDone(id);
        toast.error(PURPOSE_CLASSIFY_NOT_ELIGIBLE_MESSAGE);
      } else {
        toast.error(errorDetail(err, "Failed to classify purpose"));
      }
    }
  };
  const canReleaseAct = canReleaseAs(reservation, user);
  const canCancelAct = canCancelAs(reservation, user);
  const locked = locks.isLocked(reservation.id);
  // The modal closes on a success and stays open on a failure; the lock keeps
  // the action from being sent again from the list, or from this modal opened
  // again on the old row, until every cached read that shows the reservation
  // has caught up (useReservationLocks).
  const sendAndClose = (id: string, action: () => Promise<unknown>) => {
    void locks.send(id, action).then((done) => {
      if (done) onClose();
    });
  };
  // Edit Resources, Edit topology, and View as-built show for the owner or an
  // admin (issue #2164), each in its own statuses (`canEditAs`, `canEditForkAs`,
  // `canViewAsBuiltAs`). The fork is editable only while the reservation is
  // ACTIVE (ADR 0006); after it ends the fork is the frozen, read-only as-built
  // record. A fork exists only once the reservation has activated, so a
  // still-PENDING reservation has no fork view to open yet.
  const canEdit = canEditAs(reservation, user);
  const canEditFork = canEditForkAs(reservation, user);
  // An ACTIVE reservation whose wiring cabling refused has no fork: the
  // editor's fork read would ask cabling to create it, be refused, and leave
  // the editor unable to load. So Edit topology is disabled, with the reason,
  // until the refusal clears (the live read polls while the server retries).
  const wiringRefusal = shownWiringRefusal(reservation);
  const canViewAsBuilt = canViewAsBuiltAs(reservation, user);

  // Both open the reservation's fork view (ADR 0006 Decision 6): the editor loads
  // the fork through GET /reservations/{id}/fork, not the parent topology_id, so
  // the parent's history stays clean. The editor renders read-only for an ended
  // (archived) fork.
  const openForkView = () => {
    onClose();
    navigate(`/topology/${reservation.topology_id}?reservationId=${reservation.id}`);
  };

  // The assistant answers only the reservation's owner: its first turn reads
  // the reservation with the caller's token, and that read is owner-only for
  // every role (AI-CONV-1, RES-VIEW-2), so anyone else, an admin included,
  // would get "Reservation not found" on every question. The tab is offered
  // only where it can answer (AI-UI-8). The dialog stays mounted across
  // reservations, so a tab left on the assistant shows Details on one the
  // caller does not own.
  const assistantAvailable = !!aiStatus?.enabled && isOwner;
  const shownTab: Tab = activeTab === "assistant" && !assistantAvailable ? "details" : activeTab;

  const start = new Date(reservation.start_time).toLocaleString();
  const end = new Date(reservation.end_time).toLocaleString();

  const tabs: { key: Tab; label: string }[] = [
    { key: "details", label: "Details" },
    { key: "inventory", label: "Inventory" },
    { key: "routes", label: "Routes" },
    { key: "wiring", label: "Wiring" },
    { key: "status", label: "Schedule" },
    ...(assistantAvailable ? [{ key: "assistant" as Tab, label: "AI Assistant" }] : []),
  ];

  return (
    <>
      <Modal open={!!reservation} onClose={onClose} title="Reservation" className="max-w-3xl">
        {/* Tab bar + Edit Resources button */}
        <div className="flex items-center gap-1 mb-4 border-b border-gray-200 pb-2">
          {tabs.map((t) => (
            <button
              key={t.key}
              onClick={() => setActiveTab(t.key)}
              className={`text-sm px-3 py-1.5 rounded ${
                shownTab === t.key
                  ? "bg-gray-900 text-white"
                  : "text-gray-500 hover:text-gray-900 hover:bg-gray-100"
              }`}
            >
              {t.label}
            </button>
          ))}
          {(canEdit || canViewAsBuilt) && shownTab !== "assistant" && (
            <div className="ml-auto flex items-center gap-2">
              {canEditFork && (
                <button
                  onClick={openForkView}
                  disabled={!!wiringRefusal}
                  title={wiringRefusal ? EDIT_TOPOLOGY_REFUSED_TEXT : undefined}
                  aria-describedby={wiringRefusal ? editTopologyReasonId : undefined}
                  className="text-xs px-2.5 py-1.5 rounded border border-blue-300 text-blue-700 hover:bg-blue-50 disabled:opacity-50 disabled:hover:bg-transparent"
                >
                  Edit topology
                </button>
              )}
              {canEditFork && wiringRefusal && (
                <span id={editTopologyReasonId} className="sr-only">
                  {EDIT_TOPOLOGY_REFUSED_TEXT}
                </span>
              )}
              {canViewAsBuilt && (
                <button
                  onClick={openForkView}
                  className="text-xs px-2.5 py-1.5 rounded border border-gray-300 text-gray-700 hover:bg-gray-50"
                >
                  View as-built
                </button>
              )}
              {canEdit && (
                <button
                  onClick={() => setEditDevicesOpen(true)}
                  className="text-xs px-2.5 py-1.5 rounded border border-gray-300 text-gray-600 hover:bg-gray-50"
                >
                  Edit Resources
                </button>
              )}
            </div>
          )}
        </div>

        {/* The dialog keeps showing the row it was opened from, or the last answer. */}
        <LoadErrorNotice
          what="this reservation"
          query={{
            ...liveQuery,
            data: reservation,
            isError: liveRead.isError || loadState(liveRead, undefined, isThisReservation) === "error",
            error: liveRead.error,
          }}
          className="mb-3"
        />
        {isOwner && <AIStatusFailure query={aiStatusQuery} className="mb-3" />}

        {/* A wiring refusal, on every tab: the Wiring tab says it in full, so
            the others carry one line and a button that opens it. */}
        {wiringRefusal && shownTab !== "wiring" && (
          <div className="mb-3">
            <WiringRefusalNotice
              refusal={wiringRefusal}
              onShowDetails={() => setActiveTab("wiring")}
            />
          </div>
        )}

        {/* Details tab */}
        {shownTab === "details" && (
          <div className="space-y-3 text-sm">
            <div className="flex justify-between">
              <span className="text-gray-500">Owner</span>
              <span className="font-medium">{reservation.owner_name || reservation.user_id.slice(0, 8)}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-500">Status</span>
              <span className={`text-xs px-1.5 py-0.5 rounded font-medium ${STATUS_COLORS[reservation.status]}`}>
                {reservation.status}
              </span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-500">Start</span>
              <span>{start}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-500">End</span>
              <span>{end}</span>
            </div>
            <div className="flex justify-between">
              <span className="text-gray-500">Purpose</span>
              <span>{reservation.purpose || "-"}</span>
            </div>
            <div className="flex justify-between items-center">
              <span className="text-gray-500">Purpose category</span>
              {canEditPurposeCategory ? (
                <select
                  aria-label="Purpose category"
                  value={localPurposeCategory ?? ""}
                  disabled={setPurposeCategory.isPending}
                  onChange={(e) => handlePurposeCategoryChange(e.target.value)}
                  className="border border-gray-300 rounded-md px-2 py-1 text-xs focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50"
                >
                  <option value="">Unclassified</option>
                  {purposeCategoryChoices(categoriesQuery, localPurposeCategory).map((c) => (
                    <option key={c} value={c}>
                      {purposeCategoryLabel(c)}
                    </option>
                  ))}
                  <UnreadChoicesOption query={categoriesQuery} isValid={isCategoryAnswer} />
                </select>
              ) : (
                <PurposeCategoryTag category={localPurposeCategory} />
              )}
            </div>
            {canEditPurposeCategory && (
              <ReadFailure
                what="the purpose categories"
                query={categoriesQuery}
                isValid={isCategoryAnswer}
                compact
              />
            )}
            {reservation.purpose_suggestion && (
              <div className="flex justify-end -mt-2">
                <span
                  className="text-xs text-gray-400"
                  title={reservation.purpose_suggestion.rationale}
                >
                  AI suggested:{" "}
                  {suggestedTop !== null ? purposeCategoryLabel(suggestedTop) : "category not shown"}
                  {suggestedShare !== null ? ` ${suggestedShare}%` : ""}
                  {reservation.purpose_suggestion_dismissed_at ? " (dismissed)" : ""}
                </span>
                {reservation.purpose_suggestion_withheld === true && <ValuesWithheldBadge />}
              </div>
            )}
            {canClassifyAct && (
              <div className="flex justify-end -mt-2">
                <button
                  type="button"
                  onClick={handleClassify}
                  disabled={classify.isPending}
                  className="text-xs px-2.5 py-1 rounded border border-gray-300 text-gray-700 hover:bg-gray-50 disabled:opacity-50"
                >
                  {classify.isPending ? "Classifying..." : "Classify now"}
                </button>
              </div>
            )}
            <ActivitySection
              reservation={reservation}
              canView={canViewActivity}
              deviceLabel={deviceLabel}
            />
            <LongRunningSection
              reservation={reservation}
              canEdit={canDeclareLongRunningAs(reservation, user)}
            />
            <div className="flex justify-between">
              <span className="text-gray-500">Topology</span>
              <span className="text-xs px-1.5 py-0.5 rounded bg-gray-100 text-gray-600">
                {reservation.topology_type}
              </span>
            </div>
            <div>
              <span className="text-gray-500">Devices ({reservation.device_ids.length})</span>
              <ul className="mt-1 space-y-0.5">
                {reservation.device_ids.map((id) => {
                  const label = names.label(id);
                  return (
                    <li
                      key={id}
                      className={`font-mono text-xs ${label.named ? "text-gray-700" : "text-gray-500"}`}
                    >
                      {label.text}
                    </li>
                  );
                })}
              </ul>
            </div>
            {dynamicRequests.length > 0 && (
              <div>
                <span className="text-gray-500">
                  Dynamic instances ({dynamicRequests.length})
                </span>
                <ul className="mt-1 space-y-0.5">
                  {groupDynamicRequests(dynamicRequests).map((g) => (
                    <li key={g.templateId} className="flex justify-between text-xs">
                      <span className="text-gray-700">
                        <NameOrWords
                          label={templateLabel(
                            g.templateId,
                            dynamicTemplatesQuery,
                            isAdminRole(user?.role),
                          )}
                          kind="Template"
                          id={g.templateId}
                        />
                      </span>
                      <span className="text-gray-500">x{g.count}</span>
                    </li>
                  ))}
                </ul>
              </div>
            )}
            {/* Cancel comes first: it shows in every status where Release
                can, so a status refresh (issue #1331) that adds Release never
                moves Cancel, and a click aimed at Cancel cannot land on
                Release, which has no confirm. */}
            {(canReleaseAct || canCancelAct) && (
              <div className="flex gap-2 pt-2 border-t border-gray-200">
                {canCancelAct && (
                  <button
                    {...holdControl(locked, () => setConfirmCancelOpen(true))}
                    className={`text-sm px-3 py-1.5 rounded bg-red-600 text-white hover:bg-red-700 ${HELD_CONTROL_CLASS}`}
                  >
                    Cancel
                  </button>
                )}
                {canReleaseAct && (
                  <button
                    {...holdControl(locked, () => {
                      const id = reservation.id;
                      sendAndClose(id, () => release.mutateAsync(id));
                    })}
                    className={`text-sm px-3 py-1.5 rounded bg-green-600 text-white hover:bg-green-700 ${HELD_CONTROL_CLASS}`}
                  >
                    Release
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        {/* Inventory tab */}
        {shownTab === "inventory" && (
          <ReservationInventoryTab
            deviceIds={reservation.device_ids}
            keptNames={reservation.device_names}
          />
        )}

        {/* Routes tab */}
        {shownTab === "routes" && (
          <ReservationRoutesTab
            deviceIds={reservation.device_ids}
            keptNames={reservation.device_names}
          />
        )}

        {/* Wiring tab: layered per-connection wiring status + manual retry
            (ADR 0007; layered L1/L2/L3 by ADR 0009 phase 8) */}
        {shownTab === "wiring" && (
          <ReservationWiringTab reservation={reservation} statusLive={statusLive} />
        )}

        {/* Schedule tab */}
        {shownTab === "status" && (
          <ReservationStatusTab reservation={reservation} onUpdated={onClose} />
        )}

        {/* AI Assistant tab. Unlike the other tabs it stays MOUNTED while the
            dialog is open and is only hidden when another tab is active, so the
            thread, a turn still streaming, and the conversation id survive a
            tab switch (#1338). `hidden` is display:none: nothing inside is
            focusable or in the accessibility tree. Mounting it sends nothing;
            the first request is the user's first question. Closing the dialog
            unmounts it: a reopened dialog shows an empty thread on the kept
            conversation id. Keyed on the reservation, so another reservation
            never shows this one's thread. */}
        {assistantAvailable && (
          <div hidden={shownTab !== "assistant"} data-testid="assistant-panel">
            <AIAssistantTab
              key={reservation.id}
              reservationId={reservation.id}
              active={shownTab === "assistant"}
              setAnswer={(text) =>
                setAssistantAnswer({ reservationId: reservation.id, value: text })
              }
              setPendingApply={(p) =>
                setPendingApply(p && { reservationId: reservation.id, value: p })
              }
            />
          </div>
        )}
      </Modal>

      {editDevicesOpen && (
        <EditDevicesModal
          reservation={reservation}
          open={editDevicesOpen}
          onClose={() => setEditDevicesOpen(false)}
          onUpdated={onClose}
        />
      )}

      {pendingApply && pendingApply.reservationId === reservation.id && (
        <AIApplyConfirmModal
          pendingApply={pendingApply.value}
          planText={
            assistantAnswer?.reservationId === reservation.id ? assistantAnswer.value : ""
          }
          onClose={() => setPendingApply(null)}
        />
      )}

      <ConfirmDialog
        open={confirmCancelOpen}
        title="Cancel Reservation"
        description="Cancel this reservation? This releases its devices and cannot be undone."
        confirmLabel="Cancel reservation"
        cancelLabel="Keep reservation"
        destructive
        onConfirm={() => {
          setConfirmCancelOpen(false);
          const id = reservation.id;
          sendAndClose(id, () => cancel.mutateAsync(id));
        }}
        onCancel={() => setConfirmCancelOpen(false)}
      />
    </>
  );
}
