import { useEffect, useMemo, useRef, useState } from "react";
import toast from "react-hot-toast";
import {
  useCreateReservation,
  usePurposeCategories,
  topologyRoutingIntentInvalidDetail,
} from "@/api/reservations";
import { useTemplates } from "@/api/templates";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import { usableName } from "@/lib/deviceLabels";
import { BREAK_ANYWHERE_CLASS } from "@/lib/operatorText";
import { refusedByNameText } from "@/lib/reservationRefusal";
import { topologyKeepsDeviceOnCreateText } from "@/lib/topologyKeepsDevice";
import { useAIStatus } from "@/api/ai";
import { usePurposeSuggestion } from "@/hooks/usePurposeSuggestion";
import { Modal } from "@/components/ui/Modal";
import {
  bookedInWindowText,
  errorDetail,
  windowConflictDetail,
  type DeviceNameLookup,
  type WindowConflictDetail,
} from "@/lib/errors";
import { isBlockingRouteProblem } from "@/lib/l3";
import {
  isCategoryAnswer,
  purposeCategoryChoices,
  purposeCategoryLabel,
} from "@/lib/purposeCategories";
import { ReadFailure } from "@/components/ui/ReadFailure";
import { isList, loadState, noEntries } from "@/lib/loadState";
import { templateLabel } from "@/lib/nameLabels";
import { isAdminRole } from "@/lib/roles";
import { useAuthStore } from "@/stores/authStore";
import { createAvailabilityRequest } from "@/lib/availability";
import { defaultWindowInputs } from "@/lib/localDateTimeInput";
import type { DeviceAvailability, DynamicRequestSpec, Reservation } from "@/types/reservation.types";
import { BusyDeviceList, WindowAvailability } from "./WindowAvailability";
import type { InvalidRoute } from "@/types/topology.types";

// Mirrors the backend cap: ReservationCreate.dynamic_requests has max_length=50.
const MAX_DYNAMIC_REQUESTS = 50;

export interface DynamicEntry {
  templateId: string;
  count: number;
}

/** A refused device of a window-conflict 409, in the shape the busy list renders. */
function refusedAsBusy(conflict: WindowConflictDetail): DeviceAvailability[] {
  return conflict.conflicts.map((c) => ({
    device_id: c.device_id,
    exclusive: true,
    free: false,
    // The row of an entry with no times shows the Busy badge alone.
    free_at: c.free_at ?? null,
    free_at_is_lower_bound: c.free_at_is_lower_bound ?? false,
    busy: c.busy ?? [],
  }));
}

function clampCount(raw: number): number {
  if (Number.isNaN(raw) || raw < 1) return 1;
  if (raw > MAX_DYNAMIC_REQUESTS) return MAX_DYNAMIC_REQUESTS;
  return Math.floor(raw);
}

interface CreateReservationModalProps {
  open: boolean;
  deviceIds: string[];
  topologyId?: string;
  // Prefills the dynamic-request list (e.g. from the topology canvas's dynamic
  // placeholders). Applied once at mount: callers that keep the modal mounted
  // while toggling `open` must remount it to re-prefill.
  initialDynamicEntries?: DynamicEntry[];
  // ADR 0014 phase 2 addendum (issue #34): called when the create route
  // refuses with the structured 422 `topology_routing_intent_invalid` body,
  // so the caller (TopologyEditorPage) can feed the same `invalid_routes`
  // into the page state that drives the per-node red badge (E4) and the
  // Routing panel's per-row reasons (E5). Optional: a caller with no
  // topology canvas in scope (e.g. a reservation created from elsewhere)
  // simply never sees this refusal shape.
  onRoutingIntentInvalid?: (invalidRoutes: InvalidRoute[]) => void;
  // A device's name as the topology's stored canvas holds it, for a refusal that names
  // a device of the topology the booking leaves out: it is none of `deviceIds`, and the
  // device listing leaves out one that is not a DUT. Tried after the listing.
  topologyDeviceName?: DeviceNameLookup;
  // Starts the form with the AI dialogs' default window (defaultWindowInputs:
  // one to five hours after the modal mounts), so a first booking needs no
  // typing. Read once, at mount: a caller that mounts the modal on open (the
  // topology editor) gets a window from the time it opened, and nothing later
  // overwrites a time the user entered.
  prefillWindow?: boolean;
  // Called with the created reservation instead of the plain "Reservation
  // created" toast, so the caller can offer a way to it (the topology editor's
  // toast with Open reservation).
  onCreated?: (reservation: Reservation) => void;
  // Asked right before the booking is sent; false sends nothing, and the caller has said
  // why (the topology editor's check that the saved topology is the canvas on screen,
  // TOPO-UI-9). Cancel while it is out sends nothing either; `isAwaited` then answers
  // false, so the caller says and does nothing for a form that is gone.
  beforeCreate?: (isAwaited: () => boolean) => Promise<boolean>;
  onClose: () => void;
}

export function CreateReservationModal({
  open,
  deviceIds,
  topologyId,
  initialDynamicEntries,
  onRoutingIntentInvalid,
  topologyDeviceName,
  prefillWindow = false,
  onCreated,
  beforeCreate,
  onClose,
}: CreateReservationModalProps) {
  const create = useCreateReservation();
  // The check asked by `beforeCreate` that is out, if any. The ref refuses a second
  // submit before the button has re-rendered, and is dropped when the dialog closes.
  const checkRef = useRef<object | null>(null);
  const [checking, setChecking] = useState(false);
  useEffect(
    () => () => {
      checkRef.current = null;
    },
    [],
  );
  const [initialWindow] = useState(() =>
    prefillWindow ? defaultWindowInputs(new Date()) : { start: "", end: "" },
  );
  const [startTime, setStartTime] = useState(initialWindow.start);
  const [endTime, setEndTime] = useState(initialWindow.end);
  const [purpose, setPurpose] = useState("");
  // "" is the "Unclassified" sentinel (a <select> value can't be null); it
  // maps to purpose_category: null on submit.
  const [purposeCategory, setPurposeCategory] = useState("");
  // Once the user picks a value by hand, an AI suggestion never overwrites
  // it again, even a fresher one (issue #646 phase 2, ADR 0013 point 8).
  const [categoryTouchedByUser, setCategoryTouchedByUser] = useState(false);
  const [dynamicEntries, setDynamicEntries] = useState<DynamicEntry[]>(() =>
    (initialDynamicEntries ?? []).map((entry) => ({
      templateId: entry.templateId,
      count: clampCount(entry.count),
    })),
  );

  // Only fetch dynamic templates while the modal is open; this component stays
  // mounted (closed) on pages like the topology editor.
  const dynamicTemplatesQuery = useTemplates("dynamic", { enabled: open });
  const dynamicTemplatesState = loadState(dynamicTemplatesQuery, noEntries);
  const dynamicTemplates =
    dynamicTemplatesState === "loaded" ? (dynamicTemplatesQuery.data ?? []) : [];
  const isAdmin = isAdminRole(useAuthStore((s) => s.user?.role));
  // A loading or failed category fetch must never block submission: the
  // select just stays disabled at its "Unclassified" default (issue #646).
  const purposeCategories = usePurposeCategories();
  const categoryOptions = purposeCategoryChoices(purposeCategories);
  const categoriesRead = loadState(purposeCategories, undefined, isCategoryAnswer) === "loaded";

  const { data: aiStatus } = useAIStatus();
  const purposeClassificationEnabled = !!aiStatus?.purpose_classification;
  const { suggestion, failed: suggestionFailed } = usePurposeSuggestion({
    enabled: open && purposeClassificationEnabled,
    categories: categoryOptions,
    purpose,
    topologyId,
    deviceIds,
    dynamicEntries,
  });

  // Prefill the still-untouched select from a fresh suggestion (issue #646
  // phase 2, point 8): fires again on a later, different suggestion as long
  // as the user has not manually changed the select in between.
  useEffect(() => {
    if (!suggestion || categoryTouchedByUser) return;
    // Intentional state sync: prefilling the select from an external
    // suggestion value, not a derived-from-props render calculation.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setPurposeCategory(suggestion.top_category);
  }, [suggestion, categoryTouchedByUser]);

  const handlePurposeCategorySelect = (value: string) => {
    setPurposeCategory(value);
    setCategoryTouchedByUser(true);
  };

  const topSuggestions = suggestion?.distribution.slice(0, 3) ?? [];

  // Issue #1939: once both times make a window, ask whether the selected
  // devices are booked in it and list each busy one with when it is free
  // again. The answer is advice: a failed check never blocks Create, since
  // the server judges the booking. A create the server still refuses for the
  // window (a booking made meanwhile) shows the refused devices instead, until
  // the window or the devices change.
  // Named through the shared name source (issue #2141): a busy device that is
  // a granted switch or has no driver is named too, and words stand where no
  // name can be had.
  const names = useDeviceNames(deviceIds, { enabled: open && deviceIds.length > 0 });
  const nameOf = names.text;
  const availabilityRequest = useMemo(
    () => createAvailabilityRequest(open, deviceIds, startTime, endTime),
    [open, deviceIds, startTime, endTime],
  );
  const requestKey = JSON.stringify(availabilityRequest);
  const [refused, setRefused] = useState<{ key: string; conflict: WindowConflictDetail } | null>(
    null,
  );
  const refusedNow = refused && refused.key === requestKey ? refused.conflict : null;

  const totalDynamic = dynamicEntries.reduce((sum, e) => sum + e.count, 0);
  const overCap = totalDynamic > MAX_DYNAMIC_REQUESTS;
  const creating = checking || create.isPending;
  const hasResources = deviceIds.length > 0 || totalDynamic > 0;

  const addEntry = () => {
    if (dynamicTemplates.length === 0) return;
    setDynamicEntries((entries) => [...entries, { templateId: dynamicTemplates[0].id, count: 1 }]);
  };

  const updateEntry = (index: number, patch: Partial<DynamicEntry>) => {
    setDynamicEntries((entries) =>
      entries.map((entry, i) => (i === index ? { ...entry, ...patch } : entry)),
    );
  };

  const removeEntry = (index: number) => {
    setDynamicEntries((entries) => entries.filter((_, i) => i !== index));
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (checkRef.current !== null) return;

    if (new Date(endTime) <= new Date(startTime)) {
      toast.error("End time must be after start time");
      return;
    }

    if (!hasResources) {
      toast.error("Select at least one device or add a dynamic instance");
      return;
    }

    if (overCap) {
      toast.error(`A reservation can include at most ${MAX_DYNAMIC_REQUESTS} dynamic instances`);
      return;
    }

    // Each entry expands into count repeated {template_id} items; the backend
    // treats N repetitions of a template_id as a request for N instances.
    const dynamicRequests: DynamicRequestSpec[] = dynamicEntries.flatMap((entry) =>
      Array.from({ length: entry.count }, () => ({ template_id: entry.templateId })),
    );

    if (beforeCreate) {
      const check = {};
      checkRef.current = check;
      setChecking(true);
      const go = await beforeCreate(() => checkRef.current === check);
      if (checkRef.current !== check) return;
      checkRef.current = null;
      setChecking(false);
      if (!go) return;
    }

    try {
      const created = await create.mutateAsync({
        device_ids: deviceIds,
        topology_id: topologyId,
        start_time: new Date(startTime).toISOString(),
        end_time: new Date(endTime).toISOString(),
        purpose: purpose || undefined,
        // Sent explicitly (never omitted) so "Unclassified" always clears any
        // stale value rather than falling back to a server-side default.
        purpose_category: purposeCategory === "" ? null : purposeCategory,
        // Absent and [] behave the same server-side, but omit when empty so
        // device-only requests keep their pre-dynamic wire shape.
        ...(dynamicRequests.length > 0 ? { dynamic_requests: dynamicRequests } : {}),
      });
      if (onCreated) onCreated(created);
      else toast.success("Reservation created");
      onClose();
    } catch (err: unknown) {
      // ADR 0014 phase 2 addendum (issue #34): match on the structured
      // `error` field, never the message text. A routed topology's create
      // refusal feeds the same invalid_routes into the caller's page state
      // (E4's red badge, E5's per-row reasons) instead of the generic detail
      // toast every other create failure gets.
      const routingIntentInvalid = topologyRoutingIntentInvalidDetail(err);
      if (routingIntentInvalid) {
        onRoutingIntentInvalid?.(routingIntentInvalid.invalid_routes);
        // Review fix F1/round-2 G1 (issue #34): invalid_routes carries both
        // blocking and informational (l3_duplicate_route) entries (cabling's
        // run_full_topology_validation puts the raw, unfiltered list in the
        // response body); the count must match the other two toast-count
        // sites (TopologyEditorPage.tsx's plain-save and fork-save toasts)
        // and use only blocking entries, or a refusal caused by one real
        // problem plus one duplicate note overstates the count.
        const count = routingIntentInvalid.invalid_routes.filter(isBlockingRouteProblem).length;
        toast.error(`Reservation refused: routing intent has ${count} problem${count === 1 ? "" : "s"}`);
        return;
      }
      // Issue #1939: the window conflict lists each refused device with when
      // it is free again, in the dialog; an older server's plain 409 has no
      // list and keeps the sentence toast below.
      const conflict = windowConflictDetail(err);
      if (conflict) {
        setRefused({ key: requestKey, conflict });
        toast.error(`Reservation refused: ${bookedInWindowText(conflict.conflicts.length)}`);
        return;
      }
      // Issue #2152: a device or template inventory did not find, or a line
      // that cannot be wired, is named here; the server's sentence holds ids.
      const byName =
        refusedByNameText(err, "Reservation refused", names.nameOf, (id) =>
          usableName(dynamicTemplates.find((t) => t.id === id)?.name),
        ) ??
        topologyKeepsDeviceOnCreateText(
          err,
          (id) => names.nameOf(id) ?? usableName(topologyDeviceName?.(id)),
        );
      if (byName !== null) {
        toast.error(byName, { className: BREAK_ANYWHERE_CLASS });
        return;
      }
      // Review fix F8 (issue #34): the old hand-extraction here passed an
      // object-shaped detail
      // straight to toast.error, which throws inside the Toaster (outside
      // the ErrorBoundary in App.tsx, so it blanked the whole app).
      // errorDetail is the single-sourced guard: only ever a string.
      toast.error(errorDetail(err, "Failed to create reservation"));
    }
  };

  return (
    <Modal open={open} onClose={onClose} title="Create Reservation">
      <form onSubmit={handleSubmit} className="space-y-4">
        <p className="text-sm text-gray-600">
          {deviceIds.length} device{deviceIds.length !== 1 ? "s" : ""} selected
        </p>

        <div>
          <p className="block text-sm font-medium text-gray-700 mb-1">Dynamic instances</p>
          {dynamicEntries.length === 0 && (
            <p className="text-xs text-gray-500 mb-2">
              Book hypervisor-backed instances from a dynamic template.
            </p>
          )}
          <div className="space-y-2">
            {dynamicEntries.map((entry, i) => (
              <div key={i} className="flex items-center gap-2">
                <select
                  aria-label={`Dynamic template ${i + 1}`}
                  value={entry.templateId}
                  onChange={(e) => updateEntry(i, { templateId: e.target.value })}
                  className="flex-1 border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                >
                  {/* An entry the canvas brought is shown as itself, also while the
                      list is out, after it failed, and when the list lacks it. */}
                  {!dynamicTemplates.some((t) => t.id === entry.templateId) && (
                    <option value={entry.templateId}>
                      {templateLabel(entry.templateId, dynamicTemplatesQuery, isAdmin).text}
                    </option>
                  )}
                  {dynamicTemplates.map((t) => (
                    <option key={t.id} value={t.id}>
                      {t.name}
                    </option>
                  ))}
                </select>
                <input
                  aria-label={`Instance count ${i + 1}`}
                  type="number"
                  min={1}
                  max={MAX_DYNAMIC_REQUESTS}
                  value={entry.count}
                  onChange={(e) => updateEntry(i, { count: clampCount(e.target.valueAsNumber) })}
                  className="w-20 border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
                />
                <button
                  type="button"
                  aria-label={`Remove dynamic request ${i + 1}`}
                  onClick={() => removeEntry(i)}
                  className="text-xs text-red-600 hover:text-red-800 px-2 py-1 rounded hover:bg-red-50"
                >
                  Remove
                </button>
              </div>
            ))}
          </div>
          <button
            type="button"
            onClick={addEntry}
            disabled={dynamicTemplates.length === 0}
            className="mt-2 text-sm font-medium text-blue-600 hover:text-blue-800 disabled:opacity-50 disabled:cursor-not-allowed"
          >
            Add dynamic instance
          </button>
          {dynamicTemplatesState === "loading" && (
            <p className="text-xs text-gray-400 mt-1">Loading dynamic templates...</p>
          )}
          {dynamicTemplatesState === "empty" && (
            <p className="text-xs text-gray-400 mt-1">No dynamic templates available</p>
          )}
          <ReadFailure
            what="dynamic templates"
            query={dynamicTemplatesQuery}
            isValid={isList}
            compact
            className="mt-1"
          />
          {overCap && (
            <p role="alert" className="text-xs text-red-600 mt-1">
              A reservation can include at most {MAX_DYNAMIC_REQUESTS} dynamic instances
            </p>
          )}
        </div>

        <div>
          <label htmlFor="res-start" className="block text-sm font-medium text-gray-700 mb-1">
            Start time
          </label>
          <input
            id="res-start"
            type="datetime-local"
            required
            value={startTime}
            onChange={(e) => setStartTime(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>

        <div>
          <label htmlFor="res-end" className="block text-sm font-medium text-gray-700 mb-1">
            End time
          </label>
          <input
            id="res-end"
            type="datetime-local"
            required
            value={endTime}
            onChange={(e) => setEndTime(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
          />
        </div>

        {refusedNow && (
          <div role="alert">
            <BusyDeviceList
              devices={refusedAsBusy(refusedNow)}
              nameOf={nameOf}
              heading="Not created: booked in this window"
              className="border-red-200 bg-red-50"
            />
          </div>
        )}
        {/* Stays mounted while a refusal is shown, asking nothing then, so the
            window typed after a refusal waits for the pause like any other
            change (issue #1968); keyed on `open`, so a dialog that opens with
            a complete window asks at once. */}
        <WindowAvailability
          key={open ? "open" : "closed"}
          request={refusedNow ? null : availabilityRequest}
          nameOf={nameOf}
        />

        <div>
          <label htmlFor="res-purpose" className="block text-sm font-medium text-gray-700 mb-1">
            Purpose (optional)
          </label>
          <input
            id="res-purpose"
            type="text"
            value={purpose}
            onChange={(e) => setPurpose(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            placeholder="Testing, deployment, etc."
          />
        </div>

        <div>
          <label htmlFor="res-purpose-category" className="block text-sm font-medium text-gray-700 mb-1">
            Purpose category (optional)
          </label>
          <select
            id="res-purpose-category"
            value={purposeCategory}
            disabled={!categoriesRead}
            onChange={(e) => handlePurposeCategorySelect(e.target.value)}
            className="w-full border border-gray-300 rounded-lg px-3 py-2 text-sm focus:outline-none focus:ring-2 focus:ring-blue-500 disabled:opacity-50"
          >
            <option value="">Unclassified</option>
            {categoryOptions.map((c) => (
              <option key={c} value={c}>
                {purposeCategoryLabel(c)}
              </option>
            ))}
          </select>
          <ReadFailure
            what="the purpose categories"
            query={purposeCategories}
            isValid={isCategoryAnswer}
            note="You can create the reservation without a category."
            compact
            className="mt-1"
          />
          {purposeClassificationEnabled && (
            <div className="mt-1.5">
              {suggestion ? (
                <div className="flex flex-wrap items-center gap-1.5" title={suggestion.rationale}>
                  <span className="text-xs text-gray-500">
                    Suggested: {purposeCategoryLabel(suggestion.top_category)}{" "}
                    {Math.round((suggestion.distribution[0]?.probability ?? 0) * 100)}%
                  </span>
                  {topSuggestions.map((d, i) => (
                    <span
                      key={d.category}
                      className={`text-xs px-1.5 py-0.5 rounded ${
                        i === 0 ? "bg-blue-100 text-blue-800 font-medium" : "bg-blue-50 text-blue-700"
                      }`}
                    >
                      {purposeCategoryLabel(d.category)} {Math.round(d.probability * 100)}%
                    </span>
                  ))}
                </div>
              ) : (
                suggestionFailed && (
                  <span className="text-xs text-gray-400">Suggestion unavailable</span>
                )
              )}
            </div>
          )}
        </div>

        <div className="flex justify-end gap-3 pt-2">
          <button
            type="button"
            onClick={onClose}
            className="px-4 py-2 text-sm font-medium text-gray-700 bg-gray-100 rounded-lg hover:bg-gray-200 transition-colors"
          >
            Cancel
          </button>
          <button
            type="submit"
            disabled={creating || !hasResources || overCap}
            aria-busy={creating}
            className="px-4 py-2 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 disabled:opacity-50 transition-colors"
          >
            {creating ? "Creating..." : "Create"}
          </button>
        </div>
      </form>
    </Modal>
  );
}
