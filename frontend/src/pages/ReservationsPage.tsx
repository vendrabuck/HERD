import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useLocation, useNavigate } from "react-router-dom";
import { reservationToOpen } from "@/lib/openReservation";
import toast from "react-hot-toast";
import { ChevronUp, ChevronDown } from "lucide-react";
import {
  useBulkReservationAction,
  useCancelReservation,
  useReleaseReservation,
  usePaginatedReservations,
  usePurposeCategories,
} from "@/api/reservations";
import type { ReservationSort } from "@/api/reservations";
import { useAllDeviceNames } from "@/api/inventory";
import { useTopologyNames } from "@/api/topologies";
import { topologyNameText, type TopologyNameText } from "@/lib/topologyNames";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import type { SortState } from "@/stores/preferencesStore";
import { isAdminRole } from "@/lib/roles";
import { canCancelAs, canReleaseAs } from "@/lib/reservationStatus";
import { errorDetail } from "@/lib/errors";
import { toastBulkOutcome } from "@/lib/removalOutcome";
import {
  applySettled,
  confirmDescription,
  confirmLabel,
  confirmTitle,
  keepLabel,
  noneEligibleMessage,
  partitionSelection,
  summarizeOutcome,
} from "@/lib/reservationBulk";
import type { BulkAction } from "@/lib/reservationBulk";
import {
  EMPTY_RESERVATION_FILTER,
  PERIOD_LABELS,
  PURPOSE_CATEGORY_NONE,
  RESERVATION_PERIODS,
  RESERVATION_STATUSES,
  STATUS_LABELS,
  parseSavedReservationFilter,
  reservationListFilters,
  serializeReservationFilter,
} from "@/lib/reservationFilters";
import type {
  ReservationFilterState,
  ReservationPeriod,
  ReservationSavedFilter,
} from "@/lib/reservationFilters";
import { purposeCategoryLabel } from "@/lib/purposeCategories";
import {
  CANCELLED_HELD_SHORT,
  CANCELLED_HELD_TEXT,
  activityCellText,
  activitySentence,
} from "@/lib/activity";
import {
  ROW_PRIMARY_CONTROL_CLASS,
  reservationOpenLabel,
  rowClick,
  shortPurpose,
} from "@/lib/rowNavigation";
import { Pagination } from "@/components/ui/Pagination";
import { FilterSelect, ListFilterLayout, ListFilterPanel } from "@/components/ui/ListFilterPanel";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { ReservationDetailModal } from "@/components/reservations/ReservationDetailModal";
import { CreateReservationModal } from "@/components/reservations/CreateReservationModal";
import { PurposeCategoryTag } from "@/components/reservations/PurposeCategoryTag";
import { StatusBadge } from "@/components/ui/StatusBadge";
import { EmptyState } from "@/components/ui/EmptyState";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { FilterListError } from "@/components/ui/FilterListError";
import { loadState } from "@/lib/loadState";
import { rowsOnScreen, type RowsOnScreen } from "@/lib/rowsOnScreen";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { useCheckedFilter } from "@/hooks/useCheckedFilter";
import { useReservationLocks } from "@/hooks/useReservationLocks";
import { useRestartOnLatePreferences } from "@/hooks/useRestartOnLatePreferences";
import type {
  Reservation,
  ReservationSortField,
  ReservationStatus,
} from "@/types/reservation.types";

// The sortable columns on this page (issue #844): each maps a visible column
// heading to one backend-allowlisted field. Period shows both start and end
// time in one column; it sorts by start_time; there is no separate heading
// for end_time so that field has no UI control here (still reachable through
// the API directly). ID, Topology (the topology's name, issue #2140), Type,
// and Devices are not in the backend allowlist and stay plain headings.
const SORTABLE_COLUMN_FIELDS: ReservationSortField[] = [
  "user_id",
  "status",
  "start_time",
  "purpose_category",
];

const SORT_PAGE_KEY = "reservations";
// savedFilters key for the search and filters (issue #959).
const FILTER_PAGE_KEY = "reservations";

// Today's default ordering (created_at desc, see reservation_service.py); used
// both as the query sent when nothing is persisted and as what a third click
// clears back to. created_at has no column on this page, so it is never shown
// as "active" in a header, only applied silently.
const DEFAULT_SORT: SortState = { sortBy: "created_at", sortDir: "desc" };

function isSortableColumnField(value: string): value is ReservationSortField {
  return (SORTABLE_COLUMN_FIELDS as string[]).includes(value);
}

interface SortableHeaderProps {
  label: string;
  field: ReservationSortField;
  active: boolean;
  direction: "asc" | "desc";
  onSort: (field: ReservationSortField) => void;
}

function SortableHeader({ label, field, active, direction, onSort }: SortableHeaderProps) {
  return (
    <th
      scope="col"
      aria-sort={active ? (direction === "asc" ? "ascending" : "descending") : "none"}
      className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide"
    >
      <button
        type="button"
        onClick={() => onSort(field)}
        className="flex items-center gap-1 hover:text-gray-900"
      >
        {label}
        {active &&
          (direction === "asc" ? (
            <ChevronUp className="w-3 h-3" aria-hidden="true" />
          ) : (
            <ChevronDown className="w-3 h-3" aria-hidden="true" />
          ))}
      </button>
    </th>
  );
}

const NO_SELECTION: ReadonlySet<string> = new Set();

const NOTHING_SENT_TEXT =
  "Nothing was sent: every selected reservation was already sent and the list has not been read again yet.";

/**
 * The Activity column (issue #1946, RES-ACTIVITY-12): `<A> of <R> h`, the full
 * sentence in the title, a dash when the row is not measured, a cancelled row's
 * measured hours labelled (CANCELLED_HELD_SHORT, CANCELLED_HELD_TEXT), and the holder's long-running test
 * declaration (issue #1943, RES-LONGRUN-7) beside the figure, so a reservation
 * busy on purpose never reads as untouched.
 */
function ActivityCell({ reservation }: { reservation: Reservation }) {
  const activity = reservation.activity;
  const measured = !!activity && activity.measured;
  const cancelled = measured && reservation.status === "CANCELLED";
  const title = measured
    ? activitySentence(activity.active_device_hours, activity.reserved_device_hours) +
      (cancelled ? `. ${CANCELLED_HELD_TEXT}` : "")
    : undefined;
  return (
    <td className="px-2.5 py-3 text-sm text-gray-600">
      <div className="flex flex-wrap items-center gap-1">
        <span className="tabular-nums whitespace-nowrap" title={title}>
          {measured
            ? activityCellText(activity.active_device_hours, activity.reserved_device_hours)
            : "-"}
        </span>
        {reservation.long_running_declared_at && (
          <span className="text-xs px-1.5 py-0.5 rounded border border-gray-300 text-gray-700 font-medium whitespace-nowrap">
            Long-running test
          </span>
        )}
      </div>
      {cancelled && (
        <div className="text-xs text-gray-500 whitespace-nowrap">{CANCELLED_HELD_SHORT}</div>
      )}
    </td>
  );
}

/**
 * The Topology cell (issue #2140, RES-LIST-15): the topology's name, operator
 * text in its own <bdi> (issue #1854) cut to the cell with the whole name in
 * the title; words in quiet gray where the name cannot be had; `-` for a row
 * with no topology. Never the topology's id.
 */
function TopologyCell({ text }: { text: TopologyNameText | null }) {
  if (text === null) {
    return <td className="px-2.5 py-3 text-sm text-gray-500">-</td>;
  }
  if ("words" in text) {
    return <td className="px-2.5 py-3 text-sm text-gray-400">{text.words}</td>;
  }
  return (
    <td className="px-2.5 py-3 text-sm text-gray-700 max-w-32 truncate" title={text.name}>
      <bdi>{containedText(text.name)}</bdi>
    </td>
  );
}

function ReservationRow({
  reservation,
  topologyName,
  selected,
  rows,
  onToggleSelected,
  onClick,
}: {
  reservation: Reservation;
  topologyName: TopologyNameText | null;
  selected: boolean;
  /** Makes the checkbox, Cancel, and Release unavailable while the rows do not answer the filters shown. */
  rows: RowsOnScreen<Reservation>;
  onToggleSelected: () => void;
  onClick: () => void;
}) {
  const cancel = useCancelReservation();
  const release = useReleaseReservation();
  // The reservation's lock (issue #1799), shared with the detail modal and
  // the bulk actions: while it is held the row's Cancel and Release are held
  // and its checkbox is disabled.
  const locks = useReservationLocks();
  const locked = locks.isLocked(reservation.id);
  const user = useAuthStore((s) => s.user);
  const mayRelease = canReleaseAs(reservation, user);
  const mayCancel = canCancelAs(reservation, user);
  const [confirmCancelOpen, setConfirmCancelOpen] = useState(false);
  // A change of view closes the confirmation (as on TopologyPage, issue #2252).
  if (confirmCancelOpen && rows.outdated) setConfirmCancelOpen(false);
  const shortId = reservation.id.slice(0, 8);
  const confirmPurpose = shortPurpose(reservation.purpose);

  const start = new Date(reservation.start_time).toLocaleDateString();
  const end = new Date(reservation.end_time).toLocaleDateString();

  return (
    <tr
      className={`border-b border-gray-100 hover:bg-gray-50 cursor-pointer ${selected ? "bg-blue-50" : ""}`}
      onClick={rowClick(onClick)}
    >
      <td className="px-2.5 py-3 w-8" onClick={(e) => e.stopPropagation()}>
        <input
          type="checkbox"
          checked={selected}
          onChange={onToggleSelected}
          disabled={locked}
          {...rows.checkboxProps}
          aria-label={`Select reservation ${shortId}`}
          className="h-4 w-4 rounded border-gray-300"
        />
      </td>
      <td className="px-2.5 py-3 text-sm font-mono text-gray-500">
        {/* The reservation detail is a dialog, not a route, so the primary
            control is a button (issue #1317). */}
        <button
          type="button"
          onClick={onClick}
          aria-label={reservationOpenLabel(shortId, reservation.purpose)}
          className={ROW_PRIMARY_CONTROL_CLASS}
        >
          {shortId}
        </button>
      </td>
      <td
        className="px-2.5 py-3 text-sm text-gray-500 max-w-20 truncate"
        title={reservation.owner_name || reservation.user_id}
      >
        {reservation.owner_name || reservation.user_id.slice(0, 8)}
      </td>
      <td className="px-2.5 py-3 text-sm">
        <StatusBadge status={reservation.status} />
      </td>
      <TopologyCell text={topologyName} />
      <td className="px-2.5 py-3 text-sm">
        <span className="text-xs px-1.5 py-0.5 rounded bg-gray-100 text-gray-600">
          {reservation.topology_type}
        </span>
      </td>
      <td className="px-2.5 py-3 text-sm text-gray-600 tabular-nums">
        {reservation.device_ids.length} device{reservation.device_ids.length !== 1 ? "s" : ""}
      </td>
      <td className="px-2.5 py-3 text-sm text-gray-500 tabular-nums">{start} to {end}</td>
      <ActivityCell reservation={reservation} />
      {/* Purpose is the flexible column: it takes the leftover width and clamps
          to two lines (full text in the title), so a long purpose never pushes
          the row actions out of the card beside the filter panel (issue #959). */}
      <td className="px-2.5 py-3 text-sm text-gray-500 w-full">
        <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
          <span
            className="min-w-0 line-clamp-2 [overflow-wrap:anywhere]"
            title={reservation.purpose ?? undefined}
          >
            {reservation.purpose ?? "-"}
          </span>
          <PurposeCategoryTag category={reservation.purpose_category} />
        </div>
      </td>
      <td className="px-2.5 py-3 text-sm whitespace-nowrap" onClick={(e) => e.stopPropagation()}>
        {/* Details comes first and is on every row: the short id opens the
            same dialog, but a newcomer does not read an id as the way in.
            Cancel comes next, as in the detail modal: a list refresh
            (issue #1331) that adds Release never moves Cancel, so a click
            aimed at Cancel cannot land on Release, which has no confirm. */}
        <div className="flex gap-1">
          <button
            type="button"
            onClick={onClick}
            aria-label={`Details of reservation ${shortId}`}
            className="text-xs text-blue-600 hover:text-blue-700 px-2 py-1 rounded hover:bg-blue-50 transition-colors"
          >
            Details
          </button>
          {mayCancel && (
            <button
              {...rows.rowAction(locked, () => setConfirmCancelOpen(true))}
              aria-label={`Cancel reservation ${shortId}`}
              className={`text-xs text-red-600 hover:text-red-800 px-2 py-1 rounded hover:bg-red-50 ${rows.rowActionClass}`}
            >
              Cancel
            </button>
          )}
          {mayRelease && (
            <button
              {...rows.rowAction(locked, () => {
                void locks.send(reservation.id, () => release.mutateAsync(reservation.id));
              })}
              aria-label={`Release reservation ${shortId}`}
              className={`text-xs text-green-600 hover:text-green-800 px-2 py-1 rounded hover:bg-green-50 ${rows.rowActionClass}`}
            >
              Release
            </button>
          )}
        </div>
        <ConfirmDialog
          open={confirmCancelOpen}
          title="Cancel Reservation"
          description={
            // Names the reservation (issue #1331 review): a refreshing list can
            // reorder its rows while the confirm is open. The purpose, cut as in
            // the row's control name, is operator text in its own <bdi> (issue #1854).
            <>
              Cancel reservation {shortId}
              {confirmPurpose && (
                <>
                  {" "}
                  (&quot;<bdi className={BREAK_ANYWHERE_CLASS}>{containedText(confirmPurpose)}</bdi>&quot;)
                </>
              )}
              ? This releases its devices and cannot be undone.
            </>
          }
          confirmLabel="Cancel reservation"
          cancelLabel="Keep reservation"
          destructive
          onConfirm={() => {
            // A closed dialog's Confirm is still in the page: it sends nothing.
            if (!confirmCancelOpen) return;
            setConfirmCancelOpen(false);
            void locks.send(reservation.id, () => cancel.mutateAsync(reservation.id));
          }}
          onCancel={() => setConfirmCancelOpen(false)}
        />
      </td>
    </tr>
  );
}

export function ReservationsPage() {
  const [skip, setSkip] = useState(0);
  // A reservation another page asked to open (lib/openReservation.ts): shown
  // at once, then dropped from the history entry so it opens only this once.
  // Read per navigation (location.key), not only on mount: Open reservation
  // can be pressed while this page is already showing, which navigates here
  // again without remounting it. The replace swaps the entry in place, so no
  // history entry is added and a reload or a return to it opens nothing.
  const location = useLocation();
  const navigate = useNavigate();
  const [selectedReservation, setSelectedReservation] = useState<Reservation | null>(() =>
    reservationToOpen(location.state),
  );
  const { key: locationKey, state: locationState, pathname, search } = location;
  useEffect(() => {
    const requested = reservationToOpen(locationState);
    if (!requested) return;
    // Intentional state sync: opening the dialog a navigation asked for.
    // eslint-disable-next-line react-hooks/set-state-in-effect
    setSelectedReservation(requested);
    navigate({ pathname, search }, { replace: true, state: null });
    // Each navigation has its own key, so the state is read once per entry.
  }, [locationKey, locationState, navigate, pathname, search]);
  const [createOpen, setCreateOpen] = useState(false);
  const [showAll, setShowAll] = useState(false);
  const [confirmAction, setConfirmAction] = useState<BulkAction | null>(null);
  const bulk = useBulkReservationAction();
  const locks = useReservationLocks();
  const user = useAuthStore((s) => s.user);
  const isAdmin = isAdminRole(user?.role);
  const limit = 50;
  // `showAll` is admin-only; a non-admin never sets it, so the query stays
  // scoped to the caller's own reservations (issue #340).
  const allReservations = isAdmin && showAll;

  // Persisted sort choice (issue #844), keyed per page like getPageSize/
  // setPageSize (#599). A stored sortBy is validated against this page's own
  // column set before use: preferences are a generic bucket shared across
  // pages, so a stale or foreign value (an older build, a field later
  // dropped from the allowlist) falls back to the default rather than being
  // sent to the API as-is. No explicit choice means no sort params at all
  // (see fetchPaginatedReservations), so the backend's own default order
  // applies instead of this page re-stating it.
  const rawSortState = usePreferencesStore((s) => s.getSortState(SORT_PAGE_KEY));
  const setSortState = usePreferencesStore((s) => s.setSortState);
  const explicitSort: SortState | null =
    rawSortState && isSortableColumnField(rawSortState.sortBy) ? rawSortState : null;
  const sortState: SortState = explicitSort ?? DEFAULT_SORT;
  const sort: ReservationSort | undefined = explicitSort
    ? { sortBy: explicitSort.sortBy as ReservationSortField, sortDir: explicitSort.sortDir }
    : undefined;

  // Search and filters (issue #959), persisted in savedFilters.reservations and
  // read only through parseSavedReservationFilter, so a stale saved status or
  // period falls back to All. A null user value means the control is untouched
  // and the saved value shows; "" is an explicit All.
  const savedRaw = usePreferencesStore((s) => s.savedFilters[FILTER_PAGE_KEY]);
  const stored = useMemo(() => parseSavedReservationFilter(savedRaw), [savedRaw]);
  const setSavedFilter = usePreferencesStore((s) => s.setSavedFilter);
  const [userSearch, setUserSearch] = useState<string | null>(null);
  const searchInput = userSearch ?? stored.search;
  // The applied search: the saved value until the user types, then the
  // debounced typed value. The saved value applies at once (no debounce), so a
  // saved search that loads after mount is already in effect, and persisted
  // with every other field, before any other control can be changed.
  const [debouncedUserSearch, setDebouncedUserSearch] = useState<string | null>(null);
  const debouncedSearch = debouncedUserSearch ?? stored.search;
  const [userStatus, setUserStatus] = useState<ReservationStatus | "" | null>(null);
  const [userCategory, setUserCategory] = useState<string | null>(null);
  const [userPeriod, setUserPeriod] = useState<ReservationPeriod | "" | null>(null);
  const status = userStatus ?? stored.status;
  const period = userPeriod ?? stored.period;
  const rawCategory = userCategory ?? stored.purposeCategory;
  // The period anchor: one instant per view, refreshed when a filter changes,
  // never per request, so paging through one view stays consistent.
  const [periodNow, setPeriodNow] = useState(() => new Date().toISOString());

  // Any filter change returns to page one under a fresh period anchor.
  const restartView = () => {
    setSkip(0);
    setPeriodNow(new Date().toISOString());
  };
  useRestartOnLatePreferences(
    JSON.stringify([debouncedSearch, status, rawCategory, period, explicitSort]),
    restartView,
  );

  // A saved category is checked against the server's current list, by the rule
  // InventoryPage uses for its template (issue #2226): the category to send and
  // the category to save are two values.
  const categoriesQuery = usePurposeCategories();
  const category = useCheckedFilter(
    rawCategory,
    categoriesQuery,
    {
      has: (answer, value) => answer.categories.includes(value),
      isValid: (answer) => Array.isArray(answer?.categories),
      unchecked: [PURPOSE_CATEGORY_NONE],
    },
    restartView,
  );
  const categories = category.listFailed ? undefined : categoriesQuery.data?.categories;
  const purposeCategory = category.applied;
  const categoryPending = category.pending;

  // Every write names the one stored field the person changed: a save changes no
  // other (issue #2271).
  const latestRef = useRef<ReservationFilterState>({
    search: debouncedSearch,
    status,
    purposeCategory: category.keep,
    period,
  });
  useEffect(() => {
    latestRef.current = {
      search: debouncedSearch,
      status,
      purposeCategory: category.keep,
      period,
    };
  }, [debouncedSearch, status, category.keep, period]);
  const persistFilters = (
    patch: Partial<ReservationFilterState>,
    changed: keyof ReservationSavedFilter,
  ) => {
    latestRef.current = { ...latestRef.current, ...patch };
    setSavedFilter(FILTER_PAGE_KEY, serializeReservationFilter(latestRef.current), [changed]);
  };
  useEffect(() => {
    // Only typing arms the timer, and only when the text differs from what is
    // applied, so no stray timer can reset a page change; while the two differ
    // a timer always runs (see InventoryPage).
    if (userSearch === null || userSearch === debouncedSearch) return;
    const timer = setTimeout(() => {
      setDebouncedUserSearch(userSearch);
      restartView();
      persistFilters({ search: userSearch }, "search");
    }, 300);
    return () => clearTimeout(timer);
    // persistFilters is excluded: it is a new function at every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userSearch, debouncedSearch, setSavedFilter]);

  const changeStatus = (value: string) => {
    const next = RESERVATION_STATUSES.find((v) => v === value) ?? "";
    setUserStatus(next);
    restartView();
    persistFilters({ status: next }, "status");
  };
  const changeCategory = (value: string) => {
    setUserCategory(value);
    restartView();
    persistFilters({ purposeCategory: value }, "purpose_category");
  };
  const changePeriod = (value: string) => {
    const next = RESERVATION_PERIODS.find((v) => v === value) ?? "";
    setUserPeriod(next);
    restartView();
    persistFilters({ period: next }, "period");
  };
  const clearFilters = () => {
    setUserSearch("");
    setDebouncedUserSearch("");
    setUserStatus("");
    setUserCategory("");
    setUserPeriod("");
    restartView();
    // Every field is the person's choice, also over preferences not read yet.
    latestRef.current = { ...EMPTY_RESERVATION_FILTER };
    setSavedFilter(FILTER_PAGE_KEY, serializeReservationFilter(latestRef.current), "all");
  };

  const filters = reservationListFilters(
    { search: debouncedSearch, status, purposeCategory, period },
    periodNow,
  );
  const filtersApplied = Object.keys(filters).length > 0;
  const showClear = filtersApplied || searchInput !== "" || category.keep !== "";

  const handleSort = (field: ReservationSortField) => {
    setSkip(0);
    if (sortState.sortBy !== field) {
      setSortState(SORT_PAGE_KEY, { sortBy: field, sortDir: "asc" });
    } else if (sortState.sortDir === "asc") {
      setSortState(SORT_PAGE_KEY, { sortBy: field, sortDir: "desc" });
    } else {
      // Third click on the same heading: clear back to the default order.
      setSortState(SORT_PAGE_KEY, null);
    }
  };

  const reservationsQuery = usePaginatedReservations(
    skip,
    limit,
    allReservations,
    sort,
    filtersApplied ? filters : undefined,
    { enabled: !categoryPending },
  );
  // As on InventoryPage (issue #2226): no row while the saved category waits
  // for its list, and none selectable, cancelled, or released while the rows do
  // not answer the filters shown (issue #2252; rowsOnScreen).
  const data = categoryPending ? undefined : reservationsQuery.data;
  const { data: deviceNames } = useAllDeviceNames();
  const reservations = data?.items;
  const rows = rowsOnScreen(reservationsQuery, reservations, { shown: searchInput, applied: debouncedSearch });
  const total = data?.total ?? 0;
  // Issue #2140: the names of this page's topologies, in one read.
  const pageTopologyIds = useMemo(
    () =>
      Array.isArray(reservations)
        ? reservations.flatMap((r) => (r.topology_id ? [r.topology_id] : []))
        : [],
    [reservations],
  );
  const topologyNames = useTopologyNames(pageTopologyIds);
  // An empty previous view says nothing about the new one.
  const listLoading =
    reservationsQuery.isLoading ||
    categoryPending ||
    rows.loadingInstead;

  // Multi-select (issue #843). The selection is tagged with the view it was
  // made in (page, sort, the all-reservations toggle, the search as typed, and
  // every filter applied with its period anchor, issue #959) and is dropped
  // under any other view, the first keystroke of a new search included, so it can
  // never hold a row the user cannot see, even when the view changes from a
  // late-loading preference rather than a click.
  const viewKey = JSON.stringify([skip, allReservations, sort ?? null, searchInput, filters]);
  const [selection, setSelection] = useState<{ key: string; ids: ReadonlySet<string> }>({
    key: viewKey,
    ids: NO_SELECTION,
  });
  // Adjust during render (not in an effect) so the stale ids are dropped for
  // good: merely reading them as empty would bring them back if the user
  // returned to the same page, sort, and toggle state.
  if (selection.key !== viewKey) setSelection({ key: viewKey, ids: NO_SELECTION });
  // A reservation whose Cancel or Release was sent, from a row, the detail
  // modal, or a bulk action, is locked (useReservationLocks, issue #1799):
  // the hooks read the list again without waiting for that read, so until
  // every cached read that shows it has landed or failed a read started after
  // the success (or left the cache) the row's actions are held, its checkbox
  // is disabled, select-all
  // passes it over, and a bulk action skips it as already sent; an action
  // the server took is never sent again from the old row.

  const selectedIds = selection.key === viewKey ? selection.ids : NO_SELECTION;
  const selectedRows = rows.actionable.filter((r) => selectedIds.has(r.id));
  const pageCount = reservations?.length ?? 0;
  const allSelected = pageCount > 0 && selectedRows.length === pageCount;
  const setSelectedIds = (ids: ReadonlySet<string>) => setSelection({ key: viewKey, ids });

  // Outdated rows ignore their checkboxes (see InventoryPage).
  const toggleRow = (id: string) =>
    rows.whenCurrent(() => {
      const next = new Set(selectedIds);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      setSelectedIds(next);
    });
  const toggleAll = () =>
    rows.whenCurrent(() =>
      setSelectedIds(
        allSelected
          ? NO_SELECTION
          : new Set((reservations ?? []).filter((r) => !locks.isLocked(r.id)).map((r) => r.id)),
      ),
    );

  const partitions = {
    cancel: partitionSelection("cancel", selectedRows, user, locks.isLocked),
    release: partitionSelection("release", selectedRows, user, locks.isLocked),
  };

  const runBulk = async (action: BulkAction) => {
    setConfirmAction(null);
    const ids = locks.lock(partitions[action].eligible.map((r) => r.id));
    if (ids.length === 0) {
      toast.error(NOTHING_SENT_TEXT);
      return;
    }
    let results: PromiseSettledResult<unknown>[];
    try {
      results = await bulk.mutateAsync({ action, ids });
    } catch {
      results = [];
    }
    const outcome = applySettled(selectedIds, ids, results, (err) => errorDetail(err, "") || null);
    // A refused row and one whose answer was lost are unlocked at once, so
    // the action can be tried again (the summary says to check the list
    // first); a row the server took stays locked until every cached read
    // that shows it has caught up (useReservationLocks).
    const notDone = new Set([...outcome.failures.map((f) => f.id), ...outcome.unanswered]);
    locks.unlock([...notDone]);
    locks.holdUntilRead(ids.filter((id) => !notDone.has(id)));
    setSelectedIds(outcome.remaining);
    toastBulkOutcome(summarizeOutcome(action, outcome), outcome);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-6">
        {/* Tab toggle */}
        <div className="flex items-center gap-4 mb-4">
          <span className="text-sm px-3 py-1.5 rounded bg-gray-900 text-white">
            {allReservations ? "All Reservations" : "My Reservations"}
          </span>
          <Link
            to="/reservations/calendar"
            className="text-sm px-3 py-1.5 rounded text-gray-500 hover:text-gray-900 hover:bg-gray-100"
          >
            Calendar
          </Link>
          {data && (
            <span className="text-sm text-gray-400">({total})</span>
          )}
          <button
            onClick={() => setCreateOpen(true)}
            className="ml-auto px-3 py-1.5 text-sm font-medium text-white bg-blue-600 rounded-lg hover:bg-blue-700 transition-colors"
          >
            New Reservation
          </button>
        </div>

        <ListFilterLayout
          panel={
            <ListFilterPanel
              searchLabel="Search reservations"
              searchPlaceholder="Purpose or reservation ID..."
              searchValue={searchInput}
              onSearchChange={setUserSearch}
              showClear={showClear}
              onClear={clearFilters}
            >
              <FilterSelect label="Status" value={status} onChange={changeStatus}>
                <option value="">All</option>
                {RESERVATION_STATUSES.map((v) => (
                  <option key={v} value={v}>
                    {STATUS_LABELS[v]}
                  </option>
                ))}
              </FilterSelect>
              {/* "Category", not "Purpose category": the detail modal already
                  uses that text and label, and tests find it by it. */}
              <FilterSelect label="Category" value={category.keep} onChange={changeCategory}>
                <option value="">All</option>
                <option value={PURPOSE_CATEGORY_NONE}>Unclassified</option>
                {/* A saved category the list has not confirmed (see InventoryPage). */}
                {category.keep !== purposeCategory && (
                  <option value={category.keep}>{purposeCategoryLabel(category.keep)}</option>
                )}
                {categories?.map((c) => (
                  <option key={c} value={c}>
                    {purposeCategoryLabel(c)}
                  </option>
                ))}
              </FilterSelect>
              <FilterListError
                label="Category"
                what="categories"
                filter={category}
                list={categoriesQuery}
              />
              <FilterSelect label="Period" value={period} onChange={changePeriod}>
                <option value="">All</option>
                {RESERVATION_PERIODS.map((v) => (
                  <option key={v} value={v}>
                    {PERIOD_LABELS[v]}
                  </option>
                ))}
              </FilterSelect>
              {isAdmin && (
                <label className="flex items-center gap-1.5 text-sm text-gray-600 cursor-pointer select-none">
                  <input
                    type="checkbox"
                    checked={showAll}
                    onChange={(e) => {
                      setShowAll(e.target.checked);
                      setSkip(0);
                    }}
                    className="h-4 w-4 rounded border-gray-300"
                  />
                  All reservations
                </label>
              )}
            </ListFilterPanel>
          }
        >
        <div role="status" aria-label="Selection" aria-live="polite">
          {selectedRows.length > 0 && (
            <div className="mb-3 flex flex-wrap items-center gap-3 rounded-lg border border-blue-200 bg-blue-50 px-4 py-2 text-sm">
              <span className="font-medium text-gray-900">{selectedRows.length} selected</span>
              {(["cancel", "release"] as const).map((action) => {
                const none = partitions[action].eligible.length === 0;
                const noteId = `bulk-${action}-note`;
                return (
                  <span key={action} className="flex items-center gap-2">
                    <button
                      type="button"
                      onClick={() => setConfirmAction(action)}
                      disabled={bulk.isPending || none}
                      aria-describedby={none ? noteId : undefined}
                      className={`text-xs px-2.5 py-1.5 rounded border disabled:opacity-50 ${
                        action === "cancel"
                          ? "border-red-300 text-red-700 hover:bg-red-50"
                          : "border-green-300 text-green-700 hover:bg-green-50"
                      }`}
                    >
                      {action === "cancel" ? "Cancel selected" : "Release selected"}
                    </button>
                    {none && (
                      <span id={noteId} className="text-xs text-gray-500">
                        {noneEligibleMessage(action, partitions[action].skipped)}
                      </span>
                    )}
                  </span>
                );
              })}
              <button
                type="button"
                onClick={() => setSelectedIds(NO_SELECTION)}
                disabled={bulk.isPending}
                className="ml-auto text-xs text-gray-600 hover:text-gray-900 disabled:opacity-50"
              >
                Clear selection
              </button>
            </div>
          )}
        </div>

        <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
          <LoadErrorNotice what="reservations" query={reservationsQuery} className="m-4" />
          <div role="status" aria-live="polite">
            {(listLoading || rows.loading) && (
              <p className={listLoading ? "text-sm text-gray-400 text-center py-8" : "sr-only"}>
                Loading reservations...
              </p>
            )}
          </div>
          {!categoryPending && loadState(reservationsQuery) === "error" && (
            <LoadError
              what="reservations"
              error={reservationsQuery.error}
              onRetry={() => void reservationsQuery.refetch()}
              retrying={reservationsQuery.isFetching}
              className="m-4"
            />
          )}
          {!listLoading && reservations && reservations.length === 0 && (
            filtersApplied ? (
              <EmptyState>
                No reservations match the current filters.{" "}
                <button
                  type="button"
                  onClick={clearFilters}
                  className="text-blue-600 hover:underline"
                >
                  Clear filters
                </button>
              </EmptyState>
            ) : (
              <EmptyState>No reservations yet</EmptyState>
            )
          )}
          {reservations && reservations.length > 0 && (
            <div {...rows.boxProps}>
            <table className="w-full min-w-[1020px] lg:min-w-0">
              <thead>
                <tr className="border-b border-gray-200">
                  <th scope="col" className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 w-8">
                    <input
                      type="checkbox"
                      checked={allSelected}
                      ref={(el) => {
                        if (el) el.indeterminate = selectedRows.length > 0 && !allSelected;
                      }}
                      onChange={toggleAll}
                      {...rows.checkboxProps}
                      aria-label="Select all reservations on this page"
                      className="h-4 w-4 rounded border-gray-300"
                    />
                  </th>
                  <th className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">ID</th>
                  <SortableHeader
                    label="Owner"
                    field="user_id"
                    active={sortState.sortBy === "user_id"}
                    direction={sortState.sortDir}
                    onSort={handleSort}
                  />
                  <SortableHeader
                    label="Status"
                    field="status"
                    active={sortState.sortBy === "status"}
                    direction={sortState.sortDir}
                    onSort={handleSort}
                  />
                  <th className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Topology</th>
                  <th className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Type</th>
                  <th className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Devices</th>
                  <SortableHeader
                    label="Period"
                    field="start_time"
                    active={sortState.sortBy === "start_time"}
                    direction={sortState.sortDir}
                    onSort={handleSort}
                  />
                  {/* Not a sort key (RES-LIST-3): a plain heading, never a control. */}
                  <th className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide">Activity</th>
                  <SortableHeader
                    label="Purpose"
                    field="purpose_category"
                    active={sortState.sortBy === "purpose_category"}
                    direction={sortState.sortDir}
                    onSort={handleSort}
                  />
                  <th className="sticky top-0 z-10 bg-gray-50 px-2.5 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide"></th>
                </tr>
              </thead>
              <tbody>
                {reservations.map((res) => (
                  <ReservationRow
                    key={res.id}
                    reservation={res}
                    topologyName={topologyNameText(res.topology_id, topologyNames)}
                    selected={selectedIds.has(res.id)}
                    rows={rows}
                    onToggleSelected={() => toggleRow(res.id)}
                    onClick={() => setSelectedReservation(res)}
                  />
                ))}
              </tbody>
            </table>
            </div>
          )}
          <Pagination total={total} skip={skip} limit={limit} onPageChange={setSkip} />
        </div>
        </ListFilterLayout>

        <ReservationDetailModal
          reservation={selectedReservation}
          deviceNames={deviceNames ?? new Map()}
          onClose={() => setSelectedReservation(null)}
        />

        <CreateReservationModal
          open={createOpen}
          deviceIds={[]}
          onClose={() => setCreateOpen(false)}
        />

        <ConfirmDialog
          open={confirmAction !== null}
          title={confirmAction ? confirmTitle(confirmAction) : ""}
          description={confirmAction ? confirmDescription(confirmAction, partitions[confirmAction]) : ""}
          confirmLabel={confirmAction ? confirmLabel(confirmAction, partitions[confirmAction]) : "Confirm"}
          cancelLabel={confirmAction ? keepLabel(confirmAction) : "Cancel"}
          destructive={confirmAction === "cancel"}
          confirmDisabled={confirmAction !== null && partitions[confirmAction].eligible.length === 0}
          onConfirm={() => confirmAction && runBulk(confirmAction)}
          onCancel={() => setConfirmAction(null)}
        />
      </div>
    </div>
  );
}
