import { useState, useMemo, useRef, useEffect, useId } from "react";
import type { MouseEvent } from "react";
import { Modal } from "@/components/ui/Modal";
import { useAvailability, useUpdateReservation } from "@/api/reservations";
import { usePaginatedDevices } from "@/api/inventory";
import { useDeviceNames } from "@/hooks/useDeviceNames";
import toast from "react-hot-toast";
import { TAKE_LINE_OFF_IN_LIVE_EDIT_TEXT } from "@/lib/deviceSetAfterSave";
import { toastReservationChangeFailure } from "@/lib/windowConflictToast";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { MoreMatchesNotice } from "@/components/ui/MoreMatchesNotice";
import { loadState, noItems } from "@/lib/loadState";
import {
  MAX_TIMER_DELAY_MS,
  editDevicesAvailabilityRequest,
  nextAvailabilityRecheck,
} from "@/lib/availability";
import { freeFromText } from "@/lib/errors";
import type { DeviceAvailability, Reservation } from "@/types/reservation.types";
import { AvailabilityCheckFailed, BusyBadge, BusyFreeFrom } from "./WindowAvailability";
import { OwnerAccessNotice, OwnerCannotSee } from "@/components/devices/OwnerDeviceAccess";
import { useOwnerDeviceAccess } from "@/hooks/useOwnerDeviceAccess";
import { ownerCannotSeeLabel } from "@/lib/ownerDeviceAccess";

interface Props {
  reservation: Reservation;
  open: boolean;
  onClose: () => void;
  onUpdated: () => void;
}

/** Candidates the Add Devices list asks for in one request. */
export const EDIT_DEVICES_PAGE_SIZE = 50;

/**
 * The accessible name of a busy candidate's row (issue #1939): the device's
 * name, that it is busy, and when it is free, the same words the row shows.
 */
function busyRowLabel(name: string, busy: DeviceAvailability): string {
  return busy.free_at === null
    ? `${name}: busy in this window`
    : `${name}: busy in this window, ${freeFromText(busy.free_at, busy.free_at_is_lower_bound)}`;
}

export function EditDevicesModal({ reservation, open, onClose, onUpdated }: Props) {
  const [selectedIds, setSelectedIds] = useState<Set<string>>(
    () => new Set(reservation.device_ids),
  );
  const [search, setSearch] = useState("");
  const update = useUpdateReservation();

  // Candidates match the reservation's topology type. Only an ACTIVE row holds its
  // devices, so only there must an added device be AVAILABLE now. A PENDING row
  // holds nothing until its window starts, so, like a new booking for a future
  // window, the server's window conflict check decides and the list is not
  // filtered by current status (issue #999).
  // One page of candidates: past it, MoreMatchesNotice says how many match and
  // the search narrows the list (issue #1590). A failed read shows LoadError,
  // never "No available devices found". While a new search is on its way the
  // previous rows stay (keepPreviousData) and the notice is hidden, since its
  // count belongs to the previous search.
  const availableQuery = usePaginatedDevices(
    {
      topology_type: reservation.topology_type,
      status: reservation.status === "PENDING" ? undefined : "AVAILABLE",
      dut_only: true,
      search: search || undefined,
    },
    0,
    EDIT_DEVICES_PAGE_SIZE,
  );
  const availableState = loadState(availableQuery, noItems);
  const availableData = availableState === "loaded" ? availableQuery.data : undefined;
  const availableDevices = useMemo(() => availableData?.items ?? [], [availableData]);

  // Issue #1939: a device another booking holds in this reservation's window
  // is shown busy with when it is free again, and cannot be added; nothing
  // inventory reads now can see a future booking (RES-HOLD-1). Asked for the
  // candidates on screen and the devices added so far. The answer is advice:
  // while it is loading or after it failed, every candidate stays addable and
  // Save stays enabled, since the server judges the save.
  //
  // Issue #1970: the server judges an add from its own clock at save time, so
  // `now` moves on while the dialog is open: whenever the clock passes a busy
  // answer's `free_at` inside the window (`nextAvailabilityRecheck`), `now` is
  // read again, the window starts there, and the device is asked about anew.
  const [now, setNow] = useState(() => new Date());
  const availabilityRequest = useMemo(
    () =>
      editDevicesAvailabilityRequest(
        reservation,
        [...availableDevices.map((d) => d.id), ...selectedIds],
        now,
      ),
    [reservation, availableDevices, selectedIds, now],
  );
  const availability = useAvailability(availabilityRequest);
  const recheckAt = useMemo(
    () => nextAvailabilityRecheck(availability.data ?? [], now, reservation.end_time),
    [availability.data, now, reservation.end_time],
  );
  useEffect(() => {
    if (recheckAt === null) return;
    // A timer that fires before the clock reaches `recheckAt` sets an earlier
    // `now`, which runs this effect again for the time left.
    const delay = Math.min(Math.max(recheckAt - Date.now(), 0), MAX_TIMER_DELAY_MS);
    const timer = setTimeout(() => setNow(new Date()), delay);
    return () => clearTimeout(timer);
  }, [recheckAt, now]);
  const answerById = useMemo(() => {
    const map = new Map<string, DeviceAvailability>();
    for (const d of availability.data ?? []) map.set(d.device_id, d);
    return map;
  }, [availability.data]);
  const busyAnswer = (id: string): DeviceAvailability | null => {
    const answer = answerById.get(id);
    return answer && !answer.free ? answer : null;
  };

  // Issue #2169: an admin adds to another user's reservation only devices its
  // owner can see (RES-PATCH-7), so a candidate the owner cannot see is marked,
  // from the save's own judge, and cannot be added. It is marked, not removed:
  // the "more match" count is the server's. Without an answer nothing is marked.
  const ownerAccess = useOwnerDeviceAccess(reservation);

  // The selected devices' names, through the shared name source (issue #2141):
  // the device listing, and one batch read for the ids it lacks, such as the
  // instance devices a dynamic request booked. Asked for the reservation's own
  // devices and those added since, so removing one asks nothing new. Where no
  // name can be had the selected list writes words and the refusal toast
  // `Unknown device`, never the id (issue #2140).
  const askedIds = useMemo(
    () => [...reservation.device_ids, ...selectedIds],
    [reservation.device_ids, selectedIds],
  );
  const names = useDeviceNames(askedIds);

  const handleToggle = (id: string) => {
    setSelectedIds((prev) => {
      const next = new Set(prev);
      if (next.has(id)) {
        next.delete(id);
      } else {
        next.add(id);
      }
      return next;
    });
  };

  // Focus after an Add or Remove (issue #1405, WCAG 2.4.3). The activated
  // button leaves its list, so focus would fall back to the dialog and the next
  // Tab would start at the top again. Instead it moves to the control that
  // takes its place in the same list: the next one, else the previous one,
  // else the search box. Only a button that held focus hands it on, so a
  // mouse click where the browser does not focus buttons moves nothing.
  const addListRef = useRef<HTMLDivElement>(null);
  const selectedListRef = useRef<HTMLDivElement>(null);
  const searchRef = useRef<HTMLInputElement>(null);
  // The request is state, not a ref, so the click handler touches no ref (the
  // react-hooks/refs rule, see WiringDialog); each activation sets a new
  // object, so the effect runs once per request, after the toggle committed.
  const [focusRequest, setFocusRequest] = useState<{
    list: "add" | "selected";
    index: number;
  } | null>(null);
  const rowIdBase = useId();

  const activate = (
    e: MouseEvent<HTMLButtonElement>,
    id: string,
    list: "add" | "selected",
    index: number,
  ) => {
    if (document.activeElement === e.currentTarget) setFocusRequest({ list, index });
    handleToggle(id);
  };

  useEffect(() => {
    if (!focusRequest) return;
    const container = focusRequest.list === "add" ? addListRef.current : selectedListRef.current;
    const buttons = container?.querySelectorAll<HTMLButtonElement>("button") ?? [];
    const target = buttons[Math.min(focusRequest.index, buttons.length - 1)] ?? searchRef.current;
    target?.focus();
  }, [focusRequest]);

  const handleSave = async () => {
    if (selectedIds.size === 0) {
      toast.error("At least one device must be selected");
      return;
    }
    try {
      await update.mutateAsync({
        id: reservation.id,
        data: { device_ids: Array.from(selectedIds) },
      });
      toast.success("Reservation devices updated");
      onUpdated();
      onClose();
    } catch (err: unknown) {
      // A window conflict names each refused device and when it is free
      // again (issue #1939); any other refusal is the server's sentence.
      // A device the name map does not hold reads as words in the toast, never
      // its id (issue #2140, `windowConflictLines`).
      toastReservationChangeFailure(
        err,
        "Failed to update devices",
        names.nameOf,
        TAKE_LINE_OFF_IN_LIVE_EDIT_TEXT,
      );
    }
  };

  const hasChanges = useMemo(() => {
    const original = new Set(reservation.device_ids);
    if (original.size !== selectedIds.size) return true;
    for (const id of selectedIds) {
      if (!original.has(id)) return true;
    }
    return false;
  }, [reservation.device_ids, selectedIds]);

  return (
    <Modal open={open} onClose={onClose} title="Edit Reservation Devices" className="max-w-2xl">
      <div className="space-y-4">
        {/* Current devices */}
        <div>
          <h4 className="text-xs font-medium text-gray-500 uppercase mb-2">
            {/* A polite status region, the list pages' selection-count pattern:
                an add or remove is announced by the new count. */}
            <span role="status" aria-live="polite">
              Selected Devices ({selectedIds.size})
            </span>
          </h4>
          <div ref={selectedListRef} className="border border-gray-200 rounded max-h-40 overflow-y-auto">
            {selectedIds.size === 0 ? (
              <p className="text-sm text-gray-400 text-center py-3">No devices selected</p>
            ) : (
              Array.from(selectedIds).map((id, index) => (
                <div
                  key={id}
                  className="flex items-center justify-between px-3 py-1.5 border-b border-gray-100 last:border-b-0"
                >
                  <span className="flex flex-wrap items-center gap-2">
                    <span
                      className={`text-sm ${names.label(id).named ? "text-gray-700" : "text-gray-500"}`}
                    >
                      {names.text(id)}
                    </span>
                    {ownerAccess.refuses(id) ? (
                      <OwnerCannotSee ownerName={ownerAccess.ownerName} />
                    ) : (
                      busyAnswer(id) && (
                        <>
                          <BusyBadge />
                          <BusyFreeFrom device={busyAnswer(id)!} />
                        </>
                      )
                    )}
                  </span>
                  <button
                    type="button"
                    onClick={(e) => activate(e, id, "selected", index)}
                    className="text-xs text-red-500 hover:text-red-700 px-1.5 py-0.5"
                  >
                    Remove
                  </button>
                </div>
              ))
            )}
          </div>
        </div>

        {/* Add devices */}
        <div>
          <h4 className="text-xs font-medium text-gray-500 uppercase mb-2">Add Devices</h4>
          <input
            ref={searchRef}
            type="text"
            placeholder="Search available devices..."
            aria-label="Search available devices"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            className="w-full border border-gray-300 rounded px-3 py-1.5 text-sm mb-2"
          />
          <LoadErrorNotice
            what="available devices"
            query={availableQuery}
            isEmpty={noItems}
            className="mb-2"
          />
          {availability.isError && (
            <AvailabilityCheckFailed
              error={availability.error}
              onRetry={() => void availability.refetch()}
              retrying={availability.isFetching}
              className="mb-2"
            />
          )}
          <OwnerAccessNotice access={ownerAccess} className="mb-2" />
          <div ref={addListRef} className="border border-gray-200 rounded max-h-48 overflow-y-auto">
            {availableState === "loading" && (
              <p className="text-sm text-gray-400 text-center py-3">Loading...</p>
            )}
            {availableState === "error" && (
              <LoadError
                what="available devices"
                error={availableQuery.error}
                onRetry={() => void availableQuery.refetch()}
                retrying={availableQuery.isFetching}
                className="m-2"
              />
            )}
            {availableState === "empty" && (
              <p className="text-sm text-gray-400 text-center py-3">No available devices found</p>
            )}
            {(() => {
              // A busy candidate is a plain row, not a button, so it cannot be
              // added; the focus hand-on after an Add counts only the buttons.
              // Like a port that cannot be picked (PortColumn), it is exposed
              // as a disabled button out of the Tab order, named for the
              // device, that it is busy, and when it is free, with its
              // template as the description, as the Add rows are. A device the
              // reservation's owner cannot see (issue #2169) is the same row
              // with that reason, whether or not it is busy too: waiting for it
              // to be free would not help.
              let addIndex = 0;
              return availableDevices
                .filter((d) => !selectedIds.has(d.id))
                .map((d) => {
                  const hidden = ownerAccess.refuses(d.id);
                  const busy = busyAnswer(d.id);
                  if (hidden || busy) {
                    return (
                      <div
                        key={d.id}
                        role="button"
                        aria-disabled="true"
                        tabIndex={-1}
                        aria-label={
                          hidden || !busy
                            ? `${d.name}: ${ownerCannotSeeLabel(ownerAccess.ownerName)}`
                            : busyRowLabel(d.name, busy)
                        }
                        aria-describedby={d.template_name ? `${rowIdBase}-template-${d.id}` : undefined}
                        className="w-full flex items-center justify-between gap-2 px-3 py-1.5 border-b border-gray-100 last:border-b-0"
                      >
                        <span>
                          <span className="text-sm text-gray-500">{d.name}</span>
                          <span id={`${rowIdBase}-template-${d.id}`} className="text-xs text-gray-400 ml-2">
                            {d.template_name}
                          </span>
                        </span>
                        <span className="flex flex-wrap items-center justify-end gap-2">
                          {hidden || !busy ? (
                            <OwnerCannotSee ownerName={ownerAccess.ownerName} />
                          ) : (
                            <>
                              <BusyBadge />
                              <BusyFreeFrom device={busy} />
                            </>
                          )}
                        </span>
                      </div>
                    );
                  }
                  const index = addIndex++;
                  return (
                    // The whole row is one native button (issue #1405), so Tab
                    // reaches it and Enter or Space adds the device; there is no
                    // second click handler on a wrapper to fire twice. The name
                    // replaces the visible content, so the template, which sighted
                    // users see, is carried as the description.
                    <button
                      key={d.id}
                      type="button"
                      aria-label={`Add ${d.name}`}
                      aria-describedby={d.template_name ? `${rowIdBase}-template-${d.id}` : undefined}
                      className="w-full flex items-center justify-between px-3 py-1.5 text-left border-b border-gray-100 last:border-b-0 hover:bg-gray-50 cursor-pointer focus:outline-none focus:ring-2 focus:ring-inset focus:ring-blue-500"
                      onClick={(e) => activate(e, d.id, "add", index)}
                    >
                      <span>
                        <span className="text-sm text-gray-700">{d.name}</span>
                        <span id={`${rowIdBase}-template-${d.id}`} className="text-xs text-gray-400 ml-2">
                          {d.template_name}
                        </span>
                      </span>
                      <span className="text-xs text-blue-600">Add</span>
                    </button>
                  );
                });
            })()}
          </div>
          {availableData && !availableQuery.isPlaceholderData && (
            <MoreMatchesNotice
              shown={availableData.items.length}
              total={availableData.total}
              noun="devices"
              className="mt-1"
            />
          )}
        </div>

        {/* Actions */}
        <div className="flex gap-2 pt-2 border-t border-gray-200">
          <button
            onClick={handleSave}
            disabled={update.isPending || !hasChanges}
            className="text-sm px-3 py-1.5 rounded bg-gray-900 text-white hover:bg-gray-800 disabled:opacity-50"
          >
            {update.isPending ? "Saving..." : "Save Changes"}
          </button>
          <button
            onClick={onClose}
            className="text-sm px-3 py-1.5 rounded border border-gray-300 text-gray-600 hover:bg-gray-50"
          >
            Cancel
          </button>
        </div>
      </div>
    </Modal>
  );
}
