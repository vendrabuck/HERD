import { useEffect, useMemo, useRef, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { useQueryClient } from "@tanstack/react-query";
import { ChevronDown, ChevronUp } from "lucide-react";
import {
  topologyListKey,
  usePaginatedTopologies,
  useBulkDeleteTopologies,
  useCreateTopology,
  useDeleteTopology,
  useCloneTopology,
} from "@/api/topologies";
import type { TopologyListQuery } from "@/api/topologies";
import { useAuthStore } from "@/stores/authStore";
import { usePreferencesStore } from "@/stores/preferencesStore";
import { topologyDeleteErrorText } from "@/lib/errors";
import { applySettled } from "@/lib/reservationBulk";
import { toastBulkOutcome } from "@/lib/removalOutcome";
import { ROW_PRIMARY_CONTROL_CLASS, rowClick } from "@/lib/rowNavigation";
import { TOPOLOGY_TEMPLATES_LINK_LABEL, TOPOLOGY_TEMPLATES_PATH } from "@/lib/topologyTemplateLinks";
import {
  BULK_DELETE_KEEP_LABEL,
  BULK_DELETE_TITLE,
  allStillListed,
  bulkDeleteConfirmLabel,
  bulkDeleteDescription,
  canDeleteTopologyAs,
  noneDeletableMessage,
  partitionTopologies,
  summarizeDelete,
  type TopologyPartition,
} from "@/lib/topologyBulk";
import {
  DEFAULT_TOPOLOGY_SORT,
  TOPOLOGY_SORT_PAGE_KEY,
  nextTopologySort,
  parseSavedTopologyFilter,
  parseTopologySort,
  serializeTopologyFilter,
  type TopologyFilterState,
  type TopologySavedFilter,
  type TopologyOwnerFilter,
  type TopologySortField,
} from "@/lib/topologyFilters";
import { FilterSelect, ListFilterLayout, ListFilterPanel } from "@/components/ui/ListFilterPanel";
import { Modal } from "@/components/ui/Modal";
import { ConfirmDialog } from "@/components/ui/ConfirmDialog";
import { Pagination } from "@/components/ui/Pagination";
import { BulkImportExport } from "@/components/ui/BulkImportExport";
import { exportTopologies, importTopologies } from "@/api/bulk";
import type { PaginatedResponse } from "@/types/pagination.types";
import type { TopologyListItem } from "@/types/topology.types";
import { LoadError, LoadErrorNotice } from "@/components/ui/LoadError";
import { EmptyLabNote } from "@/components/devices/EmptyLabNote";
import { isAdminRole } from "@/lib/roles";
import { loadState, noItems } from "@/lib/loadState";
import { BREAK_ANYWHERE_CLASS, containedText } from "@/lib/operatorText";
import { rowsOnScreen, type RowsOnScreen } from "@/lib/rowsOnScreen";
import { usableName } from "@/lib/deviceLabels";
import { UNNAMED_TOPOLOGY } from "@/lib/topologyNames";
import { HELD_CONTROL_CLASS, useReadAfterAction, type ReadAfterAction } from "@/hooks/useReadAfterAction";
import { useRestartOnLatePreferences } from "@/hooks/useRestartOnLatePreferences";

const TH_CLASS = "px-4 py-2 text-left text-xs font-medium text-gray-500 uppercase tracking-wide";

function SortableHeader({
  label,
  field,
  active,
  direction,
  onSort,
}: {
  label: string;
  field: TopologySortField;
  active: boolean;
  direction: "asc" | "desc";
  onSort: (field: TopologySortField) => void;
}) {
  return (
    <th
      scope="col"
      aria-sort={active ? (direction === "asc" ? "ascending" : "descending") : "none"}
      className={TH_CLASS}
    >
      <button
        type="button"
        onClick={() => onSort(field)}
        className="flex items-center gap-1 uppercase hover:text-gray-900"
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

function TopologyRow({
  topology,
  onDelete,
  onClone,
  canDelete,
  selected,
  rows,
  onToggleSelected,
  failure,
  listRead,
}: {
  topology: TopologyListItem;
  onDelete: (topology: TopologyListItem) => void;
  onClone: (topology: TopologyListItem) => void;
  canDelete: boolean;
  selected: boolean;
  /** Makes the checkbox and Delete unavailable while the rows do not answer the filters shown. */
  rows: RowsOnScreen<TopologyListItem>;
  onToggleSelected: () => void;
  /** Set after a bulk delete refused this row: the server's reason, or null when unknown. */
  failure: string | null | undefined;
  /** Holds Clone and Delete after a delete until the list read after it lands or fails (`useReadAfterAction`). */
  listRead: ReadAfterAction;
}) {
  const navigate = useNavigate();
  const created = new Date(topology.created_at).toLocaleDateString();
  const updated = new Date(topology.updated_at).toLocaleDateString();

  return (
    <tr
      className={`border-b border-gray-100 hover:bg-gray-50 cursor-pointer ${selected ? "bg-blue-50" : ""}`}
      onClick={rowClick(() => navigate(`/topology/${topology.id}`))}
    >
      <td className="px-4 py-3 w-8" onClick={(e) => e.stopPropagation()}>
        <input
          type="checkbox"
          checked={selected}
          onChange={onToggleSelected}
          {...rows.checkboxProps}
          aria-label={`Select topology ${topology.name}`}
          className="h-4 w-4 rounded border-gray-300"
        />
      </td>
      <td className="px-4 py-3 text-sm font-medium text-blue-600 hover:text-blue-800">
        <Link to={`/topology/${topology.id}`} className={ROW_PRIMARY_CONTROL_CLASS}>
          {topology.name}
        </Link>
        {failure !== undefined && (
          <span className="block text-xs font-normal text-red-600">
            Not deleted{failure ? `: ${failure}` : ""}
          </span>
        )}
      </td>
      <td className="px-4 py-3 text-sm text-gray-500">{topology.owner_name || topology.created_by.slice(0, 8)}</td>
      <td className="px-4 py-3 text-sm text-gray-500 tabular-nums">{created}</td>
      <td className="px-4 py-3 text-sm text-gray-500 tabular-nums">{updated}</td>
      <td className="px-4 py-3 text-sm">
        <div className="flex gap-1 justify-end">
          <button
            {...listRead.hold((e) => {
              e.stopPropagation();
              onClone(topology);
            })}
            className={`text-xs text-blue-600 hover:text-blue-800 px-2 py-1 rounded hover:bg-blue-50 ${HELD_CONTROL_CLASS}`}
          >
            Clone
          </button>
          {canDelete && (
            <button
              {...rows.rowAction(listRead.waiting, (e) => {
                e.stopPropagation();
                onDelete(topology);
              })}
              aria-label={`Delete topology ${topology.name}`}
              className={`text-xs text-red-600 hover:text-red-800 px-2 py-1 rounded hover:bg-red-50 ${rows.rowActionClass}`}
            >
              Delete
            </button>
          )}
        </div>
      </td>
    </tr>
  );
}

/** A topology's name, operator text in its own <bdi> (issue #1854), or the fixed words for a blank one. */
function TopologyName({ topology }: { topology: TopologyListItem }) {
  const name = usableName(topology.name);
  if (name === undefined) return <>{UNNAMED_TOPOLOGY}</>;
  return <bdi className={BREAK_ANYWHERE_CLASS}>{containedText(name)}</bdi>;
}

/** What the confirmation of a row's own Delete says: which topology goes. */
function RowDeleteDescription({ topology }: { topology: TopologyListItem }) {
  const name = <TopologyName topology={topology} />;
  return (
    <>
      This will permanently delete{" "}
      {usableName(topology.name) === undefined ? name : <>the topology &quot;{name}&quot;</>} and its
      canvas data.
    </>
  );
}

/**
 * What the bulk confirmation says and the name of each topology it will
 * delete, one per line and scrolled past a few. Spans, since a dialog's
 * description is a paragraph.
 */
function BulkDeleteDescription({ partition }: { partition: TopologyPartition }) {
  return (
    <>
      {bulkDeleteDescription(partition)}
      <span
        role="list"
        aria-label="Topologies to delete"
        className="mt-3 block max-h-40 overflow-y-auto rounded border border-gray-200 px-3 py-2 text-gray-900"
      >
        {partition.eligible.map((t) => (
          <span key={t.id} role="listitem" className="block">
            <TopologyName topology={t} />
          </span>
        ))}
      </span>
    </>
  );
}

const NO_SELECTION: ReadonlySet<string> = new Set();
const NO_FAILURES: ReadonlyMap<string, string | null> = new Map();

export function TopologyPage() {
  const user = useAuthStore((s) => s.user);
  const queryClient = useQueryClient();
  const createTopology = useCreateTopology();
  const deleteTopology = useDeleteTopology();
  const cloneTopology = useCloneTopology();
  const navigate = useNavigate();

  const [skip, setSkip] = useState(0);
  const limit = 50;

  // Filters (issue #958), persisted in savedFilters.topologies and read only
  // through parseSavedTopologyFilter, so a stale saved owner falls back to All.
  // null means the user has not touched the control yet, so the saved value
  // shows; the InventoryPage pattern.
  const savedRaw = usePreferencesStore((s) => s.savedFilters.topologies);
  const stored = useMemo(() => parseSavedTopologyFilter(savedRaw), [savedRaw]);
  const setSavedFilter = usePreferencesStore((s) => s.setSavedFilter);
  const [userSearch, setUserSearch] = useState<string | null>(null);
  const searchInput = userSearch ?? stored.search;
  const [debouncedSearch, setDebouncedSearch] = useState<string | null>(null);
  const appliedSearch = debouncedSearch ?? stored.search;
  const [userOwner, setUserOwner] = useState<TopologyOwnerFilter | null>(null);
  const owner = userOwner ?? stored.owner;

  // Every write names the one stored field the person changed: a save changes no
  // other (issue #2271).
  const latestRef = useRef<TopologyFilterState>({ search: appliedSearch, owner });
  useEffect(() => {
    latestRef.current = { search: appliedSearch, owner };
  }, [appliedSearch, owner]);
  const persistFilters = (
    patch: Partial<TopologyFilterState>,
    changed: keyof TopologySavedFilter,
  ) => {
    latestRef.current = { ...latestRef.current, ...patch };
    setSavedFilter("topologies", serializeTopologyFilter(latestRef.current), [changed]);
  };

  useEffect(() => {
    // Nothing to debounce until the user types something different from what
    // is applied (the InventoryPage guard against a stray mount timer). While
    // the two differ a timer runs, since the rows are inert until it applies
    // the text (rowsOnScreen); a saved search that loads after a text was typed
    // and erased makes them differ too.
    if (userSearch === null || userSearch === appliedSearch) return;
    const timer = setTimeout(() => {
      setDebouncedSearch(userSearch);
      setSkip(0);
      persistFilters({ search: userSearch }, "search");
    }, 300);
    return () => clearTimeout(timer);
    // persistFilters is excluded: it is a new function at every render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [userSearch, appliedSearch, setSavedFilter]);

  const changeOwner = (value: string) => {
    const next: TopologyOwnerFilter = value === "mine" ? "mine" : "all";
    setUserOwner(next);
    setSkip(0);
    persistFilters({ owner: next }, "owner");
  };
  const clearFilters = () => {
    setUserSearch("");
    setDebouncedSearch("");
    setUserOwner("all");
    setSkip(0);
    // Every field is the person's choice, also over preferences not read yet.
    latestRef.current = { search: "", owner: "all" };
    setSavedFilter("topologies", serializeTopologyFilter(latestRef.current), "all");
  };
  const trimmedSearch = appliedSearch.trim();
  const filtersApplied = trimmedSearch !== "" || owner !== "all";
  const showClear = filtersApplied || searchInput !== "";

  // Persisted sort (extras["sort:topologies"]), validated by parseTopologySort:
  // a stale or foreign stored field means no explicit sort, and no explicit sort
  // sends no sort parameters at all, so the backend's default order applies.
  const rawSort = usePreferencesStore((s) => s.getSortState(TOPOLOGY_SORT_PAGE_KEY));
  const setSortState = usePreferencesStore((s) => s.setSortState);
  const explicitSort = parseTopologySort(rawSort);
  const shownSort = explicitSort ?? DEFAULT_TOPOLOGY_SORT;
  useRestartOnLatePreferences(JSON.stringify([appliedSearch, owner, explicitSort]), () =>
    setSkip(0),
  );
  const handleSort = (field: TopologySortField) => {
    setSkip(0);
    setSortState(TOPOLOGY_SORT_PAGE_KEY, nextTopologySort(explicitSort, field));
  };

  const query: TopologyListQuery = {};
  if (trimmedSearch) query.search = trimmedSearch;
  if (owner !== "all") query.owner = owner;
  if (explicitSort) {
    query.sortBy = explicitSort.sortBy;
    query.sortDir = explicitSort.sortDir;
  }
  const listQuery = Object.keys(query).length > 0 ? query : undefined;
  const topologiesQuery = usePaginatedTopologies(skip, limit, listQuery);
  const { data } = topologiesQuery;
  // A delete reads the list again without waiting for that read (issue
  // #1799), so after one that deleted a topology the rows' Clone and Delete
  // and Delete selected are held until that read lands or fails, also across
  // leaving the page and coming back (useReadAfterAction): a topology the
  // server already took is never acted on again from the old list.
  const listRead = useReadAfterAction(topologiesQuery, ["topologies"]);
  const topologies = data?.items;
  const total = data?.total ?? 0;
  // The rows answer the filters shown, or none of them can be selected or
  // deleted (issue #2252): not from the first keystroke of a new search, and
  // not while the previous view's rows stand in, dimmed, for the new ones.
  const rows = rowsOnScreen(topologiesQuery, topologies, { shown: searchInput, applied: appliedSearch });
  const state = rows.loadingInstead ? "loading" : loadState(topologiesQuery, noItems);

  // Multi-select. The selection (and any per-row failure reasons) is tagged
  // with the view it was made in: page, search (as typed and as applied), owner
  // filter, and sort, so the first keystroke of a new search drops it.
  // Under any other view it is dropped during render, so it can never hold a
  // row the user cannot currently see (the ReservationsPage #843 pattern).
  // Under its own view a topology that a later answer no longer has leaves the
  // selection for good, so it never comes back selected.
  const viewKey = [
    skip,
    searchInput,
    trimmedSearch,
    owner,
    explicitSort?.sortBy ?? "",
    explicitSort?.sortDir ?? "",
  ].join("|");
  const [selection, setSelection] = useState<{
    key: string;
    ids: ReadonlySet<string>;
    failures: ReadonlyMap<string, string | null>;
  }>({ key: viewKey, ids: NO_SELECTION, failures: NO_FAILURES });
  if (selection.key !== viewKey) {
    setSelection({ key: viewKey, ids: NO_SELECTION, failures: NO_FAILURES });
  } else if (topologies && !rows.outdated && selection.ids.size > 0) {
    const kept = new Set(rows.actionable.filter((t) => selection.ids.has(t.id)).map((t) => t.id));
    if (kept.size !== selection.ids.size) {
      const notes = new Map([...selection.failures].filter(([id]) => kept.has(id)));
      setSelection({ key: viewKey, ids: kept, failures: notes });
    }
  }
  const current = selection.key === viewKey ? selection : null;
  const selectedIds = current?.ids ?? NO_SELECTION;
  const failures = current?.failures ?? NO_FAILURES;
  const selectedRows = rows.actionable.filter((t) => selectedIds.has(t.id));
  const pageCount = topologies?.length ?? 0;
  const allSelected = pageCount > 0 && selectedRows.length === pageCount;
  const setSelectedIds = (ids: ReadonlySet<string>) => {
    // A row that leaves the selection drops its failure note with it.
    const kept = new Map([...failures].filter(([id]) => ids.has(id)));
    setSelection({ key: viewKey, ids, failures: kept });
  };
  const toggleRow = (id: string) =>
    rows.whenCurrent(() => {
      const next = new Set(selectedIds);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      setSelectedIds(next);
    });
  const toggleAll = () =>
    rows.whenCurrent(() =>
      setSelectedIds(allSelected ? NO_SELECTION : new Set(rows.actionable.map((t) => t.id))),
    );

  const bulkDelete = useBulkDeleteTopologies();
  const [confirmBulk, setConfirmBulk] = useState(false);
  const partition = partitionTopologies(selectedRows, user);
  const noneEligible = partition.eligible.length === 0;
  // The confirmation is drawn from the selection, so it always counts and names
  // what Confirm would send. With nothing left to delete (the view changed, or
  // the list was read again without the selected rows) it closes for good.
  if (confirmBulk && noneEligible) setConfirmBulk(false);

  const runBulkDelete = async () => {
    // A closed dialog's Confirm is still in the page: it sends nothing.
    if (!confirmBulk) return;
    // The answer the page holds now, which it may not have drawn yet. When a
    // topology the dialog names has left it, nothing is sent: the next render
    // counts and names what is left, to be confirmed again.
    const answer = queryClient.getQueryData<PaginatedResponse<TopologyListItem>>(
      topologyListKey(skip, limit, listQuery),
    );
    if (!allStillListed(partition.eligible, answer?.items)) return;
    setConfirmBulk(false);
    const ids = partition.eligible.map((t) => t.id);
    if (ids.length === 0) return;
    let results: PromiseSettledResult<unknown>[];
    try {
      results = await bulkDelete.mutateAsync(ids);
    } catch {
      results = [];
    }
    const outcome = applySettled(selectedIds, ids, results, (err) =>
      topologyDeleteErrorText(err, "") || null,
    );
    if (outcome.succeeded > 0) listRead.succeeded();
    setSelection({
      key: viewKey,
      ids: outcome.remaining,
      failures: new Map(outcome.failures.map((f) => [f.id, f.reason])),
    });
    toastBulkOutcome(summarizeDelete(outcome), outcome);
  };

  const [showCreateModal, setShowCreateModal] = useState(false);
  const [newName, setNewName] = useState("");
  // The topology whose row's Delete was pressed: the dialog names it, so a list
  // that moved under the pointer cannot change what is deleted unseen.
  const [deleteTarget, setDeleteTarget] = useState<TopologyListItem | null>(null);
  // As with the bulk confirmation, a change of view closes it, and so does a
  // read of the list that no longer has the topology.
  if (deleteTarget && !rows.actionable.some((t) => t.id === deleteTarget.id)) setDeleteTarget(null);
  const [cloneSource, setCloneSource] = useState<TopologyListItem | null>(null);
  const [cloneName, setCloneName] = useState("");

  const handleCreate = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!newName.trim()) return;
    let topology;
    try {
      topology = await createTopology.mutateAsync({ name: newName.trim() });
    } catch {
      // onError already toasted; keep the modal open so the user can retry.
      return;
    }
    setNewName("");
    setShowCreateModal(false);
    navigate(`/topology/${topology.id}`);
  };

  const handleDelete = async () => {
    if (!deleteTarget) return;
    try {
      await deleteTopology.mutateAsync(deleteTarget.id);
      listRead.succeeded();
    } catch {
      // onError has shown the failure. The confirmation closes after any
      // outcome, since a failure with no usable answer may have deleted the
      // topology and the list is read again (issue #1782).
    }
    // A read may have closed it already, and another row's may be open by now.
    setDeleteTarget((target) => (target?.id === deleteTarget.id ? null : target));
  };

  const handleCloneOpen = (topology: TopologyListItem) => {
    setCloneSource(topology);
    setCloneName(`${topology.name} (copy)`);
  };

  const handleCloneSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!cloneSource || !cloneName.trim()) return;
    let clone;
    try {
      clone = await cloneTopology.mutateAsync({
        id: cloneSource.id,
        name: cloneName.trim(),
      });
    } catch {
      // onError already toasted; keep the clone modal open for retry.
      return;
    }
    setCloneSource(null);
    setCloneName("");
    navigate(`/topology/${clone.id}`);
  };

  return (
    <div className="h-full overflow-y-auto">
      <div className="px-6 xl:px-12 2xl:px-16 py-6">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-lg font-semibold text-gray-900">
            Topologies
            {data && (
              <span className="ml-2 text-sm text-gray-400 font-normal">({total})</span>
            )}
          </h2>
          <div className="flex items-center gap-3">
            <BulkImportExport
              resourceLabel="topologies"
              onExport={exportTopologies}
              onImport={importTopologies}
              onImported={() => queryClient.invalidateQueries({ queryKey: ["topologies"] })}
            />
            {/* Issue #1328: the templates page is reachable without typing its URL. */}
            <Link
              to={TOPOLOGY_TEMPLATES_PATH}
              className="px-3 py-1.5 text-sm font-medium text-gray-700 bg-gray-100 hover:bg-gray-200 rounded-lg transition-colors"
            >
              {TOPOLOGY_TEMPLATES_LINK_LABEL}
            </Link>
            <button
              onClick={() => setShowCreateModal(true)}
              className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 transition-colors"
            >
              New Topology
            </button>
          </div>
        </div>

        {/* The page a sign-in lands on: an admin on a stack with nothing in it
            learns where demo data comes from (lib/firstRun.ts). */}
        {isAdminRole(user?.role) && <EmptyLabNote />}

        <ListFilterLayout
          panel={
            <ListFilterPanel
              searchLabel="Search topologies"
              searchPlaceholder="Search by name..."
              searchValue={searchInput}
              onSearchChange={setUserSearch}
              showClear={showClear}
              onClear={clearFilters}
            >
              <FilterSelect label="Owner" value={owner} onChange={changeOwner}>
                <option value="all">All</option>
                <option value="mine">Mine</option>
              </FilterSelect>
            </ListFilterPanel>
          }
        >
          <div role="status" aria-label="Selection" aria-live="polite">
            {selectedRows.length > 0 && (
              <div className="mb-3 flex flex-wrap items-center gap-3 rounded-lg border border-blue-200 bg-blue-50 px-4 py-2 text-sm">
                <span className="font-medium text-gray-900">{selectedRows.length} selected</span>
                <button
                  type="button"
                  {...listRead.hold(() => setConfirmBulk(true))}
                  disabled={bulkDelete.isPending || noneEligible}
                  aria-describedby={noneEligible ? "bulk-delete-note" : undefined}
                  className={`text-xs px-2.5 py-1.5 rounded border border-red-300 text-red-700 hover:bg-red-50 disabled:opacity-50 ${HELD_CONTROL_CLASS}`}
                >
                  Delete selected
                </button>
                {noneEligible && (
                  <span id="bulk-delete-note" className="text-xs text-gray-500">
                    {noneDeletableMessage(partition)}
                  </span>
                )}
                <button
                  type="button"
                  onClick={() => setSelectedIds(NO_SELECTION)}
                  disabled={bulkDelete.isPending}
                  className="ml-auto text-xs text-gray-600 hover:text-gray-900 disabled:opacity-50"
                >
                  Clear selection
                </button>
              </div>
            )}
          </div>

          <div className="bg-white rounded-lg border border-gray-200 overflow-hidden">
            <LoadErrorNotice what="topologies" query={topologiesQuery} isEmpty={noItems} className="m-4" />
            {/* Outside the dimmed rows, whose changes a screen reader may hold
                back while they are aria-busy. */}
            <p
              role="status"
              aria-live="polite"
              className={state === "loading" ? "text-sm text-gray-400 text-center py-8" : "sr-only"}
            >
              {(state === "loading" || rows.loading) && "Loading topologies..."}
            </p>
            {state === "error" && (
              <LoadError
                what="topologies"
                error={topologiesQuery.error}
                onRetry={() => void topologiesQuery.refetch()}
                retrying={topologiesQuery.isFetching}
                className="m-4"
              />
            )}
            {state === "empty" && (
              <p className="text-sm text-gray-400 text-center py-8">
                {filtersApplied
                  ? "No topologies match these filters."
                  : "No topologies yet. Create one to get started."}
              </p>
            )}
            {state === "loaded" && topologies && (
              <div {...rows.boxProps}>
                <table className="w-full min-w-[640px]">
                  <thead>
                    <tr className="border-b border-gray-200 bg-gray-50">
                      <th scope="col" className="px-4 py-2 w-8">
                        <input
                          type="checkbox"
                          checked={allSelected}
                          ref={(el) => {
                            if (el) el.indeterminate = selectedRows.length > 0 && !allSelected;
                          }}
                          onChange={toggleAll}
                          {...rows.checkboxProps}
                          aria-label="Select all topologies on this page"
                          className="h-4 w-4 rounded border-gray-300"
                        />
                      </th>
                      <SortableHeader
                        label="Name"
                        field="name"
                        active={shownSort.sortBy === "name"}
                        direction={shownSort.sortDir}
                        onSort={handleSort}
                      />
                      <SortableHeader
                        label="Owner"
                        field="owner_name"
                        active={shownSort.sortBy === "owner_name"}
                        direction={shownSort.sortDir}
                        onSort={handleSort}
                      />
                      <SortableHeader
                        label="Created"
                        field="created_at"
                        active={shownSort.sortBy === "created_at"}
                        direction={shownSort.sortDir}
                        onSort={handleSort}
                      />
                      <SortableHeader
                        label="Updated"
                        field="updated_at"
                        active={shownSort.sortBy === "updated_at"}
                        direction={shownSort.sortDir}
                        onSort={handleSort}
                      />
                      <th scope="col" className={TH_CLASS}>
                        <span className="sr-only">Actions</span>
                      </th>
                    </tr>
                  </thead>
                  <tbody>
                    {topologies.map((t) => (
                      <TopologyRow
                        key={t.id}
                        topology={t}
                        onDelete={setDeleteTarget}
                        onClone={handleCloneOpen}
                        canDelete={canDeleteTopologyAs(t, user)}
                        selected={selectedIds.has(t.id)}
                        rows={rows}
                        onToggleSelected={() => toggleRow(t.id)}
                        failure={failures.has(t.id) ? (failures.get(t.id) ?? null) : undefined}
                        listRead={listRead}
                      />
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <Pagination total={total} skip={skip} limit={limit} onPageChange={setSkip} />
          </div>
        </ListFilterLayout>

        <Modal
          open={showCreateModal}
          onClose={() => setShowCreateModal(false)}
          title="New Topology"
        >
          <form onSubmit={handleCreate}>
            <label htmlFor="topology-name" className="block text-sm font-medium text-gray-700 mb-1">
              Name
            </label>
            <input
              id="topology-name"
              type="text"
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder="My Lab Topology"
              autoFocus
              className="w-full px-3 py-2 border border-gray-300 rounded text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <div className="flex justify-end gap-2 mt-4">
              <button
                type="button"
                onClick={() => setShowCreateModal(false)}
                className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={!newName.trim() || createTopology.isPending}
                className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50"
              >
                {createTopology.isPending ? "Creating..." : "Create"}
              </button>
            </div>
          </form>
        </Modal>

        <Modal
          open={!!cloneSource}
          onClose={() => {
            setCloneSource(null);
            setCloneName("");
          }}
          title="Clone Topology"
        >
          <form onSubmit={handleCloneSubmit}>
            <label htmlFor="clone-topology-name" className="block text-sm font-medium text-gray-700 mb-1">
              Name for the clone
            </label>
            <input
              id="clone-topology-name"
              type="text"
              value={cloneName}
              onChange={(e) => setCloneName(e.target.value)}
              autoFocus
              className="w-full px-3 py-2 border border-gray-300 rounded text-sm focus:outline-none focus:ring-2 focus:ring-blue-500"
            />
            <div className="flex justify-end gap-2 mt-4">
              <button
                type="button"
                onClick={() => {
                  setCloneSource(null);
                  setCloneName("");
                }}
                className="px-4 py-2 text-sm text-gray-600 hover:text-gray-800"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={!cloneName.trim() || cloneTopology.isPending}
                className="px-4 py-2 bg-blue-600 text-white text-sm rounded hover:bg-blue-700 disabled:opacity-50"
              >
                {cloneTopology.isPending ? "Cloning..." : "Clone"}
              </button>
            </div>
          </form>
        </Modal>

        <ConfirmDialog
          open={deleteTarget !== null}
          title="Delete topology?"
          description={deleteTarget ? <RowDeleteDescription topology={deleteTarget} /> : ""}
          confirmLabel="Delete"
          destructive
          onConfirm={handleDelete}
          onCancel={() => setDeleteTarget(null)}
        />

        <ConfirmDialog
          open={confirmBulk}
          title={BULK_DELETE_TITLE}
          description={confirmBulk ? <BulkDeleteDescription partition={partition} /> : ""}
          confirmLabel={bulkDeleteConfirmLabel(partition)}
          cancelLabel={BULK_DELETE_KEEP_LABEL}
          destructive
          onConfirm={runBulkDelete}
          onCancel={() => setConfirmBulk(false)}
        />
      </div>
    </div>
  );
}
